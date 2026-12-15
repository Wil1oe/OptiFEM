"""F-03 mesh convergence check: the maths (T-238). Pure: no FreeCAD, no I/O.

Each target design (the chosen optimum, the baseline) is solved at three mesh
levels h0, h0/r and h0/r^2 at the study's element order. Per quantity (max
displacement, mass, max von Mises overall and per part, min FOS) this module
computes Richardson extrapolation, the observed order p, the fine-grid GCI
(Roache, Fs = 1.25), detects singular or non-monotone sequences and gives a
verdict per quantity, per target and overall, plus a recommendation.

Conventions. Values are given coarse -> fine: f_c (h_c), f_m (h_m), f_f (h_f)
with h_c > h_m > h_f. The steps are d1 = f_m - f_c and d2 = f_f - f_m. A
monotone convergent sequence has d1 * d2 > 0 and |d2| < |d1|. With r21 =
h_m/h_f and r32 = h_c/h_m (Celik et al. 2008, J. Fluids Eng. 130(7)):

    equal ratios r:  p = ln(d1/d2) / ln r
    general:         d1/d2 = r21^p (r32^p - 1) / (r21^p - 1), the relation
                     behind the fixed-point form p = |ln|d1/d2| + q(p)| / ln r21,
                     q(p) = ln((r21^p - s) / (r32^p - s)); solved by bisection
                     so that p <= 0 (a growing step) is found as well
    f_ext  = (r21^p f_f - f_m) / (r21^p - 1)
    GCI_fine = Fs |(f_f - f_m) / f_f| / (r21^p - 1)

p is clamped to [P_MIN, 2 * order]. A quantity is SINGULAR (no converged
value, never a percentage) when the step grows (|d2| >= |d1| with the same
sign: monotone growth), or when the observed p is below P_MIN (a slowly
diverging/creeping sequence, typical of peak stress at a re-entrant contact
edge). Opposite-sign steps are an oscillation: INCONCLUSIVE.

Tolerance: a converged quantity is flagged when |f_f - f_ext| / |f_ext| >
min(5 %, 1/3 of the remaining margin to its constraint), margin relative to
the fine value; or when its constraint pass/fail flips between levels. Mass is
mesh-independent here (CAD volume x density): it must be constant across the
levels, otherwise it is flagged.
"""

import math

SCHEMA = "optifem/convergence/v1"
FS = 1.25
P_MIN = 0.5
TOLERANCE_MAX = 0.05
CONSTANT_REL = 1e-9
MASS_REL = 1e-6
DEFAULT_LEVELS = 3
DEFAULT_RATIO = 1.5
SINGULAR_TEXT = "no converged value (singular)"
OSCILLATING_TEXT = "non-monotone (oscillating): no extrapolation"
MISSING_TEXT = "a level failed or was refused: no extrapolation"
VERDICTS = ("converged", "not converged", "singular-only", "inconclusive")
_RANK = {"converged": 0, "singular-only": 1, "inconclusive": 2, "not converged": 3}

QUANTITIES = (
    {"key": "max_displacement_mm", "label": "max displacement", "short": "displacement",
     "unit": "mm", "limit": "max_displacement_mm", "sense": "max", "stress": False},
    {"key": "mass_kg", "label": "mass", "short": "mass", "unit": "kg",
     "limit": None, "sense": None, "stress": False, "constant": True},
    {"key": "max_stress_mpa", "label": "max von Mises", "short": "stress",
     "unit": "MPa", "limit": "max_stress_mpa", "sense": "max", "stress": True},
    {"key": "min_fos", "label": "min FOS", "short": "FOS", "unit": "-",
     "limit": "required_fos", "sense": "min", "stress": True},
)
PART_PREFIX = "max_stress_mpa:"


def level_sizes(h0, ratio=DEFAULT_RATIO, levels=DEFAULT_LEVELS):
    """[h0, h0/r, h0/r^2, ...] (mm, rounded to 1e-6)."""
    h0, ratio = float(h0), float(ratio)
    return [round(h0 / ratio ** index, 6) for index in range(int(levels))]


def _sign(value):
    return 1.0 if value > 0 else (-1.0 if value < 0 else 0.0)


def _g(p, r21, r32):
    """d1/d2 of f = f0 + C h^p on levels with ratios r32 (coarse pair) and r21
    (fine pair): r21^p (r32^p - 1) / (r21^p - 1); ln r32 / ln r21 at p = 0."""
    if abs(p) < 1e-12:
        return math.log(r32) / math.log(r21)
    return r21 ** p * (r32 ** p - 1.0) / (r21 ** p - 1.0)


