"""Render baseline/optimum fields headlessly (run under pvbatch/pvpython).

Usage: pvbatch --force-offscreen-rendering paraview_render.py <input.vtu> \
       <out_dir> <label> <meta.json>

Fields: displacement_magnitude, von_mises_stress and FOS (yield / von Mises,
display-clamped to FOS_CLAMP; T-250: the annotation is the per-part minimum
FOS with its part and material from meta "fos_min", the bar says the clamp). When a displacement vector exists
the pipeline is warped by it with a scale that puts the peak deflection at ~10%
of the bounding-box diagonal; every field uses the same warped shape. Every
image gets ONE scalar bar (its own field) with units and a marker + text at
the maximum (minimum for FOS). T-244 (G-134): surfaces are drawn without mesh
edges above EDGE_CELL_LIMIT cells, and the default camera frames the whole
part with its long axis across the image (_framed_camera). The first model returns its camera, scalar ranges and warp settings
so the second model renders with the same view. Prints one RESULT json line
consumed by core.paraview.
"""

import json
import math
import os
import sys

from paraview.simple import (Calculator, ColorBy,
                             GetActiveViewOrCreate, GetColorTransferFunction,
                             GetScalarBar, Hide, OpenDataFile, Render,
                             SaveScreenshot, Show, Sphere, Text,
                             UpdatePipeline, WarpByVector)

WIDTH, HEIGHT = 1200, 800
FOS_CLAMP = 10.0
FOS_FIELD = "fos"
WARP_FRACTION = 0.10
# T-244 (G-134): above this many cells the mesh edges hide the colour map
# (230k elements read as uniformly dark), so surfaces are drawn without them.
EDGE_CELL_LIMIT = 20000
# Fraction of the image width kept free on the right for the colour bar.
BAR_FRACTION = 0.16
FRAME_MARGIN = 1.12
DISPLACEMENT_ALIASES = ("displacement", "U", "DISPLACEMENT", "disp",
                        "displacement_vector", "Uvec")
RENDERS = (("displacement_magnitude", "disp", "mm", "max", "warped"),
           ("displacement_magnitude", "disp_undeformed", "mm", "max", "undeformed"),
           ("von_mises_stress", "von_mises", "MPa", "max", "undeformed"),
           ("fos", "fos", "-", "min", "undeformed"))
FIELDS = RENDERS

# VTU arrays may use the exporter names or common solver names.
ALIASES = {
    "displacement_magnitude": ("displacement_magnitude", "disp", "U_Magnitude",
                               "U_magnitude", "displacement", "U"),
    "von_mises_stress": ("von_mises_stress", "von_mises", "vonMises",
                         "stress", "S"),
}


def _array_names(source):
    """Point-data array names from the data information, then a fetch fallback."""
    names = []
    try:
        info = source.GetPointDataInformation()
        for index in range(info.GetNumberOfArrays()):
            array = info.GetArray(index)
            if array is not None and array.GetName():
                names.append(array.GetName())
    except Exception:
        pass
    if names:
        return names
    try:
        from paraview import servermanager
        data = servermanager.Fetch(source)
        point_data = data.GetPointData()
        for index in range(point_data.GetNumberOfArrays()):
            array = point_data.GetArray(index)
            if array is not None and array.GetName():
                names.append(array.GetName())
    except Exception:
        pass
    return names


def resolve_field(source, field):
    """Return the real point-array name for a field, or None."""
    if field == FOS_FIELD:
        return FOS_FIELD
    names = _array_names(source)
    aliases = ALIASES.get(field, (field,))
    for candidate in aliases:
        if candidate in names:
            return candidate
    lowered = {name.lower(): name for name in names}
    for candidate in aliases:
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    for candidate in aliases:
        needle = candidate.lower()
        for name in names:
            if needle in name.lower():
                return name
    return None


def _fetch(source):
    from paraview import servermanager
    UpdatePipeline(proxy=source)
    return servermanager.Fetch(source)


def _point_array(source, name):
    data = _fetch(source)
    array = data.GetPointData().GetArray(name)
    return data, array


def resolve_displacement(source):
    """The point-data displacement vector name, or None."""
    names = _array_names(source)
    lowered = {name.lower(): name for name in names}
    for alias in DISPLACEMENT_ALIASES:
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    for name in names:
        if "displacement" in name.lower() and "magnitude" not in name.lower():
            return name
    return None


