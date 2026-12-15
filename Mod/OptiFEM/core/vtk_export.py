"""VTU/PVD export from existing OptiFEM FEA runs.

Pure-Python VTK XML writer: one VTU per run (displacement vector/magnitude and
von Mises stress) plus a deterministic PVD collection. No VTK dependency.
"""

import json
import math
import re
from pathlib import Path
from xml.etree import ElementTree

__all__ = ["write_vtu", "write_pvd", "validate_pvd", "validate_vtu", "scalar_range"]

VTK_CELL = {"C3D4": 10, "C3D8": 12, "C3D6": 13, "C3D10": 24, "C3D20": 29}
ARRAYS = ("displacement", "displacement_magnitude", "von_mises_stress")


def _von_mises(values):
    if len(values) < 6:
        return 0.0
    sxx, syy, szz, sxy, syz, szx = values[:6]
    return math.sqrt(0.5 * ((sxx - syy) ** 2 + (syy - szz) ** 2 + (szz - sxx) ** 2)
                     + 3.0 * (sxy ** 2 + syz ** 2 + szx ** 2))


def _fmt(value):
    return "%.12g" % float(value)


def _load_mesh(source):
    """One merged mesh from a single .msh or from the per-part .msh files.

    A study meshes each part separately and the deck merges them; reading only
    one part file leaves the FRD node ids unmatched, which wrote every scalar
    field as zero (G-020).
    """
    from OptiFEM.core import mesh as mesh_mod
    if isinstance(source, (list, tuple)):
        parts = {}
        for path in source:
            stem = Path(path).stem
            if stem.endswith("_order1"):
                stem = stem[:-len("_order1")]
            parts[stem] = mesh_mod.parse_msh(path)
        return mesh_mod.merge_part_meshes(parts)
    return mesh_mod.parse_msh(source)


def write_vtu(msh_path, frd_path, out_path):
    """msh_path: one merged .msh or a list of per-part .msh files."""
    from OptiFEM.core import extract
    mesh_data = _load_mesh(msh_path)
    frd = extract.parse_frd(frd_path)
    ids = sorted(mesh_data.nodes)
    index = {nid: position for position, nid in enumerate(ids)}
    points = []
    displacement = []
    magnitude = []
    stress = []
    for nid in ids:
        node = mesh_data.nodes[nid]
        points.append((node.x, node.y, node.z))
        vector = list(frd.get("displacements", {}).get(nid, (0.0, 0.0, 0.0)))[:3]
        while len(vector) < 3:
            vector.append(0.0)
        displacement.append(vector)
        magnitude.append(math.sqrt(sum(value * value for value in vector)))
        stress.append(_von_mises(list(frd.get("stress", {}).get(nid, ()))))
    connectivity = []
    offsets = []
    types = []
    for eid in sorted(mesh_data.elements):
        element = mesh_data.elements[eid]
        vtk_type = VTK_CELL.get(element.type)
        if vtk_type is None:
            continue
        nodes = [index[nid] for nid in element.nodes if nid in index]
        if len(nodes) != len(element.nodes):
            continue
        connectivity.extend(nodes)
        offsets.append(len(connectivity))
        types.append(vtk_type)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ['<?xml version="1.0"?>',
             '<VTKFile type="UnstructuredGrid" version="0.1" byte_order="LittleEndian">',
             '<UnstructuredGrid>',
             '<Piece NumberOfPoints="%d" NumberOfCells="%d">' % (len(points), len(types)),
             '<Points><DataArray type="Float64" NumberOfComponents="3" format="ascii">']
    lines.extend(" ".join(_fmt(value) for value in point) for point in points)
    lines.extend(['</DataArray></Points>',
                  '<Cells>',
                  '<DataArray type="Int64" Name="connectivity" format="ascii">'])
    lines.append(" ".join(str(value) for value in connectivity))
    lines.extend(['</DataArray>',
                  '<DataArray type="Int64" Name="offsets" format="ascii">'])
    lines.append(" ".join(str(value) for value in offsets))
    lines.extend(['</DataArray>',
                  '<DataArray type="UInt8" Name="types" format="ascii">'])
    lines.append(" ".join(str(value) for value in types))
    lines.extend(['</DataArray></Cells>',
                  '<PointData>',
                  '<DataArray type="Float64" Name="displacement" NumberOfComponents="3" format="ascii">'])
    lines.extend(" ".join(_fmt(value) for value in vector) for vector in displacement)
    lines.extend(['</DataArray>',
                  '<DataArray type="Float64" Name="displacement_magnitude" format="ascii">'])
    lines.append(" ".join(_fmt(value) for value in magnitude))
    lines.extend(['</DataArray>',
                  '<DataArray type="Float64" Name="von_mises_stress" format="ascii">'])
    lines.append(" ".join(_fmt(value) for value in stress))
    lines.extend(['</DataArray>', '</PointData>', '</Piece>', '</UnstructuredGrid>', '</VTKFile>'])
    out_path.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    return {"points": len(points), "cells": len(types),
            "arrays": list(ARRAYS),
            "scalar_range": {"displacement_magnitude": [min(magnitude), max(magnitude)],
                             "von_mises_stress": [min(stress), max(stress)]}}


