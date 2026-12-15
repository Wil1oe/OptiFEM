"""Run tab implementation (T-151).

Import-safe without FreeCAD and without a display: the Qt widget is built only
inside Run.__init__, and the pure helpers below never touch Qt.
"""

__all__ = ["run_tab"]