def _bbox_diagonal(source):
    bounds = _fetch(source).GetBounds()
    return math.sqrt(sum((bounds[2 * i + 1] - bounds[2 * i]) ** 2
                         for i in range(3)))


def _peak_displacement(source, vector):
    """Largest |u| over the point data, or None when the vector is absent."""
    data, array = _point_array(source, vector)
    if array is None:
        return None
    peak = 0.0
    for index in range(array.GetNumberOfTuples()):
        if array.GetNumberOfComponents() >= 3:
            values = array.GetTuple3(index)
        else:
            values = (array.GetTuple1(index), 0.0, 0.0)
        peak = max(peak, math.sqrt(sum(float(value) ** 2 for value in values)))
    return peak


def warp_scale(source, vector, fraction=WARP_FRACTION):
    """Scale that puts the peak deflection at fraction * bbox diagonal."""
    peak = _peak_displacement(source, vector)
    if peak is None or peak <= 0.0:
        return None
    diagonal = _bbox_diagonal(source)
    if diagonal <= 0.0:
        return None
    return float(fraction) * diagonal / peak


def warp_plan(source, supplied_scale=None):
    """Warp decision for a source: mode 'warp', 'undeformed' or 'unavailable'."""
    vector = resolve_displacement(source)
    if vector and supplied_scale:
        return {"mode": "warp", "vector": vector,
                "scale": float(supplied_scale), "fraction": None,
                "shared": True}
    scale = warp_scale(source, vector) if vector else None
    if scale:
        return {"mode": "warp", "vector": vector, "scale": scale,
                "fraction": WARP_FRACTION}
    if vector:
        return {"mode": "undeformed", "vector": vector, "scale": None,
                "reason": "zero or unmeasurable displacement"}
    return {"mode": "unavailable", "vector": None, "scale": None,
            "reason": "no displacement vector"}


def apply_warp(source, vector, scale):
    """WarpByVector on the displacement vector; returns None on failure."""
    warp = WarpByVector(Input=source)
    try:
        warp.Vectors = vector
    except Exception:
        warp.Vectors = ["POINTS", vector]
    warp.ScaleFactor = float(scale)
    UpdatePipeline(proxy=warp)
    return warp


def extra_scalar_fields(source, exclude=()):
    """Additional single-component point arrays, sorted; cheap report note."""
    skip = {name.lower() for name in exclude}
    skip.update(name.lower() for name in
                (FOS_FIELD, "displacement_magnitude", "von_mises_stress"))
    data = _fetch(source)
    point_data = data.GetPointData()
    extra = []
    for name in _array_names(source):
        if name.lower() in skip:
            continue
        array = point_data.GetArray(name)
        if array is not None and array.GetNumberOfComponents() == 1:
            extra.append(name)
    return sorted(extra)


def _extremum(source, field, mode="max"):
    """Max/min point index from the array, then coordinates from the points."""
    data, array = _point_array(source, field)
    if array is None:
        return None
    count = array.GetNumberOfTuples()
    values = []
    for item in range(count):
        try:
            values.append(float(array.GetTuple1(item)))
        except Exception:
            values.append(float("-inf") if mode == "max" else float("inf"))
    if not values:
        return None
    target = max(values) if mode == "max" else min(values)
    index = values.index(target)
    try:
        value = float(array.GetTuple1(index))
    except Exception:
        return None
    if not math.isfinite(value):
        return None
    point = data.GetPoints().GetPoint(index)
    location = [float(point[0]), float(point[1]), float(point[2])]
    return {"value": value, "index": index, "location": location}


def _array_range(source, field):
    _data, array = _point_array(source, field)
    if array is None:
        return None
    low, high = array.GetRange()
    low, high = float(low), float(high)
    if not math.isfinite(low) or not math.isfinite(high):
        return None
    if low == high:
        high = low + 1.0
    return [low, high]


def _isometric_camera(bounds):
    """Standard isometric view: direction (1,1,1), +Z up, parallel, 10% margin."""
    xmin, xmax, ymin, ymax, zmin, zmax = [float(value) for value in bounds]
    center = [(xmin + xmax) / 2.0, (ymin + ymax) / 2.0, (zmin + zmax) / 2.0]
    diagonal = math.sqrt((xmax - xmin) ** 2 + (ymax - ymin) ** 2
                         + (zmax - zmin) ** 2)
    radius = max(diagonal / 2.0, 1e-9)
    step = 1.0 / math.sqrt(3.0)
    distance = radius * 1.1
    return {"position": [center[0] + step * distance,
                         center[1] + step * distance,
                         center[2] + step * distance],
            "focal_point": center,
            "view_up": [0.0, 0.0, 1.0],
            "parallel_scale": radius * 1.1,
            "parallel_projection": True,
            "clipping_range": [max(distance * 0.01, 1e-6), distance * 4.0]}