def observed_p(ratio_d, r21, r32, low=-20.0, high=40.0):
    """p solving d1/d2 = _g(p): ln(d1/d2)/ln r for equal ratios, else the
    general relation (the equation of the Celik fixed-point form, solved by
    bisection so p <= 0, a growing step, is found too). None when outside."""
    if ratio_d <= 0:
        return None
    if abs(r21 - r32) <= 1e-12 * r21:
        return math.log(ratio_d) / math.log(r21)
    target = math.log(ratio_d)

    def h(p):
        return math.log(_g(p, r21, r32)) - target
    lo, hi = low, high
    try:
        f_lo, f_hi = h(lo), h(hi)
    except (ValueError, OverflowError, ZeroDivisionError):
        return None
    if f_lo * f_hi > 0:
        return lo if abs(f_lo) < abs(f_hi) else hi
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        f_mid = h(mid)
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
        if hi - lo < 1e-13:
            break
    return 0.5 * (lo + hi)


def richardson(values, sizes, order=1, p_min=P_MIN, p_max=None):
    """Observed order, extrapolation and GCI of three levels (coarse->fine).

    Returns {kind, p_raw, p, extrapolated, delta, gci, r21, r32}; kind is
    'constant', 'monotone', 'oscillating', 'diverging' or 'slow' (p_raw
    below p_min). delta and gci are fractions (None unless monotone or
    constant)."""
    f_c, f_m, f_f = (float(value) for value in values)
    h_c, h_m, h_f = (float(size) for size in sizes)
    p_max = float(p_max if p_max is not None else 2 * max(1, int(order or 1)))
    r21, r32 = h_m / h_f, h_c / h_m
    out = {"kind": None, "p_raw": None, "p": None, "extrapolated": None,
           "delta": None, "gci": None, "r21": r21, "r32": r32}
    d1, d2 = f_m - f_c, f_f - f_m
    scale = max(abs(f_c), abs(f_m), abs(f_f), 1e-300)
    eps = CONSTANT_REL * scale
    if abs(d1) <= eps and abs(d2) <= eps:
        out.update(kind="constant", extrapolated=f_f, delta=0.0, gci=0.0)
        return out
    if abs(d1) <= eps:
        out.update(kind="diverging")  # flat, then a jump on refinement
        return out
    if abs(d2) <= eps:
        p = p_max
        out.update(kind="monotone", p_raw=float("inf"), p=p, extrapolated=f_f,
                   delta=0.0, gci=0.0)
        return out
    if d1 * d2 < 0:
        out["kind"] = "oscillating"
        return out
    ratio_d = d1 / d2  # > 0 here
    p_raw = observed_p(ratio_d, r21, r32)
    out["p_raw"] = p_raw
    if p_raw is None or p_raw <= 0:
        # The step grows on refinement (equal ratios: |d2| >= |d1|).
        out["kind"] = "diverging"
        return out
    if p_raw < p_min:
        out["kind"] = "slow"
        return out
    p = min(max(p_raw, p_min), p_max)
    factor = r21 ** p - 1.0
    extrapolated = (r21 ** p * f_f - f_m) / factor
    delta = abs(f_f - extrapolated) / abs(extrapolated) if extrapolated else None
    gci = FS * abs((f_f - f_m) / f_f) / factor if f_f else None
    out.update(kind="monotone", p=p, extrapolated=extrapolated, delta=delta,
               gci=gci)
    return out


def tolerance(fine, limit=None, sense="max"):
    """min(5 %, 1/3 of the remaining margin to the constraint); the margin is
    relative to the fine value. (tolerance, margin) - margin None without a
    limit; a violated constraint gives tolerance 0."""
    if limit is None or fine in (None, 0) or sense is None:
        return TOLERANCE_MAX, None
    fine, limit = abs(float(fine)), float(limit)
    margin = (limit - fine) / fine if sense == "max" else (fine - limit) / fine
    return max(0.0, min(TOLERANCE_MAX, margin / 3.0)), margin


def passes(value, limit, sense):
    if value is None or limit is None or sense is None:
        return None
    return float(value) <= float(limit) if sense == "max" else float(value) >= float(limit)


