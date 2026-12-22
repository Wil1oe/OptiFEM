#!/usr/bin/env python3
"""Headless single-variant FEA runner (S1)."""

import argparse
import json
import math
import os
import platform
import re
import subprocess
import sys
import traceback
from pathlib import Path

# FreeCAD may preload an addon copy from the user's Mod directory at startup.
# Prefer THIS checkout/module tree and drop any preloaded OptiFEM modules so the
# worker runs the code it was launched with.
import sys as _sys
from pathlib import Path as _Path

_HERE = _Path(__file__).resolve().parent
for _candidate in (str(_HERE), str(_HERE.parent)):
    if _candidate not in _sys.path:
        _sys.path.insert(0, _candidate)
for _name in [name for name in list(_sys.modules)
              if name == "OptiFEM" or name.startswith("OptiFEM.")]:
    del _sys.modules[_name]

from OptiFEM import __version__
from OptiFEM.core import constraints, contacts as contacts_mod, deck, document
from OptiFEM.core import extract, fasteners, mesh as mesh_mod
from OptiFEM.core import parts as parts_mod, solve, targets


def _tool_version(args):
    """First version-looking token from a tool's --version/-v output."""
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=15)
    except Exception:
        return ""
    text = (result.stdout or "") + " " + (result.stderr or "")
    match = re.search(r"(\d+\.\d+(?:\.\d+)?)", text)
    return match.group(1) if match else ""


def collect_versions(job=None):
    """Record the exact toolchain used for this variant."""
    data = {"optifem": __version__, "python": platform.python_version()}
    try:
        import FreeCAD  # noqa: F401
        data["freecad"] = ".".join(str(item) for item in FreeCAD.Version()[:3])
    except Exception:
        data["freecad"] = ""
    reported = (job or {}).get("freecad_cli")
    if reported:
        # The runner supplies the absolute path it launched; trust it over a
        # fresh lookup, which can resolve FreeCADCmd inside the snap (T-145).
        data["freecad_cli"] = str(reported)
    else:
        try:
            from OptiFEM.core import runner as core_runner
            data["freecad_cli"] = core_runner.cli_path()
        except Exception as exc:  # never fail a solved job over CLI bookkeeping
            data["freecad_cli"] = ""
            data["freecad_cli_error"] = str(exc)
    data["ccx"] = _tool_version(["ccx", "-v"]) or _tool_version(["ccx", "--version"])
    data["gmsh"] = _tool_version(["gmsh", "--version"])
    return data


def collect_toolchain(versions=None, environ=None):
    """T-239: the toolchain that produced a result (result.json 'toolchain'):
    tool versions plus where it ran (snap, container image, host). Metadata
    only; it is not part of the result signature."""
    environ = os.environ if environ is None else environ
    versions = dict(versions or {})
    data = {key: versions.get(key, "") for key in ("freecad", "gmsh", "ccx", "python")}
    try:
        import numpy  # noqa: F401
        data["numpy"] = str(numpy.__version__)
    except Exception:
        data["numpy"] = ""
    image = environ.get("OPTIFEM_RUNNER_IMAGE") or ""
    if image:
        data["runtime"] = "container"
        data["image"] = image
    elif environ.get("SNAP_NAME") or "/snap/" in str(versions.get("freecad_cli") or ""):
        data["runtime"] = "snap"
    else:
        data["runtime"] = "host"
    data["platform"] = platform.machine()
    return data


def _select_nodes(mesh, selector):
    if selector in (None, "all", {"all": True}):
        return set(mesh.nodes)
    if isinstance(selector, dict) and "ids" in selector:
        return set(int(value) for value in selector["ids"] if int(value) in mesh.nodes)
    if isinstance(selector, dict) and "box" in selector:
        result = set()
        for nid, node in mesh.nodes.items():
            ok = True
            for axis, bounds in selector["box"].items():
                value = getattr(node, axis)
                low, high = bounds
                if value < low or value > high:
                    ok = False
                    break
            if ok:
                result.add(nid)
        return result
    raise ValueError("unsupported node selector: %r" % (selector,))


def _validate_contacts(doc, contacts):
    """Every contact face must resolve to a Face on its part (P013)."""
    for pair in contacts or []:
        if not isinstance(pair, dict):
            continue
        for side in ("a", "b"):
            part = pair.get("part_" + side) or pair.get("object_" + side)
            face = pair.get("face_" + side)
            if not part or not face:
                continue
            try:
                element = doc.getObject(part).Shape.getElement(str(face))
            except Exception as exc:
                raise ValueError(
                    "P013: contact %r references %s.%s which does not resolve on "
                    "part %r: %s" % (pair.get("name") or "?", part, face, part, exc))
            if (getattr(element, "ShapeType", "") or "") != "Face":
                raise ValueError(
                    "P013: contact %r references %s.%s which is %s, not a face"
                    % (pair.get("name") or "?", part, face,
                       (getattr(element, "ShapeType", "") or "not a face").lower()))


def _apply_node_sets(mesh, selectors):
    for name, selector in (selectors or {}).items():
        ids = _select_nodes(mesh, selector)
        if not ids:
            raise ValueError("node set %s selected no nodes" % name)
        mesh.add_node_set(name, ids)


def _part_nodes(mesh, part):
    ids = set()
    for element_id in mesh.element_sets.get(part, set()):
        element = mesh.elements.get(element_id)
        if element:
            ids.update(element.nodes)
    return ids