def probe_points(reader):
    """Report max|U| and whether Points already store X+U."""
    try:
        import numpy as np
        from vtk.util.numpy_support import vtk_to_numpy
        data = _fetch(reader)
        warp = warp_plan(reader)
        vector = warp.get("vector")
        points = data.GetPoints()
        count = points.GetNumberOfPoints()
        raw = vtk_to_numpy(points.GetData()).reshape(count, 3).astype(float)
        bbox_raw = [raw.min(axis=0).tolist(), raw.max(axis=0).tolist()]
        array = data.GetPointData().GetArray(vector) if vector else None
        if array is None:
            return {"max_u": 0.0, "points_displaced": False,
                    "bbox_points": bbox_raw, "bbox_shifted": bbox_raw}
        U = vtk_to_numpy(array).reshape(count, 3).astype(float)
        max_u = float(np.linalg.norm(U, axis=1).max())
        shifted = raw - U
        bbox_shifted = [shifted.min(axis=0).tolist(),
                        shifted.max(axis=0).tolist()]
        delta = float(np.abs(np.array(bbox_raw)
                             - np.array(bbox_shifted)).max())
        raw_plane = planarity(reader)
        tilted = bool(raw_plane and not raw_plane.get("ok"))
        displaced = max_u > 1e-9 and (delta > 1e-9 or tilted)
        return {"max_u": max_u, "points_displaced": displaced,
                "bbox_points": bbox_raw, "bbox_shifted": bbox_shifted,
                "raw_planarity": raw_plane}
    except Exception:
        return {"max_u": 0.0, "points_displaced": False,
                "bbox_points": None, "bbox_shifted": None}


def planarity(source):
    """Top-face normal versus the Z tube axis, in degrees."""
    try:
        import numpy as np
        from vtk.util.numpy_support import vtk_to_numpy
        data = _fetch(source)
        points = data.GetPoints()
        count = points.GetNumberOfPoints()
        P = vtk_to_numpy(points.GetData()).reshape(count, 3).astype(float)
        top_z = float(P[:, 2].max())
        top = P[np.abs(P[:, 2] - top_z) <= max(1e-6, abs(top_z) * 1e-6)]
        if len(top) < 3:
            return None
        centre = top.mean(axis=0)
        cov = (top - centre).T @ (top - centre)
        normal = np.linalg.svd(cov)[2][-1]
        axis = np.array([0.0, 0.0, 1.0])
        cosine = abs(float(np.dot(normal, axis)))
        angle = math.degrees(math.acos(min(1.0, cosine)))
        return {"normal": normal.tolist(), "axis": [0.0, 0.0, 1.0],
                "angle_deg": angle, "ok": angle <= 0.5}
    except Exception:
        return None


def _unit(vector):
    length = math.sqrt(sum(value * value for value in vector))
    if length <= 0.0:
        return [0.0, 0.0, 0.0]
    return [value / length for value in vector]


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0]]


def _dot(a, b):
    return sum(a[i] * b[i] for i in range(3))