def assess(quantity, values, sizes, order=1, limit=None):
    """One quantity of one target: values per level (None = missing)."""
    sense = quantity.get("sense")
    out = {"key": quantity["key"], "label": quantity["label"],
           "short": quantity.get("short") or quantity["label"],
           "unit": quantity.get("unit"), "values": list(values),
           "sizes": list(sizes), "limit": limit, "sense": sense,
           "extrapolated": None, "delta_pct": None, "p": None, "p_raw": None,
           "gci_pct": None, "kind": None, "status": None, "text": None,
           "flags": [], "stress": bool(quantity.get("stress"))}
    if len(values) < 3 or any(value is None for value in values):
        out.update(status="inconclusive", text=MISSING_TEXT, kind="missing")
        return out
    data = richardson(values[-3:], sizes[-3:], order)
    out.update(kind=data["kind"], p=data["p"], p_raw=data["p_raw"])
    if quantity.get("constant"):
        spread = (max(values) - min(values)) / max(abs(v) for v in values) \
            if any(values) else 0.0
        out["extrapolated"] = values[-1]
        out["delta_pct"] = 0.0 if spread <= MASS_REL else 100.0 * spread
        out["gci_pct"] = out["delta_pct"]
        if spread > MASS_REL:
            out["flags"].append("%s changes between levels by %.3g%% (expected "
                                "constant)" % (quantity["label"], 100.0 * spread))
            out.update(status="not converged",
                       text="not constant across levels (%.3g%%)" % (100.0 * spread))
        else:
            out.update(status="converged", text="constant across levels")
        return out
    flips = [passes(value, limit, sense) for value in values]
    if limit is not None and len(set(flips)) > 1:
        out["flags"].append("constraint pass/fail flips between levels (%s)"
                            % ", ".join("pass" if item else "fail" for item in flips))
    if data["kind"] in ("diverging", "slow", "oscillating") and quantity.get("measure"):
        # T-247 (B-007): a smoothed stress measure whose three levels lie in a
        # band narrower than the tolerance (min(5 %, 1/3 of the distance to
        # the limit, on either side: the pass/fail cannot flip inside it) has
        # converged to within that band even when its tiny steps are not
        # monotone (Richardson needs monotone steps; at 0.1-1 % they are
        # round-off and node-placement noise). Wider bands keep the verdicts.
        fine = abs(float(values[-1])) or 1e-300
        band = (max(values) - min(values)) / fine
        _allowed, margin = tolerance(values[-1], limit, sense)
        allowed = TOLERANCE_MAX if margin is None else \
            min(TOLERANCE_MAX, abs(margin) / 3.0)
        out["band_pct"] = 100.0 * band
        if band <= allowed and not out["flags"]:
            out.update(status="converged", kind="band", extrapolated=values[-1],
                       delta_pct=100.0 * band, tolerance_pct=100.0 * allowed,
                       margin_pct=None if margin is None else 100.0 * margin,
                       text="converged within a %.2f%% band (steps not monotone)"
                            % (100.0 * band))
            return out
    if data["kind"] in ("diverging", "slow"):
        out.update(status="singular", text=SINGULAR_TEXT)
        return out
    if data["kind"] == "oscillating":
        out.update(status="inconclusive", text=OSCILLATING_TEXT)
        return out
    out["extrapolated"] = data["extrapolated"]
    out["delta_pct"] = None if data["delta"] is None else 100.0 * data["delta"]
    out["gci_pct"] = None if data["gci"] is None else 100.0 * data["gci"]
    allowed, margin = tolerance(values[-1], limit, sense)
    out["tolerance_pct"] = 100.0 * allowed
    out["margin_pct"] = None if margin is None else 100.0 * margin
    if data["delta"] is not None and data["delta"] > allowed:
        out["flags"].append("fine-to-extrapolated change %.2f%% exceeds the tolerance "
                            "%.2f%% (min(5%%, 1/3 of the %s margin))"
                            % (100.0 * data["delta"], 100.0 * allowed,
                               "%.1f%%" % (100.0 * margin) if margin is not None
                               else "n/a"))
    if out["flags"]:
        out.update(status="not converged",
                   text="not converged (%.2f%% to extrapolated)" % out["delta_pct"]
                   if out["delta_pct"] is not None else "not converged")
    else:
        out.update(status="converged",
                   text="converged (%.2f%% to extrapolated)" % (out["delta_pct"] or 0.0))
    return out


def target_verdict(quantities, levels_ok=True):
    """converged / not converged / singular-only / inconclusive for one target."""
    if not levels_ok:
        return "inconclusive"
    statuses = [item["status"] for item in quantities]
    if "not converged" in statuses:
        return "not converged"
    singular = [item for item in quantities if item["status"] == "singular"]
    if any(not item.get("stress") for item in singular):
        return "not converged"
    if "inconclusive" in statuses:
        return "inconclusive"
    if singular:
        return "singular-only"
    return "converged"