def _build_beam_bolt(mesh, pretension, expected):
    """Replace the solid bolt with one B31 beam plus distributing couplings.

    Returns (beam_bolt, beam_nodes, bearing_sets). The bolt solid elements are
    removed from the mesh so the only load path is the beam and its couplings.
    """
    part = pretension["part"]
    element_ids = sorted(mesh.element_sets.get(part, set()))
    if not element_ids:
        raise ValueError("beam bolt part %s has no elements" % part)
    coordinates = []
    for element_id in element_ids:
        for nid in mesh.elements[element_id].nodes:
            node = mesh.nodes[nid]
            coordinates.append((node.x, node.y, node.z))
    xs = [value[0] for value in coordinates]
    ys = [value[1] for value in coordinates]
    zs = [value[2] for value in coordinates]
    cx = 0.5 * (min(xs) + max(xs))
    cy = 0.5 * (min(ys) + max(ys))
    zmin, zmax = min(zs), max(zs)
    radius = 0.5 * max(max(xs) - min(xs), max(ys) - min(ys))
    bearing_radius = float(pretension.get("bearing_radius", 1.5 * radius))
    plane_tolerance = float(pretension.get("plane_tolerance", 0.05))

    for element_id in element_ids:
        mesh.elements.pop(element_id, None)
    mesh.element_sets.pop(part, None)

    others = set()
    for name in mesh.element_sets:
        others.update(_part_nodes(mesh, name))

    def bearing(plane):
        return {nid for nid in others
                if abs(mesh.nodes[nid].z - plane) <= plane_tolerance
                and ((mesh.nodes[nid].x - cx) ** 2 + (mesh.nodes[nid].y - cy) ** 2) ** 0.5
                <= bearing_radius}

    top = bearing(zmax)
    bottom = bearing(zmin)
    if not top or not bottom:
        raise ValueError("bearing node sets are empty (top=%d bottom=%d)" % (len(top), len(bottom)))
    mesh.add_node_set("BEAR_TOP", top)
    mesh.add_node_set("BEAR_BOT", bottom)

    node_first, node_second = 1000001, 1000002
    knot_top, knot_bot, control = 1000003, 1000004, 1000000
    if mesh.nodes and max(mesh.nodes) >= control:
        raise ValueError("mesh node ids collide with the beam bolt control nodes")
    beam_nodes = {
        control: (cx, cy, 0.5 * (zmin + zmax)),
        node_first: (cx, cy, zmin),
        node_second: (cx, cy, zmax),
        knot_top: (cx, cy, zmax),
        knot_bot: (cx, cy, zmin),
    }
    preload = pretension.get("preload_N")
    if preload is None:
        preload = (expected or {}).get("bolt_force_N", 0.0)
    # T-257: above every mesh element id (the legacy fixed 9001 collided with any mesh of
    # more than 9000 elements: "element 9102 is already defined"); 9001 stays the floor.
    element_id = max([9000] + list(mesh.elements)) + 1
    beam_bolt = {
        "element": element_id,
        "element_top": element_id + 1,
        "element_bot": element_id + 2,
        "nodes": [node_first, node_second],
        "knots": [knot_top, knot_bot],
        "control": control,
        "set_top": "BEAR_TOP",
        "set_bot": "BEAR_BOT",
        "section": [max(2.0 * radius, 1.0), max(2.0 * radius, 1.0)],
        "direction": [1.0, 0.0, 0.0],
        "axis": list(pretension.get("normal", [0.0, 0.0, 1.0])),
        "preload_N": float(preload),
    }
    return beam_bolt, beam_nodes


def _bearing_candidates(mesh, bolt, exclude=()):
    """Node ids of the parts the bolt clamps: bolt["bearing_parts"], or (when none are
    named) every element set except the whole-mesh set and `exclude` (the bolt body)."""
    candidates = set()
    restrict = bolt.get("bearing_parts") or [name for name in sorted(mesh.element_sets)
                                             if name not in exclude]
    for name in restrict:
        if name == "EALL" or name not in mesh.element_sets:
            if name != "EALL":
                raise ValueError("F002: bolt %s: bearing part %r is not in the mesh"
                                 % (bolt["name"], name))
            continue
        candidates.update(_part_nodes(mesh, name))
    return candidates


def _grip_planes(mesh, bolt, point, axis, exclude=()):
    """(head nodes, nut nodes, t_head, t_nut): the two bearing planes of a bolt (the outer
    faces of the clamped parts inside the washer circle, or bolt["bearing_planes"]);
    F003 when there are none."""
    head, nut, t_head, t_nut = fasteners.bearing_nodes(
        mesh, _bearing_candidates(mesh, bolt, exclude), point, axis,
        0.5 * bolt["washer_diameter"], bolt["plane_tolerance_mm"], bolt.get("bearing_planes"))
    if not head or not nut or t_head is None or not t_nut - t_head > 0:
        raise ValueError("F003: bolt %s: no bearing nodes within the washer circle (head %d, "
                         "nut %d); check position/axis/washer_diameter"
                         % (bolt["name"], len(head), len(nut)))
    return head, nut, t_head, t_nut