def _framed_camera(bounds, width=WIDTH, height=HEIGHT, margin=FRAME_MARGIN,
                   bar_fraction=BAR_FRACTION):
    """T-244 (G-134): an isometric-ish parallel view that frames the whole
    part with its long axis across the image.

    The view direction leans mostly along the shortest bounding-box axis
    (1.0), with 0.45 of the middle and 0.30 of the longest axis, so the
    largest face of the part is seen with depth; +Z stays up unless Z is the
    long axis (then the middle axis is up). The parallel scale fits the
    eight bounding-box corners into the image minus the colour-bar strip on
    the right, and the focal point is moved so the part sits left of it."""
    xmin, xmax, ymin, ymax, zmin, zmax = [float(value) for value in bounds]
    center = [(xmin + xmax) / 2.0, (ymin + ymax) / 2.0, (zmin + zmax) / 2.0]
    spans = [max(xmax - xmin, 0.0), max(ymax - ymin, 0.0), max(zmax - zmin, 0.0)]
    order = sorted(range(3), key=lambda index: (spans[index], index))
    short, mid, long_axis = order
    direction = [0.0, 0.0, 0.0]
    for axis, weight in ((short, 1.0), (mid, 0.45), (long_axis, 0.30)):
        direction[axis] += weight
    direction = _unit(direction)
    up_axis = 2 if long_axis != 2 else mid
    up = [0.0, 0.0, 0.0]
    up[up_axis] = 1.0
    up = _unit([up[i] - _dot(up, direction) * direction[i] for i in range(3)])
    right = _unit(_cross([-value for value in direction], up))
    half_w = half_h = 0.0
    for corner in [(x, y, z) for x in (xmin, xmax) for y in (ymin, ymax)
                   for z in (zmin, zmax)]:
        offset = [corner[i] - center[i] for i in range(3)]
        half_w = max(half_w, abs(_dot(offset, right)))
        half_h = max(half_h, abs(_dot(offset, up)))
    usable = max(1.0 - float(bar_fraction), 0.3)
    aspect = float(width) / float(height)
    scale = max(half_h, half_w / (aspect * usable), 1e-9) * float(margin)
    # Move the focal point right by half the bar strip: the part moves left.
    shift = scale * aspect * float(bar_fraction)
    focal = [center[i] + right[i] * shift for i in range(3)]
    diagonal = math.sqrt(sum(span * span for span in spans)) or 1.0
    distance = diagonal * 2.0
    return {"position": [focal[i] + direction[i] * distance for i in range(3)],
            "focal_point": focal,
            "view_up": up,
            "parallel_scale": scale,
            "parallel_projection": True,
            "clipping_range": [max(distance - diagonal, 1e-6), distance + diagonal],
            "mode": "framed_long_axis", "long_axis": "xyz"[long_axis]}


def _union_bounds(*boxes):
    boxes = [box for box in boxes if box]
    if not boxes:
        return None
    return [min(box[2 * i] for box in boxes) if j == 0 else
            max(box[2 * i + 1] for box in boxes)
            for i in range(3) for j in (0, 1)]


def surface_representation(cells, limit=EDGE_CELL_LIMIT):
    """'Surface With Edges' for small meshes, plain 'Surface' above limit."""
    try:
        cells = int(cells)
    except (TypeError, ValueError):
        cells = 0
    return "Surface With Edges" if 0 < cells <= int(limit) else "Surface"


def _choose_camera(supplied, bounds):
    """An explicit camera wins; otherwise the framed long-axis view (T-244;
    _isometric_camera is the T-182 standard view, kept for reference)."""
    return supplied or _framed_camera(bounds)


def _show_only_bar(view, bars, keep):
    """One colour bar per figure (G-134): hide every other tracked bar."""
    visible = []
    for name, bar in bars.items():
        if bar is None:
            continue
        try:
            bar.Visibility = 1 if name == keep else 0
        except Exception:
            continue
        if name == keep:
            visible.append(name)
    return visible


def _camera_state(view):
    camera = view.GetActiveCamera()
    return {"position": list(camera.GetPosition()),
            "focal_point": list(camera.GetFocalPoint()),
            "view_up": list(camera.GetViewUp()),
            "parallel_scale": float(camera.GetParallelScale()),
            "parallel_projection": bool(camera.GetParallelProjection()),
            "clipping_range": list(camera.GetClippingRange())}


def _apply_camera(view, state):
    if not state:
        return
    # T-244: the view proxy pushes its own CameraParallelProjection (0) to the
    # camera at Render; set the proxy properties too, or the framed parallel
    # view silently renders as a perspective view.
    for prop, key in (("CameraParallelProjection", "parallel_projection"),
                      ("CameraParallelScale", "parallel_scale"),
                      ("CameraPosition", "position"),
                      ("CameraFocalPoint", "focal_point"),
                      ("CameraViewUp", "view_up")):
        value = state.get(key)
        if value is None:
            continue
        try:
            if isinstance(value, bool):
                value = 1 if value else 0
            setattr(view, prop, value)
        except Exception:
            pass
    camera = view.GetActiveCamera()
    if state.get("position"):
        camera.SetPosition(*[float(value) for value in state["position"]])
    if state.get("focal_point"):
        camera.SetFocalPoint(*[float(value) for value in state["focal_point"]])
    if state.get("view_up"):
        camera.SetViewUp(*[float(value) for value in state["view_up"]])
    if state.get("parallel_scale"):
        camera.SetParallelScale(float(state["parallel_scale"]))
    if state.get("parallel_projection") is not None:
        camera.SetParallelProjection(bool(state["parallel_projection"]))
    if state.get("clipping_range"):
        camera.SetClippingRange(*[float(value) for value in state["clipping_range"]])


