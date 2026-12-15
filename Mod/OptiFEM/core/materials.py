"""Material CSV import and lookup.

SPECIFICATION 5.4. One row per material, isotropic or orthotropic.

Units are declared by the file, never inferred. The first non-empty line must
be a directive:

    # optifem-units: stress=MPa density=kg/m3

Only the S2 unit set is accepted (stress in MPa, density in kg/m3). Values are
stored exactly as written; nothing is converted.
"""

import csv
import io
from pathlib import Path

CSV_SCHEMA = "optifem/material-csv/v1"
UNITS_DIRECTIVE = "# optifem-units:"

REQUIRED_COLUMNS = ("name", "density")
ISOTROPIC_COLUMNS = ("E", "nu", "yield")
ORTHOTROPIC_COLUMNS = ("E1", "E2", "E3", "nu12", "nu13", "nu23", "G12", "G13", "G23")
OPTIONAL_COLUMNS = ("tensile", "compressive", "friction", "thermal_expansion", "notes")
KNOWN_COLUMNS = set(REQUIRED_COLUMNS + ISOTROPIC_COLUMNS + ORTHOTROPIC_COLUMNS
                    + OPTIONAL_COLUMNS)
SUPPORTED_UNITS = {"stress": "MPa", "density": "kg/m3"}
NUMERIC_COLUMNS = set(ISOTROPIC_COLUMNS + ORTHOTROPIC_COLUMNS
                      + ("density", "tensile", "compressive", "friction",
                         "thermal_expansion"))
# T-251 (G-016): the orientation choices of an orthotropic part
# (study parts[].material_axis.kind). "axis" needs a direction vector and is
# set in study.json only; the material dialog offers the two without one.
# "cylindrical" is the pre-T-251 name of "cylinder_axis" and still accepted.
AXES = ("global", "cylinder_axis")
AXIS_ALIASES = {"cylindrical": "cylinder_axis"}


class MaterialError(ValueError):
    """A CSV problem tied to a row and column."""

    def __init__(self, message, row=None, column=None):
        self.row = row
        self.column = column
        parts = []
        if row is not None:
            parts.append("row %s" % row)
        if column:
            parts.append("column %r" % column)
        self.detail = message
        super().__init__("%s: %s" % (", ".join(parts), message) if parts else message)


def parse_units(text, row=1):
    """Parse 'stress=MPa density=kg/m3' into a validated unit mapping."""
    declared = {}
    for token in str(text).replace(",", " ").split():
        if not token:
            continue
        if "=" not in token:
            raise MaterialError("unit declaration needs key=value, got %r" % token,
                                row, "units")
        key, value = (part.strip() for part in token.split("=", 1))
        if key not in SUPPORTED_UNITS:
            raise MaterialError("unknown unit key %r" % key, row, "units")
        if key in declared:
            raise MaterialError("duplicate unit key %r" % key, row, "units")
        if value.lower() != SUPPORTED_UNITS[key].lower():
            raise MaterialError("unsupported %s unit %r (expected %s)"
                                % (key, value, SUPPORTED_UNITS[key]), row, "units")
        declared[key] = SUPPORTED_UNITS[key]
    missing = [key for key in SUPPORTED_UNITS if key not in declared]
    if missing:
        raise MaterialError("unit declaration is missing %s" % ", ".join(missing),
                            row, "units")
    return declared


def _split(text):
    lines = text.splitlines()
    units = None
    header_index = None
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith(UNITS_DIRECTIVE):
            if units is not None:
                raise MaterialError("duplicate unit declaration", index + 1, "units")
            units = parse_units(stripped[len(UNITS_DIRECTIVE):], index + 1)
            continue
        if stripped.startswith("#"):
            continue
        header_index = index
        break
    if units is None:
        raise MaterialError("missing %r declaration" % UNITS_DIRECTIVE,
                            (header_index or 0) + 1, "units")
    if header_index is None:
        raise MaterialError("file has no header row", 1, "header")
    return lines[header_index:], units


def _number(text, row, column):
    token = str(text).strip()
    if not token:
        return None
    try:
        return float(token)
    except ValueError:
        raise MaterialError("expected a number, got %r" % token, row, column)