def _build_job_bolt(mesh, bolt, solid_parts):
    """T-255: the job's one fastener (core.fasteners entry) on this variant's mesh.

    Returns (pretensions, surfaces, beam_bolt, beam_nodes, info, split_bolt). beam: the bolt is not
    meshed; the two bearing planes and node sets come from the bearing parts' mesh nodes
    inside the washer circle. solid: the bolt body is a part of the model (bolt["part"]);
    its shank is cut at mid-grip (cut_at = fraction of the GRIP, the span between the two
    bearing planes, default 0.5; T-257) and the two sides tied by MPCs (fasteners.split_cut).

    Both modes are force-controlled (see core.deck): the bolt force stays at the preload
    under external load; it does not rise, so no bolt-load-factor or joint separation."""
    objects = {ref.name: ref.object for ref in solid_parts}
    if bolt.get("axis") is not None:
        point, axis = list(bolt["position"]), list(bolt["axis"])
    else:
        source = objects.get(bolt["axis_of"])
        if source is None:
            raise ValueError("F002: bolt %s: part %r (axis_of) is not in the model"
                             % (bolt["name"], bolt["axis_of"]))
        point, axis = fasteners.axis_from_object(source)
    info = {"name": bolt["name"], "mode": bolt["mode"], "diameter_mm": bolt["diameter"],
            "preload_N": bolt["preload_N"], "preload_basis": bolt["preload_basis"],
            "axis": axis, "point": point, "material": bolt["material"]}
    if bolt["mode"] == "solid":
        part = bolt["part"]
        elements = sorted(mesh.element_sets.get(part, set()))
        if not elements:
            raise ValueError("F002: bolt %s: the bolt body part %r has no elements"
                             % (bolt["name"], part))
        _, _, t_head, t_nut = _grip_planes(mesh, bolt, point, axis, exclude=(part,))
        cut = bolt.get("cut_at")
        t_cut = t_head + (0.5 if cut is None else float(cut)) * (t_nut - t_head)
        if not t_head < t_cut < t_nut:
            raise ValueError("F004: bolt %s: the cut plane t=%.4g mm is not strictly between "
                             "the bearing planes (head t=%.4g, nut t=%.4g mm); cut_at is a "
                             "fraction of the grip and must lie strictly between 0 and 1"
                             % (bolt["name"], t_cut, t_head, t_nut))
        split, n_a, n_b = fasteners.split_cut(mesh, elements, point, axis, t_cut,
                                              bolt["preload_N"])
        info.update({"cut_pairs": len(split["pairs"]), "elements_below": n_a,
                     "elements_above": n_b, "t_cut_mm": t_cut, "bolt_part": part,
                     "grip_length_mm": t_nut - t_head, "t_head_mm": t_head,
                     "t_nut_mm": t_nut})
        beam_nodes = {fasteners.CONTROL_NODE: tuple(p + t_cut * a for p, a in zip(point, axis))}
        return [], [], None, beam_nodes, info, split
    head, nut, t_head, t_nut = _grip_planes(mesh, bolt, point, axis)
    beam_bolt, beam_nodes = fasteners.beam_bolt_cards(
        mesh, bolt, point, axis, t_head, t_nut, head, nut, bolt["preload_N"])
    info.update({"grip_length_mm": t_nut - t_head, "bearing_nodes_head": len(head),
                 "bearing_nodes_nut": len(nut), "washer_diameter_mm": bolt["washer_diameter"]})
    return [], [], beam_bolt, beam_nodes, info, None


def _bolt_results(info, dat, beam_bolt, split_bolt=None):
    """The bolt block of result.json: the preload, the bolt force after the preload step
    (the closed-form check) and at the end of the run, and the relative error. The force is
    the printed reaction total (along the bolt axis) of the bearing nodes (beam) or of the
    nodes above the cut (solid), not the applied preload.

    T-257: the force is SIGNED, tension positive (a clamping preload is tension). The printed
    reaction total on the named bearing set (beam, set_top) or cut-copy set (solid, set_b)
    projects on the bolt axis (head -> nut) as -F in BOTH modes (measured: evidence/T-255
    g/run-beam and g/run-solid job.dat, axis -z, fz = +20200 N), so the projection is negated.
    A sign flip (compression) reads as a negative force and a relative error of about 2, so
    it fails the 5 % gate instead of being hidden by an absolute value.

    Both bolts are force-controlled (core.deck: the CLOAD stays on the control node in
    every step): the force stays at the preload under external load; it does not rise."""
    preload = float(info["preload_N"])
    source = beam_bolt or split_bolt
    axis = source["axis"]
    name = beam_bolt["set_top"] if beam_bolt else split_bolt["set_b"]
    tension = -1.0           # the printed reaction on the named set projects as -F (both modes)
    history = extract.total_force_history(dat, name)
    forces = [tension * sum(a * b for a, b in zip(vector, axis)) for vector in history]
    after_preload = forces[0] if forces else 0.0
    final = forces[-1] if forces else 0.0
    out = dict(info)
    out.update({"force_after_preload_N": after_preload, "force_final_N": final,
                "force_N": after_preload,
                "relative_error": abs(after_preload - preload) / preload if preload else 0.0,
                "relative_change_final": abs(final - preload) / preload if preload else 0.0})
    return out


def _bbox_diagonal(mesh):
    """Diagonal of the variant mesh bounding box, in model units."""
    if not mesh.nodes:
        return 0.0
    lows = [float("inf")] * 3
    highs = [float("-inf")] * 3
    for node in mesh.nodes.values():
        for index, value in enumerate((node.x, node.y, node.z)):
            lows[index] = min(lows[index], value)
            highs[index] = max(highs[index], value)
    return math.sqrt(sum((highs[i] - lows[i]) ** 2 for i in range(3)))


def _resolve_contacts(doc, mesh, job):
    """Resolve locked/accepted study pairs against THIS variant's mesh (C001)."""
    spec = job.get("contacts") or {}
    pairs = list(spec.get("pairs") or [])
    if not pairs:
        return []
    graph = contacts_mod.ContactGraph(parts=[], pairs=[])
    for item in pairs:
        if not isinstance(item, dict):
            graph.pairs.append(item)
            continue
        a = item.get("a") or item.get("part_a")
        b = item.get("b") or item.get("part_b")
        if not a or not b:
            raise ValueError("C001: contact pair is missing a part name: %r" % (item,))
        evidence = contacts_mod.ContactEvidence(
            distance=float(item.get("distance") or 0.0),
            overlap_volume=float(item.get("overlap_volume") or 0.0),
            face_a=str(item.get("face_a") or ""),
            face_b=str(item.get("face_b") or ""),
            method=str(item.get("method") or "brep"))
        graph.pairs.append(contacts_mod.ContactPair(
            a=str(a), b=str(b), type=str(item.get("type") or "contact"),
            confidence=float(item.get("confidence", 1.0) or 1.0), evidence=evidence))
    for pair in graph.pairs:
        for name in (pair.a, pair.b):
            if name not in graph.parts:
                graph.parts.append(name)
    meshes = {}
    for name in graph.parts:
        element_ids = mesh.element_sets.get(name)
        node_ids = mesh.node_sets.get(name)
        if not element_ids or not node_ids:
            raise ValueError("C001: contact part %r has no mesh in this variant" % name)
        meshes[name] = deck.Mesh(
            nodes={nid: mesh.nodes[nid] for nid in node_ids},
            elements={eid: mesh.elements[eid] for eid in element_ids})
    try:
        resolved = contacts_mod.resolve(
            doc, graph, meshes,
            materials=list((job.get("materials") or {}).values()),
            overrides=list(spec.get("overrides") or []))
    except contacts_mod.ContactResolveError as exc:
        names = ", ".join("%s/%s" % (item.a, item.b) for item in graph.pairs)
        raise ValueError("C001: contact %s could not be resolved: %s" % (names, exc))
    # Pair-level friction from the study wins when resolve() found none.
    friction_by_pair = {}
    for item in pairs:
        if isinstance(item, dict) and item.get("friction") is not None:
            key = tuple(sorted((str(item.get("a") or item.get("part_a")),
                                str(item.get("b") or item.get("part_b")))))
            friction_by_pair[key] = float(item["friction"])
    for item in resolved:
        if getattr(item, "friction", None) is None:
            item.friction = friction_by_pair.get(tuple(sorted((item.a, item.b))))
    return resolved