def overall_verdict(verdicts):
    verdicts = [item for item in verdicts if item]
    if not verdicts:
        return "inconclusive"
    return max(verdicts, key=lambda item: _RANK.get(item, 2))


# T-247 (B-007): labels of the per-part stress quantity by stress measure.
MEASURE_LABELS = {"peak_away_from_edges": ("M1 (peak away from edges)", "M1"),
                  "percentile": ("M2 (99.5th percentile)", "M2")}
PART_LIMIT_PREFIX = "stress_limit_mpa:"


def quantity_specs(parts=(), measure=None):
    """QUANTITIES plus one max von Mises per part.

    T-247: with a smoothed stress measure (measure = 'peak_away_from_edges'
    or 'percentile') the per-part quantity is that measure, judged against
    the part's own limit (limits["stress_limit_mpa:<part>"]), and the overall
    raw peak is left out (it is singular at tie edges and supports and is
    not the constraint); min FOS is computed from the measure."""
    labels = MEASURE_LABELS.get(measure)
    specs = [spec for spec in QUANTITIES
             if not (labels and spec["key"] == "max_stress_mpa")]
    for part in parts or ():
        if labels:
            specs.append({"key": PART_PREFIX + str(part),
                          "label": "%s %s" % (labels[0], part),
                          "short": "%s %s" % (labels[1], part),
                          "unit": "MPa", "limit": PART_LIMIT_PREFIX + str(part),
                          "sense": "max", "stress": True, "part": str(part),
                          "measure": measure})
            continue
        specs.append({"key": PART_PREFIX + str(part),
                      "label": "max von Mises %s" % part, "short": "stress %s" % part,
                      "unit": "MPa", "limit": "max_stress_mpa", "sense": "max",
                      "stress": True, "part": str(part)})
    return specs


def assess_target(name, level_values, sizes, order, limits, parts=(), levels_ok=True,
                  fos=True, measure=None):
    """All quantities of one target. level_values: one dict per level with the
    quantity keys (None when the level is missing). fos=False leaves min FOS
    out (no part has a yield). measure: the study's stress measure (T-247)."""
    quantities = []
    for spec in quantity_specs(parts, measure=measure):
        if spec["key"] == "min_fos" and not fos:
            continue
        values = [(item or {}).get(spec["key"]) if item is not None else None
                  for item in level_values]
        limit = (limits or {}).get(spec["limit"]) if spec.get("limit") else None
        quantities.append(assess(spec, values, sizes, order, limit))
    verdict = target_verdict(quantities, levels_ok)
    return {"name": name, "verdict": verdict, "quantities": quantities}


def recommendation(targets, finest=None, finalists=None, per_run_s=None, workers=1,
                   location=None):
    """What to do next; never applied automatically.

    finest: {size, order} of the finest admitted level; finalists: number of
    feasible finalists available (3..5 are recommended); per_run_s: the
    measured (or estimated) time of one run at the finest level."""
    verdicts = [target.get("verdict") for target in targets or []]
    overall = overall_verdict(verdicts)
    out = {"verdict": overall, "action": None, "text": None, "size": None,
           "order": None, "finalists": None, "cost_s": None, "applied": False}
    if overall == "not converged" and finest:
        count = 5 if finalists is None else max(1, min(5, int(finalists)))
        cost = (per_run_s * math.ceil(count / float(max(1, int(workers or 1))))
                if per_run_s else None)
        out.update(action="promote", size=finest["size"], order=finest["order"],
                   finalists=count, cost_s=cost)
        out["text"] = ("Promote the finest admitted mesh (%g mm, order %d) with Mesh "
                       "Apply and re-run the top %d feasible finalists%s. Nothing was "
                       "applied." % (float(finest["size"]), int(finest["order"]),
                                     count, " (~%s)" % _duration(cost) if cost else ""))
    elif overall == "singular-only":
        where = (" %s" % location) if location else ""
        out.update(action="none")
        out["text"] = ("Peak stress has no converged value (singular%s); displacement "
                       "and mass are converged and are the measures to trust. Peak "
                       "stress and FOS stay mesh-dependent; a smoothed stress measure "
                       "(B-007) is a later phase. No mesh change recommended."
                       % ("," + where if where else ""))
    elif overall == "inconclusive":
        out.update(action="resume")
        out["text"] = ("Inconclusive: a level is missing or a quantity oscillates. "
                       "Resume the convergence stage to run missing levels; an "
                       "oscillating quantity needs a different refinement (outline "
                       "section 7).")
    elif overall == "converged":
        out.update(action="none")
        out["text"] = "The study mesh is adequate for these targets; no change needed."
    else:
        out.update(action="promote")
        out["text"] = ("Not converged; no finer level was admitted, so no size can be "
                       "recommended on this machine.")
    return out


