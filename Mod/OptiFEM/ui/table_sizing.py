"""T-218 shared sizing for dialogs that show a parameter table.

fit_size() is plain arithmetic so tests need no display; fit_dialog() reads
the filled QTableWidget, sizes the dialog to show every column and row plus
the widgets around the table, and caps it at ~90% of the available geometry
of the screen the parent window is on. Beyond the cap the table scrolls and
the dialog stays resizable.
"""

CAP_FRACTION = 0.9
MIN_WIDTH = 480
SLACK = 4


def fit_size(column_widths, row_heights, vertical_header_width=0,
             header_height=0, frame=2, scrollbar=16, extra_width=0,
             extra_height=0, available=None, min_width=MIN_WIDTH,
             cap_fraction=CAP_FRACTION):
    """Return a dict: width, height, table_width, table_height, capped_w/h.

    table_width  = vertical header + sum(column widths) + 2*frame + scrollbar
    table_height = horizontal header + sum(row heights) + 2*frame
    The dialog adds extra_width/extra_height (layout margins, notes,
    buttons), never goes below min_width, and is capped at cap_fraction of
    available=(width, height) when given.
    """
    table_width = (int(vertical_header_width) + sum(int(w) for w in column_widths)
                   + 2 * int(frame) + int(scrollbar) + SLACK)
    table_height = (int(header_height) + sum(int(h) for h in row_heights)
                    + 2 * int(frame) + SLACK)
    width = max(int(min_width), table_width + int(extra_width))
    height = table_height + int(extra_height)
    capped_w = capped_h = False
    if available:
        max_w = int(available[0] * cap_fraction)
        max_h = int(available[1] * cap_fraction)
        if width > max_w:
            width, capped_w = max_w, True
        if height > max_h:
            height, capped_h = max_h, True
    return {"width": width, "height": height, "table_width": table_width,
            "table_height": table_height, "capped_w": capped_w,
            "capped_h": capped_h}


def available_geometry(widget):
    """(width, height) of the available geometry of widget's screen, or None."""
    try:
        from PySide6 import QtGui
    except Exception:  # pragma: no cover - PySide2 hosts
        from PySide2 import QtGui
    screen = None
    probe = widget
    while probe is not None and screen is None:
        try:
            handle = probe.window().windowHandle() if probe.window() else None
            screen = handle.screen() if handle is not None else None
        except Exception:
            screen = None
        if screen is None:
            try:
                screen = probe.screen()
            except Exception:
                screen = None
        try:
            probe = probe.parentWidget()
        except Exception:
            probe = None
    if screen is None:
        screen = QtGui.QGuiApplication.primaryScreen()
    if screen is None:
        return None
    rect = screen.availableGeometry()
    return (rect.width(), rect.height())


def prepare_table(table):
    """Fit columns/rows to content and stretch the last column."""
    table.resizeColumnsToContents()
    table.resizeRowsToContents()
    table.horizontalHeader().setStretchLastSection(True)


def measure(table):
    """Content metrics of a filled QTableWidget (valid before show())."""
    header = table.horizontalHeader()
    vertical = table.verticalHeader()
    columns = []
    for column in range(table.columnCount()):
        if table.isColumnHidden(column):
            continue
        columns.append(max(table.sizeHintForColumn(column),
                           header.sectionSizeHint(column),
                           0 if column == table.columnCount() - 1
                           else table.columnWidth(column)))
    rows = [max(table.rowHeight(row), table.sizeHintForRow(row))
            for row in range(table.rowCount())]
    vertical_width = 0
    if not vertical.isHidden():
        vertical_width = max(vertical.width() if vertical.isVisible() else 0,
                             vertical.sizeHint().width())
    header_height = header.sizeHint().height() if not header.isHidden() else 0
    frame = table.frameWidth()
    scrollbar = table.verticalScrollBar().sizeHint().width()
    return {"columns": columns, "rows": rows,
            "vertical_header_width": vertical_width,
            "header_height": header_height, "frame": frame,
            "scrollbar": scrollbar}


def fit_dialog(dialog, table, parent=None, available=None,
               min_width=MIN_WIDTH):
    """Resize dialog so table shows every column and row (capped).

    Returns the fit_size() dict plus the measured metrics.
    """
    prepare_table(table)
    metrics = measure(table)
    layout = dialog.layout()
    extra_width = 0
    others = []
    if layout is not None:
        layout.activate()
        margins = layout.contentsMargins()
        extra_width = margins.left() + margins.right()
        for index in range(layout.count()):
            widget = layout.itemAt(index).widget()
            if widget is None or widget is table:
                continue
            others.append(widget)
            min_width = max(min_width,
                            widget.minimumSizeHint().width() + extra_width)
    if available is None:
        available = available_geometry(parent if parent is not None
                                       else dialog)
    common = dict(vertical_header_width=metrics["vertical_header_width"],
                  header_height=metrics["header_height"],
                  frame=metrics["frame"], scrollbar=metrics["scrollbar"],
                  extra_width=extra_width, available=available,
                  min_width=min_width)
    first = fit_size(metrics["columns"], metrics["rows"], **common)
    extra_height = 0
    if layout is not None:
        # Heights of the notes/buttons at the final width (wrapped labels
        # grow when narrow), plus margins and spacing between items.
        inner = first["width"] - extra_width
        spacing = max(0, layout.spacing())
        extra_height = margins.top() + margins.bottom() + spacing * len(others)
        for widget in others:
            if widget.hasHeightForWidth():
                extra_height += widget.heightForWidth(inner)
            else:
                extra_height += widget.sizeHint().height()
    size = fit_size(metrics["columns"], metrics["rows"],
                    extra_height=extra_height, **common)
    table.setMinimumSize(0, 0)
    dialog.setSizeGripEnabled(True)
    dialog.resize(size["width"], size["height"])
    size["metrics"] = metrics
    size["available"] = available
    return size