def _job_has_contact(job):
    spec = job.get("contacts") or {}
    pairs = spec.get("pairs") if isinstance(spec, dict) else spec
    return bool(pairs)


def _write_mesh_meta(run_dir, doc, job, mesh_report):
    """T-231: run/mesh_meta.json, written before the solver starts, so a run
    the memory watchdog kills still tells the next launch how big its mesh
    was (elements, order, contact, volume) next to its recorded peak RSS."""
    try:
        referenced = [str(name) for name in (job.get("parts") or [])]
        for name in sorted(job.get("part_materials") or {}):
            if str(name) not in referenced:
                referenced.append(str(name))
        volumes = _cad_volumes(doc, referenced)
        volume = sum(float(value) for value in volumes.values())
        meta = {"elements": len(mesh_report.mesh.elements),
                "nodes": len(mesh_report.mesh.nodes),
                "mesh_order": mesh_report.order,
                "mesh_size": getattr(mesh_report, "size", None) or None,
                "contact": _job_has_contact(job),
                "volume_mm3": round(volume, 6) if volume > 0 else None}
        high_order = getattr(mesh_report, "part_high_order", None) or {}
        if isinstance(high_order, dict) and high_order:
            # T-246 (G-138): order 2 - curved or straight-sided per part and
            # the note of every straight-sided fallback.
            meta["high_order"] = dict(high_order)
            meta["part_notes"] = dict(getattr(mesh_report, "part_notes", None) or {})
        (Path(run_dir) / "mesh_meta.json").write_text(
            json.dumps(meta, indent=2, sort_keys=True) + chr(10), encoding="utf-8")
    except Exception as exc:  # metadata only: never fail a run for it
        print("worker: mesh_meta.json not written: %s" % exc, file=sys.stderr)


def _cad_volumes(doc, names):
    """CAD shape volume (mm3) for each referenced part: mesh independent.

    T-232: the same helper (core.mass.shape_volumes) gives the launch guard
    the volume of each planned design."""
    from OptiFEM.core import mass as mass_mod
    try:
        solids = parts_mod.list_solids(doc)
    except Exception:
        solids = []
    return mass_mod.shape_volumes(doc, names, solids)


def _variant_mass(mesh, job, cad_volumes=None):
    """Mass in kg for the variant: declared volume -> box dims -> CAD -> mesh.

    Studies often declare no volume_mm3 and use parameter ids other than
    Length/Width/Height, and the optimizer then read mass 0 for every DOE point
    (T-141). Every source weights each part by its own material density,
    mass = sum(V_part x rho_part) (G-092, G-098); a part with no assignment
    uses the study material, and a missing density raises P012.
    Returns (mass_kg, source, parts, excluded).
    """
    from OptiFEM.core import mesh as mesh_mod
    from OptiFEM.core import mass as mass_mod
    materials = job.get("materials") or {}
    part_materials = job.get("part_materials") or {}
    fallback = job.get("material") or {}
    declared = job.get("part_volumes") or {}
    # Only the study's own parts count: a document may carry extra solids
    # (Outer/Inner/Tube/Plug for a two-part study) and summing every mesh
    # reported 0.187 kg instead of 0.0152 kg (T-143). EALL/NALL are aggregate
    # sets, never bodies.
    aggregates = ("EALL", "NALL")
    referenced = [str(name) for name in (job.get("parts") or [])]
    for name in sorted(part_materials):
        if str(name) not in referenced:
            referenced.append(str(name))
    meshed = [name for name in sorted(mesh.element_sets) if name not in aggregates]
    if referenced:
        missing = [name for name in referenced if name not in mesh.element_sets]
        if missing:
            raise ValueError("P001: referenced part(s) %s have no mesh in this "
                             "variant" % ", ".join(missing))
        parts = [name for name in referenced if name in mesh.element_sets]
        excluded = [name for name in meshed if name not in parts]
    else:
        parts = meshed
        excluded = []
    densities = mass_mod.part_densities(parts, materials, part_materials, fallback)
    # The box convention is one L x W x H solid: it has a single density only
    # when every part shares it (or there is no part to split it over).
    if parts:
        distinct = set(densities.values())
        box_density = distinct.pop() if len(distinct) == 1 else None
    else:
        box_density = mass_mod.density_of(fallback) or 0.0
    values = {parameter.get("name"): parameter.get("value")
              for parameter in (job.get("parameters") or [])}
    dims = [values.get("Length"), values.get("Width"), values.get("Height")]
    if parts and declared and all(name in declared for name in parts):
        volumes = {name: float(declared[name]) for name in parts}
        source = "declared"
    elif box_density is not None and all(isinstance(value, (int, float)) for value in dims):
        volume = float(dims[0]) * float(dims[1]) * float(dims[2])
        return volume * box_density * mass_mod.MM3_TO_M3, "box", parts, excluded
    elif cad_volumes and parts and all(name in cad_volumes for name in parts):
        # CAD volume does not move with the mesh, so the DOE and verify
        # masses of one candidate agree (T-146).
        volumes = {name: float(cad_volumes[name]) for name in parts}
        source = "cad"
    elif parts:
        volumes = {name: mesh_mod.volume_mm3(mesh, mesh.element_sets[name])
                   for name in parts}
        source = "mesh"
    else:
        return 0.0, "none", parts, excluded
    return mass_mod.mass_kg(volumes, densities), source, parts, excluded


