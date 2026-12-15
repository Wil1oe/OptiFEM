# Tested version matrix

Recorded per run in result.json -> versions and in the export CSV solver column.

| component | container | operator desktop | notes |
|---|---|---|---|
| FreeCAD | 0.21.2 | 1.1.1 | freecadcmd / freecad.cmd |
| CalculiX (ccx) | 2.21 | 2.21 | solver binary |
| gmsh | 4.12.1 | 4.12.1 | mesher |
| Python | 3.12.3 | 3.12 / 3.14 | interpreter running OptiFEM |
| OptiFEM | 0.1.0 | 0.1.0 | Mod/OptiFEM/__init__.py |
| TeX | (none) | TeX Live 2025 | report backend; Qt fallback otherwise |

A mismatch produces a warning ("optifem: version warning: ..." on stderr and
summary.json -> version_warnings), never a failure. Runs are still recorded.