def import_text(text, axis="global", source="<text>"):
    """Parse a material CSV and return validated rows."""
    if axis not in AXES and axis not in AXIS_ALIASES:
        raise MaterialError("unknown orthotropic axis %r" % axis, None, "axis")
    rows, units = _split(text)
    reader = csv.DictReader(io.StringIO("\n".join(rows)))
    if reader.fieldnames is None:
        raise MaterialError("file has no header row", 1, "header")
    header = [str(name).strip() for name in reader.fieldnames]
    duplicates = sorted({name for name in header if header.count(name) > 1})
    if duplicates:
        raise MaterialError("duplicate column %r" % duplicates[0], 1, duplicates[0])
    unknown = [name for name in header if name not in KNOWN_COLUMNS]
    if unknown:
        raise MaterialError("unknown column %r" % unknown[0], 1, unknown[0])
    missing = [name for name in REQUIRED_COLUMNS if name not in header]
    if missing:
        raise MaterialError("missing required column %r" % missing[0], 1, missing[0])

    materials = []
    seen = {}
    for offset, raw in enumerate(reader):
        row_number = offset + 2
        record = {key: (value or "").strip() for key, value in raw.items() if key}
        name = record.get("name", "")
        if not name:
            raise MaterialError("material name is required", row_number, "name")
        if name in seen:
            raise MaterialError("duplicate material %r (first at row %d)"
                                % (name, seen[name]), row_number, "name")
        seen[name] = row_number
        if not record.get("density"):
            raise MaterialError("density is required", row_number, "density")

        values = {"name": name, "source": source, "axis": axis, "units": dict(units),
                  "row": row_number}
        for column in NUMERIC_COLUMNS:
            if column in header:
                values[column] = _number(record.get(column), row_number, column)
        for column in OPTIONAL_COLUMNS:
            if column not in NUMERIC_COLUMNS and column in header:
                values[column] = record.get(column) or None

        isotropic = [column for column in ISOTROPIC_COLUMNS if record.get(column)]
        orthotropic = [column for column in ORTHOTROPIC_COLUMNS if record.get(column)]
        if len(isotropic) == len(ISOTROPIC_COLUMNS):
            values["model"] = "isotropic"
            values["E"] = _number(record["E"], row_number, "E")
            values["nu"] = _number(record["nu"], row_number, "nu")
            values["yield"] = _number(record["yield"], row_number, "yield")
        elif len(orthotropic) == len(ORTHOTROPIC_COLUMNS):
            values["model"] = "orthotropic"
            values["axis"] = axis
            for column in ORTHOTROPIC_COLUMNS:
                values[column] = _number(record[column], row_number, column)
            problems = orthotropic_problems(values)
            if problems:
                raise MaterialError("orthotropic constants are not physically "
                                    "admissible: %s" % "; ".join(problems),
                                    row_number, "E1")
        else:
            missing_is = [c for c in ISOTROPIC_COLUMNS if not record.get(c)]
            missing_orth = [c for c in ORTHOTROPIC_COLUMNS if not record.get(c)]
            raise MaterialError(
                "neither a complete isotropic set (missing %s) nor a complete "
                "orthotropic set (missing %s)" % (", ".join(missing_is) or "none",
                                                  ", ".join(missing_orth) or "none"),
                row_number, "E" if "E" in missing_is else missing_is[0])
        materials.append(values)
    if not materials:
        raise MaterialError("file has no material rows", 2, "name")
    return materials


def orthotropic_problems(values):
    """Why E1..G23 cannot be a material, as a list of texts ([] = admissible).

    T-251 (G-016). Positive moduli, |nu_ij| < sqrt(E_i/E_j) for every pair,
    and a positive-definite compliance (Sylvester on the normal 3x3 block;
    the shear block is diagonal and positive once G_ij > 0). nu_ij is the
    Abaqus/CalculiX convention: strain in j from stress in i, so
    nu_ji = nu_ij * E_j / E_i."""
    problems = []
    try:
        e = [float(values[key]) for key in ("E1", "E2", "E3")]
        g = [float(values[key]) for key in ("G12", "G13", "G23")]
        n12, n13, n23 = (float(values[key]) for key in ("nu12", "nu13", "nu23"))
    except (KeyError, TypeError, ValueError):
        missing = [key for key in ORTHOTROPIC_COLUMNS
                   if not isinstance(values.get(key), (int, float))]
        return ["missing or non-numeric %s" % ", ".join(missing or ["value"])]
    for key, value in zip(("E1", "E2", "E3", "G12", "G13", "G23"), e + g):
        if not value > 0.0 or value != value or value == float("inf"):
            problems.append("%s must be > 0 (got %s)" % (key, value))
    if problems:
        return problems
    for key, nu, i, j in (("nu12", n12, 0, 1), ("nu13", n13, 0, 2),
                          ("nu23", n23, 1, 2)):
        bound = (e[i] / e[j]) ** 0.5
        if not abs(nu) < bound:
            problems.append("|%s| = %s must be < sqrt(E%d/E%d) = %.6g"
                            % (key, nu, i + 1, j + 1, bound))
    if problems:
        return problems
    s11, s22, s33 = 1.0 / e[0], 1.0 / e[1], 1.0 / e[2]
    s12, s13, s23 = -n12 / e[0], -n13 / e[0], -n23 / e[1]
    minor = s11 * s22 - s12 * s12
    det = (s11 * (s22 * s33 - s23 * s23) - s12 * (s12 * s33 - s23 * s13)
           + s13 * (s12 * s23 - s22 * s13))
    if not (minor > 0.0 and det > 0.0):
        problems.append("compliance is not positive definite "
                        "(1 - nu12nu21 - nu13nu31 - nu23nu32 - 2nu21nu32nu13 <= 0)")
    return problems


