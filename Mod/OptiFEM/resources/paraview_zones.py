"""T-247 (B-007): draw the singular zones excluded from M1 (run under pvbatch).

Usage: pvbatch --force-offscreen-rendering paraview_zones.py <zones.vtu> \
       <out.png> <markers.json>

zones.vtu is core.stress_measure.write_zone_vtu(): the external surface of
every part with the point field 'singular_zone' (1 = within d of a tie/contact
boundary edge, the fixed face or the load face; 0 = kept). The image shows the
excluded zones in red over the kept surface in grey, with a small sphere at
each part's M1 location (markers.json: [{"part", "xyz", "value"}]) and the
governing part's label. Prints ZONES_OK <png> on success.
"""

import json
import math
import sys

from paraview.simple import (ColorBy, GetActiveViewOrCreate, GetColorTransferFunction,
                             OpenDataFile, Render, SaveScreenshot, Show, Sphere, Text)

WIDTH, HEIGHT = 1400, 900


def main(vtu, out_png, markers_path):
    try:
        import paraview.simple as _simple
        _simple._DisableFirstRenderCameraReset()
    except Exception:
        pass
    view = GetActiveViewOrCreate("RenderView")
    view.ViewSize = [WIDTH, HEIGHT]
    view.OrientationAxesVisibility = 1
    reader = OpenDataFile(vtu)
    display = Show(reader, view)
    ColorBy(display, ("POINTS", "singular_zone"))
    lut = GetColorTransferFunction("singular_zone")
    lut.RGBPoints = [0.0, 0.78, 0.78, 0.78, 1.0, 0.85, 0.12, 0.12]
    lut.RescaleTransferFunction(0.0, 1.0)
    lut.AutomaticRescaleRangeMode = "Never"
    display.SetScalarBarVisibility(view, False)
    bounds = reader.GetDataInformation().GetBounds()
    diagonal = math.sqrt(sum((bounds[2 * i + 1] - bounds[2 * i]) ** 2 for i in range(3)))
    markers = []
    try:
        with open(markers_path, "r") as handle:
            markers = json.load(handle)
    except Exception:
        markers = []
    for item in markers:
        xyz = item.get("xyz") or []
        if len(xyz) != 3:
            continue
        sphere = Sphere(Center=[float(v) for v in xyz], Radius=max(diagonal * 0.006, 1.0))
        shown = Show(sphere, view)
        shown.AmbientColor = shown.DiffuseColor = (
            [0.1, 0.3, 0.9] if item.get("governing") else [0.1, 0.6, 0.2])
    title = Text(Text="Grey: kept for M1; red: singular zones (within d of tie/contact "
                      "boundary edges, the fixed face and the load face); spheres: M1 "
                      "per part (blue: governing)")
    shown = Show(title, view)
    shown.FontSize = 11
    shown.WindowLocation = "Upper Center"
    xmin, xmax, ymin, ymax, zmin, zmax = [float(value) for value in bounds]
    center = [(xmin + xmax) / 2.0, (ymin + ymax) / 2.0, (zmin + zmax) / 2.0]
    radius = max(diagonal / 2.0, 1e-9)
    points = [item["xyz"] for item in markers if len(item.get("xyz") or []) == 3]
    if len(points) >= 2:
        # Frame the parts' M1 locations (the joint), not a long free leg.
        lo = [min(float(p[i]) for p in points) for i in range(3)]
        hi = [max(float(p[i]) for p in points) for i in range(3)]
        span = math.sqrt(sum((hi[i] - lo[i]) ** 2 for i in range(3)))
        center = [(lo[i] + hi[i]) / 2.0 for i in range(3)]
        radius = min(radius, max(0.75 * span, 0.08 * diagonal))
    view.CameraFocalPoint = center
    view.CameraPosition = [center[0] + radius * 1.6, center[1] - radius * 0.6,
                           center[2] + radius * 1.0]
    view.CameraViewUp = [0.0, 0.0, 1.0]
    view.CameraParallelProjection = 1
    view.CameraParallelScale = radius * 0.62
    Render(view)
    SaveScreenshot(out_png, view, ImageResolution=[WIDTH, HEIGHT])
    print("ZONES_OK %s" % out_png)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "")