def _duration(seconds):
    if seconds is None:
        return "n/a"
    seconds = float(seconds)
    if seconds < 90:
        return "%.0f s" % seconds
    if seconds < 5400:
        return "%.0f min" % (seconds / 60.0)
    return "%.1f h" % (seconds / 3600.0)


def _pct(value):
    return "%.1f%%" % value if value is not None else "n/a"


CHECK = chr(0x2713)
DOT = " %s " % chr(0x00B7)


def results_line(payload):
    """Compact Run-tab line, e.g. 'Convergence: displacement ✓ 1.2% ·
    stress singular (contact) · FOS 2.1 Body001' (optimum first)."""
    if not payload:
        return ""
    targets = payload.get("targets") or []
    target = next((item for item in targets if item.get("name") == "optimum"),
                  targets[0] if targets else None)
    if target is None:
        return "Convergence: no target"
    items = []
    by_key = {item["key"]: item for item in target.get("quantities") or []}
    disp = by_key.get("max_displacement_mm")
    if disp:
        items.append(_short_status("displacement", disp))
    stress = by_key.get("max_stress_mpa")
    if stress:
        text = _short_status("stress", stress)
        location = (target.get("location") or {}).get("location")
        if stress.get("status") == "singular" and location:
            text += " (%s)" % location
        items.append(text)
    fos = (target.get("fos") or {}).get("min")
    if fos and fos.get("fos") is not None:
        items.append("FOS %.2g %s" % (fos["fos"], fos.get("part") or ""))
    mass = by_key.get("mass_kg")
    if mass and mass.get("status") != "converged":
        items.append("mass changes")
    line = "Convergence: " + DOT.join(item.strip() for item in items)
    if payload.get("ratio_limited"):
        line += DOT + "ratio %.2f (memory)" % float(payload.get("ratio") or 0)
    return line


def _short_status(name, item):
    status = item.get("status")
    if status == "converged":
        return "%s %s %s" % (name, CHECK, _pct(item.get("delta_pct")))
    if status == "singular":
        return "%s singular" % name
    if status == "not converged":
        return "%s not converged %s" % (name, _pct(item.get("delta_pct")))
    return "%s inconclusive" % name


def tooltip(payload):
    """Multi-line details for the Run tab tooltip."""
    if not payload:
        return ""
    lines = ["Mesh convergence (%s): verdict %s" % (
        ", ".join("%g mm" % level["size"] for level in payload.get("levels") or []),
        (payload.get("overall") or {}).get("verdict"))]
    if payload.get("note"):
        lines.append(payload["note"])
    for target in payload.get("targets") or []:
        lines.append("%s: %s" % (target.get("name"), target.get("verdict")))
        for item in target.get("quantities") or []:
            values = ", ".join("n/a" if value is None else "%.4g" % value
                               for value in item.get("values") or [])
            if item.get("status") == "singular":
                tail = SINGULAR_TEXT
            elif item.get("extrapolated") is not None:
                tail = "extrapolated %.4g, %s, GCI %s" % (
                    item["extrapolated"], _pct(item.get("delta_pct")),
                    _pct(item.get("gci_pct")))
            else:
                tail = item.get("text") or ""
            lines.append("  %s: %s -> %s" % (item.get("label"), values, tail))
        location = target.get("location") or {}
        if location.get("text"):
            lines.append("  max stress %s (%s)" % (location["text"],
                                                   location.get("part")))
    recommendation_text = (payload.get("recommendation") or {}).get("text")
    if recommendation_text:
        lines.append(recommendation_text)
    return "\n".join(lines)


__all__ = ["SCHEMA", "FS", "P_MIN", "SINGULAR_TEXT", "QUANTITIES", "VERDICTS",
           "level_sizes", "richardson", "tolerance", "assess", "assess_target",
           "target_verdict", "overall_verdict", "recommendation", "results_line",
           "tooltip", "quantity_specs", "PART_PREFIX"]