def import_csv(path, axis="global"):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise MaterialError("cannot read %s: %s" % (path, exc))
    return import_text(text, axis=axis, source=str(path))


def lookup(materials):
    """Index imported rows by material name."""
    return {row["name"]: row for row in materials}


def friction_default(materials, name, fallback=None):
    """Per-material default friction for contacts, if the row declares one."""
    row = lookup(materials).get(name)
    if not row:
        raise MaterialError("unknown material %r" % name)
    value = row.get("friction")
    return fallback if value is None else value


# ---------------------------------------------------------------------------
# T-238 (F-03): per-part yield and factor of safety.
#
# One rule for the Constraints tab (stress limit = governing yield / FoS) and
# for FOS everywhere it is reported (report, ParaView labels, results.csv,
# Run tab, convergence):
#   1. an explicit study-level yield (YIELD_OVERRIDE_KEYS, first positive
#      value wins) overrides the yield of every part;
#   2. otherwise each part's material row in the study's materials table
#      (study.materials_file, default materials.csv, beside the study) gives
#      that part's 'yield';
#   3. a part without a yield is skipped for FOS ('FOS skipped for <part>: no
#      yield in materials table'); the other parts still compute.
# The governing part is the one with the lowest yield (Constraints tab) or the
# lowest FOS (FOS = yield_part / peak von Mises of that part).
# ---------------------------------------------------------------------------

YIELD_OVERRIDE_KEYS = ("study.yield_mpa", "material.yield_mpa",
                       "material.yield_strength", "material.Sy",
                       "optimization.limits.yield_mpa")
NO_YIELD_TEXT = "FOS skipped for %s: no yield in materials table"


def _positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and number == number and number != float("inf") \
        else None


def yield_override(study):
    """(value, key) of the first explicit study-level yield, or (None, None)."""
    study = study or {}
    material = study.get("material") or {}
    limits = ((study.get("optimization") or {}).get("limits") or {})
    sources = {"study.yield_mpa": study.get("yield_mpa"),
               "material.yield_mpa": material.get("yield_mpa"),
               "material.yield_strength": material.get("yield_strength"),
               "material.Sy": material.get("Sy"),
               "optimization.limits.yield_mpa": limits.get("yield_mpa")}
    for key in YIELD_OVERRIDE_KEYS:
        value = _positive(sources.get(key))
        if value is not None:
            return value, key
    return None, None


def referenced_parts(study):
    """[(part, material)] in part order; a study without part materials uses
    its study.material.name for one entry named 'model'."""
    referenced = []
    for part in (study or {}).get("parts") or []:
        name = part.get("material")
        if name:
            referenced.append((str(part.get("name") or "?"), str(name)))
    if not referenced:
        fallback = ((study or {}).get("material") or {}).get("name")
        if fallback:
            referenced.append(("model", str(fallback)))
    return referenced


def governing(entries, key="yield_mpa"):
    """The entry with the lowest `key` (first wins on ties), or None. The one
    governing rule of the Constraints tab and of FOS."""
    usable = [entry for entry in entries or []
              if isinstance(entry.get(key), (int, float))]
    if not usable:
        return None
    return min(usable, key=lambda entry: float(entry[key]))


def _table_rows(study, base_dir):
    """({material: row}, error) from the study's materials table."""
    study = study or {}
    filename = study.get("materials_file") or "materials.csv"
    path = Path(base_dir) / filename if base_dir is not None else Path(filename)
    if not path.is_file():
        inline = study.get("material") or {}
        if inline.get("name"):
            row = dict(inline)
            if "yield" not in row and _positive(inline.get("yield_mpa")) is not None:
                row["yield"] = float(inline["yield_mpa"])
            return {str(inline["name"]): row}, None
        return {}, "materials file %r not found" % filename
    axis = ((study.get("material") or {}).get("axis") or "global")
    try:
        return lookup(import_csv(path, axis=axis)), None
    except MaterialError as exc:
        return {}, "materials file %s: %s" % (filename, exc)