def _zero_result(results, job):
    """True when a loaded model produced nothing: disp, stress and reactions all 0.

    An empty or truncated FRD parses without error, so the worker used to write
    status ok with every field at zero (T-138).
    """
    loads = [load for load in (job.get("loads") or [])
             if str(load.get("type", "")).lower()
             in ("force", "weight", "pressure", "traction", "moment", "bolt")]
    if not loads:
        return False
    magnitude = 0.0
    for load in loads:
        for key in ("magnitude", "value"):
            try:
                magnitude = max(magnitude, abs(float(load.get(key) or 0.0)))
            except (TypeError, ValueError):
                continue
    if magnitude <= 0.0:
        return False
    disp = abs(float(results.get("max_displacement_mm") or 0.0))
    stress = abs(float(results.get("max_stress_mpa") or 0.0))
    reactions = results.get("reaction_force_N") or []
    reaction = max((abs(float(value or 0.0)) for value in reactions), default=0.0)
    return disp == 0.0 and stress == 0.0 and reaction == 0.0


def _max_displacement(frd):
    result = 0.0
    for values in frd.get("displacements", {}).values():
        if len(values) >= 3:
            result = max(result, math.sqrt(sum(value * value for value in values[:3])))
    return result


def _checks(results, expected):
    checks = {}
    for key, target in (expected or {}).items():
        actual = results.get(key)
        if actual is None:
            continue
        if isinstance(actual, (list, tuple)):
            actual = actual[0]
        try:
            target = float(target)
            actual = float(actual)
        except (TypeError, ValueError):
            continue
        relative = abs(actual - target) / abs(target) if target else abs(actual)
        checks[key] = {"expected": target, "actual": actual, "relative_error": relative}
    return checks


def _dof_numbers(dofs):
    if isinstance(dofs, int):
        dofs = [dofs]
    numbers = []
    for value in dofs or []:
        if isinstance(value, int):
            numbers.append(value)
            continue
        name = str(value).strip().lower()
        if name not in targets.DOF_NAMES:
            raise ValueError("unknown DOF %r (use ux/uy/uz/rx/ry/rz)" % value)
        numbers.append(targets.DOF_NAMES.index(name) + 1)
    return sorted(set(numbers))


def _resolve_target_or_p001(mesh, target, doc, label):
    """Resolve a load/fixed target, failing as P001 when it matches no nodes."""
    try:
        info = targets.resolve_target(mesh, target, doc)
    except targets.TargetError as exc:
        if "matched no nodes" in str(exc):
            raise ValueError(
                "P001: %s target resolved to 0 nodes (part %r, kind %r); %s"
                % (label, target.get("part"), (target or {}).get("kind") or "face", exc))
        raise
    if not info.get("count"):
        raise ValueError(
            "P001: %s target resolved to 0 nodes (part %r, kind %r); check the "
            "box/plane coordinates against the mesh"
            % (label, target.get("part"), info.get("kind")))
    return info


def _reaction_nodeset(mesh, job, boundaries):
    """Nodes whose RF is summed for reaction_force_N (G-062).

    An explicit job reaction_node_set wins; otherwise the union of the fixed-BC
    node sets. Summing every node lets the applied load cancel the support.
    """
    reaction_set = job.get("reaction_node_set")
    if reaction_set:
        return mesh.node_sets.get(reaction_set)
    names = [b.get("node_set") or b.get("set") for b in boundaries or []]
    sets = [mesh.node_sets[name] for name in names if name in mesh.node_sets]
    if not sets:
        return None
    return set().union(*sets)


def _resolve_steps(mesh, doc, job):
    """Resolve load/fixed targets to node sets and split fixed into boundaries."""
    loads = []
    boundaries = []
    resolution = []
    for raw in job.get("boundaries") or []:
        boundary = dict(raw)
        if not boundary.get("node_set") and boundary.get("target"):
            info = _resolve_target_or_p001(
                mesh, boundary["target"], doc, "fixed %r" % (boundary.get("name") or "boundary"))
            boundary["node_set"] = info["node_set"]
            resolution.append({"load": "boundary", "kind": info["kind"],
                               "node_set": info["node_set"], "count": info["count"],
                               "detail": info["detail"]})
        boundaries.append(boundary)
    for index, raw in enumerate(job.get("loads") or [], start=1):
        load = dict(raw)
        target = load.get("target")
        if not load.get("node_set"):
            if not target:
                raise ValueError("load %r has neither a target nor a node_set" % index)
            info = _resolve_target_or_p001(
                mesh, target, doc, "load %r" % (load.get("name") or index))
            load["node_set"] = info["node_set"]
            resolution.append({"load": index, "kind": info["kind"],
                               "node_set": info["node_set"], "count": info["count"],
                               "detail": info["detail"]})
        if load.get("type") == "fixed":
            dofs = _dof_numbers(load.get("dof") or load.get("dofs"))
            if not dofs:
                raise ValueError(
                    "fixed condition %r needs at least one DOF (ux/uy/uz/rx/ry/rz)"
                    % (load.get("name") or index))
            boundaries.append({"node_set": load["node_set"], "dof": dofs,
                               "value": float(load.get("value", 0.0)),
                               "name": load.get("name") or "fix%d" % index})
        else:
            loads.append(load)
    return loads, boundaries, resolution


def write_result(path, payload, job=None):
    """T-235 (G-116): result.json is written last and atomically (temp file
    + os.replace), so a reader never sees half a file and a kill leaves
    either no result.json or a complete one. It carries the job's run token
    (the runner's id of this solve)."""
    path = Path(path)
    payload = dict(payload)
    token = (job or {}).get("run_token")
    if token:
        payload["run_token"] = token
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    os.replace(str(tmp), str(path))
    return path