def write_pvd(path, entries):
    """entries: list of (name, relative_vtu_path), order preserved."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ['<?xml version="1.0"?>',
             '<VTKFile type="Collection" version="0.1" byte_order="LittleEndian">',
             '<Collection>']
    for name, relative in entries:
        lines.append('<DataSet timestep="0" group="" part="0" file="%s"/>' % relative)
    lines.extend(['</Collection>', '</VTKFile>'])
    path.write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    return [relative for _name, relative in entries]


def validate_vtu(path, expected_arrays=ARRAYS):
    path = Path(path)
    if not path.is_file():
        return False, ["missing VTU: %s" % path]
    try:
        root = ElementTree.parse(str(path)).getroot()
    except Exception as exc:
        return False, ["invalid VTK XML: %s" % exc]
    if root.tag != "VTKFile" or root.get("type") != "UnstructuredGrid":
        return False, ["not an UnstructuredGrid VTKFile"]
    arrays = {item.get("Name") for item in root.iter("DataArray")}
    problems = ["missing array %s" % name for name in expected_arrays if name not in arrays]
    return (not problems), problems


def validate_pvd(path, expected_order=None):
    path = Path(path)
    if not path.is_file():
        return False, ["missing PVD: %s" % path]
    try:
        root = ElementTree.parse(str(path)).getroot()
    except Exception as exc:
        return False, ["invalid PVD XML: %s" % exc]
    if root.tag != "VTKFile" or root.get("type") != "Collection":
        return False, ["not a Collection"]
    problems = []
    files = []
    for node in root.iter("DataSet"):
        relative = node.get("file")
        if not relative:
            problems.append("PVD entry without file")
            continue
        target = (path.parent / relative).resolve()
        if not target.is_file():
            problems.append("PVD entry missing: %s" % relative)
            continue
        ok, detail = validate_vtu(target)
        if not ok:
            problems.extend("%s: %s" % (relative, item) for item in detail)
        files.append(relative)
    if expected_order is not None and files != list(expected_order):
        problems.append("PVD order mismatch: %r != %r" % (files, list(expected_order)))
    return (not problems), problems


def require_ranges(entries, labels=("baseline", "optimum")):
    """Problems with the scalar ranges of the labelled entries (empty is good).

    A manifest that reports null ranges for baseline/optimum is unusable for
    comparison, so the exporter refuses it (T-145).
    """
    problems = []
    by_label = {item.get("label"): item for item in entries}
    for label in labels:
        item = by_label.get(label)
        if item is None:
            problems.append("%s entry is missing" % label)
            continue
        ranges = item.get("scalar_range") or {}
        if not ranges:
            problems.append("%s has no scalar ranges" % label)
            continue
        for field in ("displacement_magnitude", "von_mises_stress"):
            value = ranges.get(field)
            if not value or len(value) != 2 or value[0] is None or value[1] is None:
                problems.append("%s.%s is null" % (label, field))
            elif float(value[1]) <= 0.0 or float(value[0]) < 0.0:
                problems.append("%s.%s is all zero" % (label, field))
    return problems


def scalar_range(entries):
    ranges = {}
    for item in entries:
        for key, value in (item.get("scalar_range") or {}).items():
            low, high = value
            current = ranges.get(key)
            ranges[key] = [low, high] if current is None else [min(current[0], low), max(current[1], high)]
    return ranges