def _label_text(extremum, value, location):
    if extremum == "min":
        return "min FOS %.4g @ (%.3g, %.3g, %.3g)" % (value, location[0],
                                                       location[1], location[2])
    return "max %.4g @ (%.3g, %.3g, %.3g)" % (value, location[0],
                                               location[1], location[2])


def _mark(view, location, text, radius):
    """Visible red sphere plus a screen-space text annotation."""
    marker = Sphere(Center=location, Radius=radius)
    marker_display = Show(marker, view)
    try:
        marker_display.DiffuseColor = [1.0, 0.0, 0.0]
        marker_display.Ambient = 1.0
        marker_display.Specular = 0.0
    except Exception:
        pass
    note = Text(Text=text)
    note_display = Show(note, view)
    try:
        note_display.TextProperty.FontSize = 16
        note_display.TextProperty.Color = [1.0, 1.0, 1.0]
        try:
            renderer = view.GetRenderer()
            renderer.SetWorldPoint(location[0], location[1], location[2], 1.0)
            renderer.WorldToDisplay()
            dx, dy, _dz = renderer.GetDisplayPoint()
            px = min(max(dx + 18.0, 8.0), WIDTH - 8.0)
            py = min(max(dy + 18.0, 8.0), HEIGHT - 8.0)
            note_display.WindowLocation = "Any Location"
            note_display.Position = [px / float(WIDTH), py / float(HEIGHT)]
        except Exception:
            note_display.WindowLocation = "Lower Left Corner"
    except Exception:
        pass
    return marker, note


def _fos_note(view, fos_min, radius):
    """The per-part minimum FOS: a marker at its location when known, and
    the text (upper left corner otherwise)."""
    if fos_min.get("location"):
        return _mark(view, fos_min["location"], fos_min["text"], radius)
    note = Text(Text=fos_min["text"])
    note_display = Show(note, view)
    try:
        note_display.TextProperty.FontSize = 16
        note_display.TextProperty.Color = [1.0, 1.0, 1.0]
        note_display.WindowLocation = "Upper Left Corner"
    except Exception:
        pass
    return None, note


def _visible_displays(view):
    """Names of visible representations, or None when the view cannot list them."""
    try:
        representations = view.GetRepresentations()
    except Exception:
        return None
    names = []
    for representation in representations or []:
        try:
            if not representation.Visibility:
                continue
        except Exception:
            continue
        try:
            names.append(representation.GetRepresentationName())
        except Exception:
            names.append(str(representation))
    return names


def _hide(view, *proxies):
    for proxy in proxies:
        try:
            Hide(proxy, view)
        except Exception:
            pass