def part_yields(study, base_dir, table=None):
    """Each part's yield by the rule above.

    Returns {"source": "override"|"table"|"none", "override": {key, value}
    or None, "parts": [{part, material, yield_mpa, reason}], "governing":
    {part, material, yield_mpa} or None, "error": str or None}."""
    value, key = yield_override(study)
    parts = referenced_parts(study)
    out = {"source": "none", "override": None, "parts": [], "governing": None,
           "error": None}
    if value is not None:
        out["source"] = "override"
        out["override"] = {"key": key, "value": value}
        for part, material in parts or [("model", None)]:
            out["parts"].append({"part": part, "material": material,
                                 "yield_mpa": value, "reason": None,
                                 "source": key})
    else:
        rows, error = (table, None) if table is not None else \
            _table_rows(study, base_dir)
        out["error"] = error
        for part, material in parts:
            row = (rows or {}).get(material)
            yield_mpa = _positive((row or {}).get("yield"))
            reason = None
            if yield_mpa is None:
                reason = NO_YIELD_TEXT % part
            out["parts"].append({"part": part, "material": material,
                                 "yield_mpa": yield_mpa, "reason": reason,
                                 "source": "materials table" if yield_mpa else None})
        if any(item["yield_mpa"] is not None for item in out["parts"]):
            out["source"] = "table"
    lowest = governing(out["parts"])
    if lowest is not None:
        out["governing"] = {"part": lowest["part"], "material": lowest["material"],
                            "yield_mpa": float(lowest["yield_mpa"])}
    return out


def fos_by_part(yields, peaks, overall=None):
    """FOS per part = yield_part / peak von Mises of that part.

    yields: part_yields(); peaks: {part: peak MPa} (may be empty); overall:
    the overall peak, used for a part without its own peak (an older result:
    conservative, and exact when every part has the same yield). Returns
    {"parts": [{part, material, yield_mpa, peak_mpa, fos, peak_source,
    reason}], "min": {fos, part, material, yield_mpa, peak_mpa} or None,
    "skipped": [text], "text": one line}."""
    peaks = dict(peaks or {})
    rows = []
    skipped = []
    for item in (yields or {}).get("parts") or []:
        part = item["part"]
        raw, source = peaks.get(part), "part"
        if raw is None and overall is not None:
            raw, source = overall, "overall"
        try:
            peak = max(0.0, float(raw)) if raw is not None else None
        except (TypeError, ValueError):
            peak = None
        row = {"part": part, "material": item.get("material"),
               "yield_mpa": item.get("yield_mpa"), "peak_mpa": peak,
               "fos": None, "peak_source": source, "reason": item.get("reason")}
        if item.get("yield_mpa") is None:
            skipped.append(item.get("reason") or NO_YIELD_TEXT % part)
        elif peak is None:
            row["reason"] = "FOS skipped for %s: no peak stress for this part" % part
            skipped.append(row["reason"])
        elif peak <= 0:
            row["fos"] = float("inf")
        else:
            row["fos"] = float(item["yield_mpa"]) / peak
        rows.append(row)
    lowest = governing([row for row in rows if row["fos"] is not None], key="fos")
    result = {"parts": rows, "skipped": skipped, "min": None,
              "source": (yields or {}).get("source"),
              "override": (yields or {}).get("override")}
    if lowest is not None:
        result["min"] = {"fos": lowest["fos"], "part": lowest["part"],
                         "material": lowest["material"],
                         "yield_mpa": lowest["yield_mpa"],
                         "peak_mpa": lowest["peak_mpa"],
                         "peak_source": lowest["peak_source"]}
    result["text"] = fos_text(result)
    return result


def _fos_number(value):
    if value is None:
        return "n/a"
    if value == float("inf"):
        return "inf"
    return "%.3g" % value


def fos_text(fos):
    """'min FOS 2.61 (Body001, Hardwood Ash or Iroko (Plug))' or the skip."""
    lowest = (fos or {}).get("min")
    skipped = (fos or {}).get("skipped") or []
    if lowest is None:
        return "; ".join(skipped) or "FOS skipped: no yield for any part"
    text = "min FOS %s (%s, %s)" % (_fos_number(lowest["fos"]), lowest["part"],
                                    lowest.get("material") or "material n/a")
    if skipped:
        text += "; " + "; ".join(skipped)
    return text


__all__ = ["CSV_SCHEMA", "UNITS_DIRECTIVE", "SUPPORTED_UNITS", "MaterialError",
           "AXES", "AXIS_ALIASES", "orthotropic_problems", "parse_units", "import_text", "import_csv", "lookup", "friction_default",
           "YIELD_OVERRIDE_KEYS", "NO_YIELD_TEXT", "yield_override",
           "referenced_parts", "governing", "part_yields", "fos_by_part",
           "fos_text"]
