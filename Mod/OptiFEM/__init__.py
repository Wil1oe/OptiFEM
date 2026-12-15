"""OptiFEM - parametric FEA optimization workbench for FreeCAD.

The package intentionally keeps its import surface FreeCAD-free so that the
headless test suite can import every core module with plain Python 3.
"""

__version__ = "0.1.0"
__schema__ = "optifem/addon/v1"

__all__ = ["__version__", "__schema__"]