def main(vtu, out_dir, label, meta_path=""):
    os.makedirs(out_dir, exist_ok=True)
    meta = {}
    if meta_path and os.path.isfile(meta_path):
        with open(meta_path, "r") as handle:
            meta = json.load(handle)
    yield_mpa = float(meta.get("yield_mpa") or 0.0)
    label = (label or "optimum").lower()
    wanted = meta.get("fields") or [field[0] for field in RENDERS]

    view = GetActiveViewOrCreate("RenderView")
    # T-244: paraview.simple resets the camera at a view's first Render,
    # which re-zoomed the first figure of every model; keep our camera.
    try:
        import paraview.simple as _simple
        _simple._DisableFirstRenderCameraReset()
    except Exception:
        pass
    view.ViewSize = [WIDTH, HEIGHT]
    view.OrientationAxesVisibility = 1
    reader = OpenDataFile(vtu)
    if reader is None:
        raise SystemExit("cannot open %s" % vtu)

    # Deformed shape: warp by the displacement vector (peak deflection ~10%
    # of the bbox diagonal). Without a vector or with zero displacement the
    # undeformed shape is used and the fact is recorded.
    warp_info = warp_plan(reader, meta.get("warp_scale"))
    warp = (apply_warp(reader, warp_info["vector"], warp_info["scale"])
            if warp_info["mode"] == "warp" else None)
    points_info = probe_points(reader)
    original = reader
    if points_info.get("points_displaced") and warp_info.get("vector"):
        original = apply_warp(reader, warp_info["vector"], -1.0) or reader
    warped = warp if warp is not None else reader

    stress_name = resolve_field(original, "von_mises_stress")
    fos_reason = None
    if yield_mpa <= 0:
        fos_reason = "FOS skipped: set material.yield_mpa in the study"
    elif not stress_name:
        fos_reason = "FOS skipped: no von Mises array"
    calculator = None
    if yield_mpa > 0 and stress_name:
        calculator = Calculator(Input=original)
        calculator.ResultArrayName = FOS_FIELD
        calculator.Function = ("min(%f, %f / max(%s, 0.000001))"
                               % (FOS_CLAMP, yield_mpa, stress_name))
        UpdatePipeline(proxy=calculator)

    extra_fields = extra_scalar_fields(original)

    supplied_camera = meta.get("camera")
    supplied_ranges = meta.get("ranges") or {}
    camera = None
    ranges = {}
    results = {}
    bounds_source = original
    try:
        bounds = _fetch(bounds_source).GetBounds()
        diagonal = math.sqrt(sum((bounds[2 * i + 1] - bounds[2 * i]) ** 2
                                 for i in range(3)))
    except Exception:
        diagonal = 1.0
    min_span = min(bounds[1] - bounds[0], bounds[3] - bounds[2],
                   bounds[5] - bounds[4])
    # T-244: the marker stays visible on long parts (~1 % of the diagonal).
    radius = max(min(diagonal * 0.008, max(min_span * 0.15, diagonal * 0.004)), 1e-9)
    # Frame the undeformed AND the warped shape (the warped figure moves).
    frame_bounds = bounds
    if warp is not None:
        try:
            frame_bounds = _union_bounds(list(bounds), list(_fetch(warp).GetBounds()))
        except Exception:
            frame_bounds = bounds
    camera = _choose_camera(supplied_camera, frame_bounds)
    try:
        cells = int(_fetch(original).GetNumberOfCells())
    except Exception:
        cells = 0
    representation = surface_representation(cells)
    bars = {}

    tracked = []
    for field, slug, unit, mode, variant in RENDERS:
        if wanted and field not in wanted and slug not in wanted:
            continue
        if field == FOS_FIELD and fos_reason:
            results[slug] = {"image": None, "unit": unit, "extremum": mode,
                             "skipped": True, "reason": fos_reason,
                             "field": field, "variant": variant}
            continue
        source = calculator if field == FOS_FIELD else (
            warped if variant == "warped" else original)
        name = (FOS_FIELD if field == FOS_FIELD
                else resolve_field(source, field))
        if source is None:
            results[slug] = {"image": None, "unit": unit, "extremum": mode,
                             "error": "no source for %s" % field,
                             "field": field, "variant": variant}
            continue
        if not name:
            results[slug] = {"image": None, "unit": unit, "extremum": mode,
                             "error": "no point array for %s" % field,
                             "field": field, "variant": variant}
            continue
        try:
            Hide(view=view)
        except Exception:
            pass
        _hide(view, *tracked, reader, warp, calculator)
        tracked.clear()
        display = Show(source, view)
        if display is None:
            raise RuntimeError("no display for %s" % slug)
        tracked.append(display)
        display.SetRepresentationType(representation)
        ColorBy(display, ("POINTS", name))
        display.SetScalarBarVisibility(view, True)

        if field == FOS_FIELD:
            low, high = 0.0, FOS_CLAMP
        elif field in supplied_ranges:
            low, high = [float(value) for value in supplied_ranges[field]]
        else:
            actual = _array_range(source, name)
            low, high = actual if actual else (0.0, 1.0)
        ranges[field] = [low, high]
        try:
            transfer = GetColorTransferFunction(name)
            transfer.RescaleTransferFunction(low, high)
            display.LookupTable = transfer
        except Exception:
            pass
        bar = GetScalarBar(GetColorTransferFunction(name), view)
        if bar is not None:
            title = ("Factor of safety" if field == FOS_FIELD
                     else field.replace("_", " "))
            bar.Title = "%s [%s]" % (title, unit)
            if field == FOS_FIELD:
                # T-250 (G-119): the colour range is a display clamp.
                bar.Title = (meta.get("fos_bar_title")
                             or "Factor of safety [-] (colour clamped at %g)" % FOS_CLAMP)
            bar.Visibility = 1
        bars[name] = bar
        visible_bars = _show_only_bar(view, bars, name)

        _apply_camera(view, camera)
        try:
            view.ResetCameraClippingRange()
        except Exception:
            pass

        extremum = _extremum(source, name, mode)
        marker = note = None
        fos_min = meta.get("fos_min") if field == FOS_FIELD else None
        if fos_min:
            # T-250 (G-119): the per-part minimum FOS (value, part,
            # material), not the minimum of the clamped display field.
            marker, note = _fos_note(view, fos_min, radius)
        elif extremum:
            label_text = _label_text(mode, extremum["value"],
                                     extremum["location"])
            if field == FOS_FIELD and extremum["value"] >= FOS_CLAMP - 1e-9:
                label_text += " (display clamp)"
            marker, note = _mark(view, extremum["location"], label_text, radius)
        Render(view)
        visible = _visible_displays(view)
        if visible is not None and len(visible) != 1:
            raise RuntimeError("visible displays: %s" % ", ".join(visible))
        path = os.path.join(out_dir, "%s_%s.png" % (label, slug))
        SaveScreenshot(path, view, ImageResolution=[WIDTH, HEIGHT])
        _hide(view, marker, note)
        # Hide this field's display before switching source, so trails do not
        # leak into the next screenshot.
        _hide(view, display)
        entry = {"image": path, "unit": unit, "extremum": mode,
                 "range": ranges[field], "field": field,
                 "variant": variant, "planarity": planarity(source),
                 "representation": representation,
                 "scalar_bars": visible_bars}
        if extremum:
            entry.update({"value": round(extremum["value"], 6),
                          "location": [round(value, 6)
                                       for value in extremum["location"]]})
        if fos_min:
            entry["annotation"] = fos_min.get("text")
            entry["fos_min"] = fos_min
        results[slug] = entry

    skipped = [{"field": entry.get("field", slug),
                "variant": entry.get("variant"),
                "reason": entry.get("reason")}
               for slug, entry in results.items() if entry.get("skipped")]
    payload = {"label": label.capitalize(), "fields": results,
               "camera": camera, "ranges": ranges, "skipped": skipped,
               "warp": warp_info, "extra_fields": extra_fields,
               "points_displaced": bool(points_info.get("points_displaced")),
               "points_probe": points_info,
               "planarity": planarity(original),
               "cells": cells, "representation": representation,
               "width": WIDTH, "height": HEIGHT}
    print("RESULT " + json.dumps(payload))