def _result_path(job, run_dir):
    result_path = Path(job.get("result", "result.json"))
    if not result_path.is_absolute():
        result_path = run_dir / result_path
    return result_path


def invalidate_result(job, run_dir):
    """T-235: a new solve first removes any result.json of an earlier solve
    in this run folder, so a kill mid-solve never leaves an old result next
    to new partial solver files."""
    for path in (_result_path(job, run_dir), Path(run_dir) / "result.json"):
        try:
            path.unlink()
        except OSError:
            pass


def _output_sizes(paths):
    """{file name: bytes} of the solver files result.json was parsed from."""
    sizes = {}
    for path in paths:
        try:
            sizes[Path(path).name] = Path(path).stat().st_size
        except (OSError, TypeError):
            pass
    return sizes


def run_job(job_path):
    job_path = Path(job_path).resolve()
    job = json.loads(job_path.read_text(encoding="utf-8"))
    if not isinstance(job, dict):
        raise ValueError("job.json must contain an object")
    base = job_path.parent
    run_dir = Path(job.get("workdir", "s1-run"))
    if not run_dir.is_absolute():
        run_dir = base / run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    invalidate_result(job, run_dir)
    source = Path(job["document"])
    if not source.is_absolute():
        source = base / source
    doc = document.open_base(source, run_dir / "work")
    for parameter in job.get("parameters", []):
        # A fixed parameter without a declared value is held at the model value.
        if parameter.get("value") is None:
            continue
        binding = parameter.get("binding") or {}
        try:
            ref = document.binding_ref(binding, parameter.get("name") or "?")
        except ValueError as exc:
            raise RuntimeError("parameter %r binding kind %r is invalid: %s"
                               % (parameter.get("name") or "?",
                                  binding.get("kind") or "missing", exc))
        document.write_parameter(doc, ref, parameter["value"])
    if not document.recompute(doc):
        raise RuntimeError("recompute failed")
    geometry = document.validate_geometry(doc, job.get("geometry", {}))
    if not geometry.ok:
        raise RuntimeError("geometry gate failed: %s" % "; ".join(geometry.messages))
    solid_parts = parts_mod.list_solids(doc)
    mesh_report = mesh_mod.mesh(doc, solid_parts, job.get("mesh", {}), run_dir)
    mesh = mesh_report.mesh
    for message in getattr(mesh_report, "messages", None) or []:
        # T-230: an order fallback is never silent (worker.log / run.log).
        print("worker: WARNING mesh: %s" % message, file=sys.stderr)
    _write_mesh_meta(run_dir, doc, job, mesh_report)
    _apply_node_sets(mesh, job.get("node_sets", {}))
    step_loads, step_boundaries, resolution = _resolve_steps(mesh, doc, job)
    surfaces = []
    # Single source of truth: the deck writes no contact cards itself. Pairs
    # come from the operator schema {"pairs": [...], "overrides": [...]} and are
    # resolved per variant, then injected once below.
    contact_spec = job.get("contacts") or {}
    if not isinstance(contact_spec, dict):
        contact_spec = {"pairs": list(contact_spec or [])}
    contact_pairs = list(contact_spec.get("pairs") or [])
    _validate_contacts(doc, contact_pairs)
    contacts = []
    pretensions = list(job.get("pretensions") or [])
    tie = job.get("tie")
    if tie:
        axis = tie.get("axis", "z")
        tolerance = float(tie.get("tolerance", 0.1))
        master_part = tie["master_part"]
        slave_part = tie["slave_part"]
        master_faces = mesh_mod.surface_faces(mesh, mesh.element_sets[master_part],
                                             axis, float(tie["master_value"]), tolerance)
        slave_faces = mesh_mod.surface_faces(mesh, mesh.element_sets[slave_part],
                                            axis, float(tie["slave_value"]), tolerance)
        if not master_faces or not slave_faces:
            raise ValueError("tie surfaces are empty: master=%d slave=%d"
                             % (len(master_faces), len(slave_faces)))
        surfaces.extend([
            {"name": "TIE_MASTER", "faces": master_faces},
            {"name": "TIE_SLAVE", "faces": slave_faces},
        ])
        contacts = [{"type": "tie", "name": "TIE1", "slave": "TIE_SLAVE",
                     "master": "TIE_MASTER", "position_tolerance": float(tie.get("position_tolerance", 3.0))}]
    pretension = job.get("pretension")
    beam_bolt = None
    beam_nodes = None
    bolt_info = None
    split_bolt = None
    job_bolts = list(job.get("bolts") or [])
    if job_bolts:
        if pretension or pretensions:
            raise ValueError("F001: a job carries either bolts (study.json) or a legacy "
                             "pretension dict, not both")
        if len(job_bolts) != 1:
            raise ValueError("F001: only one fastener per job is supported (%d given)"
                             % len(job_bolts))
        (pretensions, bolt_surfaces, beam_bolt, beam_nodes, bolt_info,
         split_bolt) = _build_job_bolt(mesh, job_bolts[0], solid_parts)
        surfaces.extend(bolt_surfaces)
        pretension = None
    if pretension and pretension.get("mode") == "beam":
        beam_bolt, beam_nodes = _build_beam_bolt(mesh, pretension, job.get("expected"))
        pretensions = []
    elif pretension:
        axis = pretension.get("axis", "z")
        tolerance = float(pretension.get("tolerance", 0.1))
        part = pretension["part"]
        faces = mesh_mod.surface_faces(mesh, mesh.element_sets[part], axis,
                                       float(pretension["value"]), tolerance)
        if not faces:
            raise ValueError("pretension surface is empty for %s" % part)
        surfaces.append({"name": "BOLT_CUT", "faces": faces})
        pretensions = [{"surface": "BOLT_CUT", "node": int(pretension.get("node", 1000000)),
                        "preload_N": float(pretension.get("preload_N", 0.0)),
                        "normal": pretension.get("normal", [0.0, 0.0, 1.0])}]
    materials = dict(job.get("materials") or {})
    if not materials:
        material = job.get("material") or {}
        material_name = material.get("name")
        if not material_name:
            raise ValueError("P012: job has no resolved material; the study's "
                             "materials_file did not provide a row for this part")
        materials = {material_name: material}
    part_materials = dict(job.get("part_materials") or {})
    if bolt_info and bolt_info["mode"] == "solid":
        # The bolt body is a part of the model: it gets the bolt material; other parts keep
        # the study's per-part materials (or the job material when the job has none).
        base_name = (job.get("material") or {}).get("name")
        if not part_materials and base_name:
            part_materials = {name: base_name for name in mesh.element_sets
                              if name not in ("EALL", bolt_info["bolt_part"])}
        part_materials.setdefault(bolt_info["bolt_part"], bolt_info["material"])
    study = {
        "title": job.get("id", job_path.stem),
        "materials": materials,
        "part_materials": part_materials,
        "steps": [{
            "boundaries": step_boundaries,
            "loads": step_loads,
            "nlgeom": bool(job.get("nonlinear", False)),
        }],
        "pretensions": pretensions,
        "contacts": contacts,
        "surfaces": surfaces,
        "beam_bolt": beam_bolt,
        "beam_nodes": beam_nodes,
        "split_bolt": split_bolt,
    }
    if job.get("part_axes"):
        # T-251 (G-016): material direction 1 of each orthotropic part, from
        # this variant's CAD ('cylinder_axis') or the study ('axis').
        objects = {ref.name: ref.object for ref in solid_parts}
        study["part_orientations"] = parts_mod.resolve_part_axes(
            job["part_axes"], objects)
        for name, direction in sorted(study["part_orientations"].items()):
            print("worker: material axis %s (%s): %s" % (
                name, job["part_axes"][name].get("kind"),
                ", ".join("%.6f" % value for value in direction)), file=sys.stderr)
    resolved_contacts = _resolve_contacts(doc, mesh, job)
    deck_text = deck.build(study, mesh=mesh)
    if resolved_contacts:
        deck_text = contacts_mod.inject_contacts(deck_text, resolved_contacts)
        cards = sum(1 for line in deck_text.splitlines()
                    if line.strip().upper().startswith(("*CONTACT PAIR", "*TIE")))
        if cards != len(resolved_contacts):
            raise ValueError(
                "D001: expected %d contact card(s) before *STEP, found %d"
                % (len(resolved_contacts), cards))
    inp_path = run_dir / "job.inp"
    inp_path.write_text(deck_text, encoding="utf-8")
    solved = solve.run(inp_path, run_dir, timeout=int(job.get("timeout_s", 3600)),
                       threads=int(job.get("threads_per_worker") or 1))
    if not solved.ok:
        detail = solved.diagnostic or solved.stderr or solved.stdout or "no ccx output"
        tail = "\n".join((detail or "").splitlines()[-20:])
        try:
            write_result(run_dir / "result.json", {
                "status": "failed",
                "failure_code": "S004" if solved.returncode == 201 else "S005",
                "solver": {"returncode": solved.returncode, "tail": tail},
                "error": {"type": "SolverError",
                          "message": "ccx failed (exit %s)" % solved.returncode},
            }, job)
        except Exception:
            pass
        raise RuntimeError("ccx failed (exit %s): %s" % (solved.returncode, tail))
    frd = solve.parse_frd(solved.frd)
    dat = solve.parse_dat(solved.dat)
    max_u = _max_displacement(frd)
    diagonal = _bbox_diagonal(mesh)
    limit = max(10.0, 10.0 * diagonal)
    if max_u > limit:
        payload = {
            "status": "failed",
            "failure_code": "S006",
            "error": {"type": "RigidBodyError",
                      "message": "rigid-body displacement: max|u|=%.6g mm exceeds %.6g mm "
                                 "(bbox diagonal %.6g mm); check fixed conditions and contacts"
                                 % (max_u, limit, diagonal)},
            "bbox_diagonal_mm": diagonal,
            "max_displacement_mm": max_u,
        }
        write_result(run_dir / "result.json", payload, job)
        raise RuntimeError(payload["error"]["message"])
    referenced = [str(name) for name in (job.get("parts") or [])]
    for name in sorted(job.get("part_materials") or {}):
        if str(name) not in referenced:
            referenced.append(str(name))
    cad_volumes = _cad_volumes(doc, referenced)
    mass_kg, mass_source, mass_parts, excluded_parts = _variant_mass(mesh, job, cad_volumes)
    nodeset = _reaction_nodeset(mesh, job, step_boundaries)
    results = {
        "max_stress_mpa": extract.max_stress(frd, None, job.get("stress_method", "raw"),
                                             float(job.get("hotspot_radius_mm", 0.0)),
                                             int(job.get("stress_top_n", 100))),
        "max_displacement_mm": _max_displacement(frd),
        "mass_kg": mass_kg,
        "mass_source": mass_source,
        "mass_parts": mass_parts,
        "excluded_parts": excluded_parts,
        "mass_cad_volumes_mm3": {name: round(value, 6)
                                 for name, value in sorted(cad_volumes.items())},
        "reaction_force_N": list(extract.reaction(frd, nodeset)),
        "reaction_moment_Nmm": list(dat.get("reaction_moment") or (0.0, 0.0, 0.0)),
        "bolt_force_N": (abs(extract.total_force(dat, "BEAR_TOP")[2]) if beam_bolt
                         else extract.section_force(dat, "BOLT_CUT") or extract.bolt_force(dat, job.get("bolt", "bolt"))),
    }
    if bolt_info:
        results["bolt"] = _bolt_results(bolt_info, dat, beam_bolt, split_bolt)
        results["bolt_force_N"] = results["bolt"]["force_N"]
    try:
        # T-238 (F-03): per-part peak von Mises (part ELSETs of the deck) and
        # where the overall peak sits (contact, contact edge, support, ...).
        results.update(extract.compact_part_stress(extract.part_stress(
            frd.get("stress") or {}, extract.parse_deck(deck_text))))
    except Exception as exc:  # metadata only: never fails a solved sample
        results["max_stress_by_part_error"] = "%s: %s" % (type(exc).__name__, exc)
    results["checks"] = _checks(results, job.get("expected", {}))
    if bolt_info:
        results["checks"]["bolt_force_N"] = {
            "expected": results["bolt"]["preload_N"], "actual": results["bolt"]["force_N"],
            "relative_error": results["bolt"]["relative_error"]}
    if _zero_result(results, job):
        payload = {
            "job_id": job.get("id", job_path.stem),
            "status": "failed",
            "failure_code": "S007",
            "error": {"type": "ZeroResultError",
                      "message": "S007: zero result - the model carries a load but max "
                                 "displacement, max stress and reactions are all 0; the "
                                 "FRD had no usable fields (empty or truncated job.frd)"},
            "mesh": mesh_report.result_metadata(),
            "target_resolution": resolution,
            "results": results,
        }
        signature = _signature_metadata(job, mesh_report.order)
        if signature:
            payload["result_signature"] = signature
        write_result(_result_path(job, run_dir), payload, job)
        raise RuntimeError(payload["error"]["message"])
    versions = collect_versions(job)
    payload = {
        "job_id": job.get("id", job_path.stem),
        "status": "ok",
        "versions": versions,
        "toolchain": collect_toolchain(versions),
        "mesh": mesh_report.result_metadata(),
        "mesh_order": mesh_report.order,
        "mesh_order_requested": getattr(mesh_report, "requested_order", 0) or mesh_report.order,
        "fallback_reason": mesh_report.fallback_reason,
        # T-231: the memory basis is kept per (order, contact / no contact).
        "contact": _job_has_contact(job),
        "target_resolution": resolution,
        "results": results,
    }
    signature = _signature_metadata(job, mesh_report.order)
    if signature:
        payload["result_signature"] = signature
    # T-235: the sizes of the solver files the results were parsed from (the
    # same job.frd export reads); a later solve that overwrites or truncates
    # them makes this result incomplete. result.json is written last.
    payload["outputs"] = _output_sizes([solved.frd, solved.dat])
    payload["complete"] = True
    result_path = write_result(_result_path(job, run_dir), payload, job)
    if job.get("run_token"):
        payload["run_token"] = job["run_token"]
    return payload, result_path


