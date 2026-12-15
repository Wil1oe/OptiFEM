#!/usr/bin/env python3
"""S3 integration: two stacked blocks, ccx contact, resultant + penetration."""

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import contacts, extract, solve  # noqa: E402
from OptiFEM.core import deck as deck_mod  # noqa: E402
from tests.fixtures.contact_meshes import block  # noqa: E402

LOAD = 1000.0


def build_deck(mesh_a, mesh_b):
    lines = ["*HEADING", "S3 contact integration", "** units: mm, N, MPa, tonne"]
    lines.append("*NODE, NSET=NALL")
    for mesh in (mesh_a, mesh_b):
        for node_id in sorted(mesh.nodes):
            node = mesh.nodes[node_id]
            lines.append("%d, %.6g, %.6g, %.6g" % (node_id, node.x, node.y, node.z))
    lines.append("*ELEMENT, TYPE=C3D8, ELSET=EALL")
    for mesh in (mesh_a, mesh_b):
        for element_id in sorted(mesh.elements):
            nodes = mesh.elements[element_id].nodes
            lines.append("%d, %s" % (element_id, ", ".join(str(n) for n in nodes)))

    faces_a = contacts.boundary_faces(mesh_a, set(mesh_a.elements))
    faces_b = contacts.boundary_faces(mesh_b, set(mesh_b.elements))
    top = [(eid, idx) for face, (eid, idx) in faces_a.items()
           if all(mesh_a.nodes[n].z > 19.9 for n in face)]
    bottom = [(eid, idx) for face, (eid, idx) in faces_b.items()
              if all(mesh_b.nodes[n].z < 20.1 for n in face)]
    lines.append("*SURFACE, NAME=MASTER, TYPE=ELEMENT")
    for eid, idx in sorted(bottom):
        lines.append("%d, S%d" % (eid, idx))
    lines.append("*SURFACE, NAME=SLAVE, TYPE=ELEMENT")
    for eid, idx in sorted(top):
        lines.append("%d, S%d" % (eid, idx))
    lines.extend([
        "*CONTACT PAIR, INTERACTION=SI1, TYPE=SURFACE TO SURFACE",
        "SLAVE, MASTER",
        "*SURFACE INTERACTION, NAME=SI1",
        "*SURFACE BEHAVIOR, PRESSURE-OVERCLOSURE=LINEAR",
        "50.0",
        "*FRICTION",
        "0.2",
        "*MATERIAL, NAME=Steel", "*ELASTIC", "210000., 0.3",
        "*SOLID SECTION, ELSET=EALL, MATERIAL=Steel",
    ])
    fixed = [nid for nid in mesh_a.nodes if mesh_a.nodes[nid].z <= 1e-6]
    top_nodes = [nid for nid in mesh_b.nodes if mesh_b.nodes[nid].z >= 39.999]
    lines.append("*NSET, NSET=FIX")
    lines.append(", ".join(str(n) for n in sorted(fixed)))
    lines.append("*NSET, NSET=LOADN")
    lines.append(", ".join(str(n) for n in sorted(top_nodes)))
    lines.extend(["*BOUNDARY", "FIX, 1, 3",
                  "*STEP", "*STATIC",
                  "*CLOAD"])
    share = -LOAD / len(top_nodes)
    for nid in sorted(top_nodes):
        lines.append("%d, 3, %.6g" % (nid, share))
    lines.extend(["*NODE PRINT, NSET=FIX, TOTALS=YES", "RF",
                  "*NODE FILE", "U", "*END STEP"])
    return chr(10).join(lines) + chr(10), sorted(fixed), sorted(top_nodes)


def run(workdir):
    mesh_a = block(z0=0.0)
    mesh_b = block(z0=20.0, id_offset=100)
    text, fixed, top_nodes = build_deck(mesh_a, mesh_b)
    inp = Path(workdir) / "contact.inp"
    inp.write_text(text, encoding="utf-8")
    proc = subprocess.run(["ccx", "-i", "contact"], cwd=workdir,
                          capture_output=True, text=True)
    return proc, Path(workdir) / "contact.dat", Path(workdir) / "contact.frd"


def main():
    with tempfile.TemporaryDirectory() as workdir:
        proc, dat, frd = run(workdir)
        print("ccx exit:", proc.returncode)
        if proc.returncode != 0:
            print(proc.stdout[-2000:])
            print(proc.stderr[-2000:])
            return 1
        parsed = solve.parse_dat(dat)
        total = list(extract.total_force(parsed, "FIX"))
        print("reaction total:", total)
        displacements = solve.parse_frd(frd)["displacements"]
        mesh_a = block(z0=0.0)
        mesh_b = block(z0=20.0, id_offset=100)
        pairs = contacts.mesh_proximity(mesh_a, mesh_b, 0.01)["node_pairs"]
        coords = {nid: (node.x, node.y, node.z) for mesh in (mesh_a, mesh_b)
                  for nid, node in mesh.nodes.items()}
        checks = contacts.check_after_solve({
            "applied_load": LOAD, "load_axis": 2, "reaction": total,
            "node_pairs": [(a, b) for a, b, _ in pairs],
            "coordinates": coords, "displacements": displacements,
            "normal": [0, 0, 1], "element_size": 10.0})
        print("resultant:", checks["contact_resultant"],
              "percent:", checks["percent_of_applied"])
        print("penetration:", checks["max_penetration_mm"],
              "limit:", checks["penetration_limit_mm"])
        print("ok:", checks["ok"], checks["reasons"])
        return 0 if checks["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
