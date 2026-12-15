"""Shared tiny hex-block meshes for the S3 tests."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import deck  # noqa: E402


def block(size=20.0, z0=0.0, divisions=2, id_offset=0):
    """Axis-aligned hex block; returns a deck.Mesh."""
    mesh = deck.Mesh(nodes={}, elements={})
    step = size / divisions
    node_id = 1 + id_offset
    grid = {}
    for k in range(divisions + 1):
        for j in range(divisions + 1):
            for i in range(divisions + 1):
                grid[(i, j, k)] = node_id
                mesh.nodes[node_id] = deck.Node(node_id, i * step, j * step,
                                                z0 + k * step)
                node_id += 1
    element_id = 1 + id_offset * 10
    for k in range(divisions):
        for j in range(divisions):
            for i in range(divisions):
                nodes = (grid[(i, j, k)], grid[(i + 1, j, k)],
                         grid[(i + 1, j + 1, k)], grid[(i, j + 1, k)],
                         grid[(i, j, k + 1)], grid[(i + 1, j, k + 1)],
                         grid[(i + 1, j + 1, k + 1)], grid[(i, j + 1, k + 1)])
                mesh.elements[element_id] = deck.Element(element_id, "C3D8", nodes)
                element_id += 1
    return mesh