def _signature_metadata(job, actual_order=None):
    """T-233: the job's result signature for result.json (mesh, contact
    model, model file, study inputs), plus the order the mesh actually
    ran at (a fallback never changes the signature)."""
    recorded = (job or {}).get("result_signature")
    if not isinstance(recorded, dict):
        return None
    data = dict(recorded)
    if actual_order:
        data["actual_mesh_order"] = int(actual_order)
    return data


def _failure_code(exc):
    text = str(exc)
    if "rigid-body displacement" in text:
        return "S006"
    if text.startswith("C001") or "could not be resolved" in text:
        return "C001"
    if text.startswith("D001"):
        return "D001"
    if "P001" in text:
        return "P001"
    if text.startswith("P012"):
        return "P012"
    if "S007" in text:
        return "S007"
    for code in ("TGT_TYPE", "TGT_NONPLANAR", "TGT_RESOLVE", "P010"):
        if code in text:
            return {"TGT_TYPE": "T001", "TGT_NONPLANAR": "T002",
                    "TGT_RESOLVE": "T003"}.get(code, code)
    name = type(exc).__name__
    if name in ("TargetError",):
        return "T001"
    if "parameter" in text or "binding" in text:
        return "P010"
    return "UNKNOWN"


def _write_failure_result(job_path, exc):
    """Write result.json for a failed job so no report points at a missing file."""
    try:
        job = json.loads(Path(job_path).read_text(encoding="utf-8"))
        run_dir = Path(job.get("workdir", "s1-run"))
        if not run_dir.is_absolute():
            run_dir = Path(job_path).resolve().parent / run_dir
        run_dir.mkdir(parents=True, exist_ok=True)
        message = str(exc).strip() or type(exc).__name__
        payload = {
            "status": "failed",
            "failure_code": _failure_code(exc),
            "error": {"type": type(exc).__name__,
                      "message": message.splitlines()[0]},
            "traceback": traceback.format_exc(limit=8),
        }
        signature = _signature_metadata(job)
        if signature:
            payload["result_signature"] = signature
        target = write_result(run_dir / "result.json", payload, job)
        print("worker.py: wrote %s" % target, file=sys.stderr)
    except Exception as nested:
        print("worker.py: could not write result.json: %s" % nested, file=sys.stderr)


def build_parser():
    parser = argparse.ArgumentParser(description="OptiFEM single-variant worker (S1)")
    parser.add_argument("job", nargs="?", help="path to job.json")
    parser.add_argument("--version", action="store_true", help="print the worker version")
    return parser


def safe_streams(streams=None):
    """T-239: a print to a non-UTF-8 stdout/stderr (e.g. an ASCII locale in a
    container) must never crash a run: unencodable characters become '?'."""
    for stream in (streams if streams is not None else (sys.stdout, sys.stderr)):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv=None):
    safe_streams()
    args = build_parser().parse_args(argv)
    if args.version:
        print("OptiFEM worker %s" % __version__)
        return 0
    if not args.job:
        print("worker.py: error: job.json is required", file=sys.stderr)
        return 2
    if not os.path.isfile(args.job):
        print("worker.py: error: job file not found: %s" % args.job, file=sys.stderr)
        return 2
    try:
        payload, result_path = run_job(args.job)
    except Exception as exc:
        print("worker.py: error: %s" % exc, file=sys.stderr)
        traceback.print_exc()
        _write_failure_result(args.job, exc)
        return 3
    print("worker.py: wrote %s" % result_path)
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