def ranges_for(vtu):
    """Print the raw displacement and von Mises ranges before any warp."""
    reader = OpenDataFile(vtu)
    if reader is None:
        raise SystemExit("cannot open %s" % vtu)
    ranges = {}
    for field in ("displacement_magnitude", "von_mises_stress"):
        name = resolve_field(reader, field)
        if not name:
            continue
        actual = _array_range(reader, name)
        if actual:
            ranges[field] = [float(actual[0]), float(actual[1])]
    print("RANGES " + json.dumps(ranges))


def bounds_for(vtu):
    """Print the raw and warped output bounds for a VTU."""
    reader = OpenDataFile(vtu)
    if reader is None:
        raise SystemExit("cannot open %s" % vtu)
    raw = list(_fetch(reader).GetBounds())
    info = warp_plan(reader)
    warped = (apply_warp(reader, info["vector"], info["scale"])
              if info["mode"] == "warp" else reader)
    warped_bounds = list(_fetch(warped).GetBounds())
    print("BOUNDS " + json.dumps({"raw": raw, "warped": warped_bounds}))


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--probe-points":
        reader = OpenDataFile(sys.argv[2])
        if reader is None:
            raise SystemExit("cannot open %s" % sys.argv[2])
        print("POINTS " + json.dumps(probe_points(reader)))
        sys.exit(0)
    if len(sys.argv) > 2 and sys.argv[1] == "--bounds":
        bounds_for(sys.argv[2])
        sys.exit(0)
    if len(sys.argv) > 2 and sys.argv[1] == "--ranges":
        ranges_for(sys.argv[2])
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        print("SELFTEST_OK")
        sys.exit(0)
    main(sys.argv[1], sys.argv[2],
         sys.argv[3] if len(sys.argv) > 3 else "optimum",
         sys.argv[4] if len(sys.argv) > 4 else "")
