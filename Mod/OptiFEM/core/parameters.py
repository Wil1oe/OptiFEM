"""Parameter-space building, LHS sampling, decoding, and validation."""

import math
import random
from dataclasses import dataclass, field



def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def fixed_reason(item):
    """Why a parameter cannot be sampled, or None when it has a usable range.

    Auto-fixed parameters are excluded from sampling and held at their model
    value. The reason is recorded so the UI and study.json can show why.
    """
    kind = item.get("type") or ("categorical" if item.get("values") else "continuous")
    if kind == "derived":
        return "derived"
    if kind in ("discrete", "categorical"):
        if list(item.get("values") or []):
            return None
        # A discrete grid can also come from min/max/step (see _discrete_values).
        low, high, step = item.get("min"), item.get("max"), item.get("step")
        if (_is_number(low) and _is_number(high) and _is_number(step) and step > 0):
            return None
        return "no values"
    step = item.get("step")
    if _is_number(step) and step <= 0:
        return "invalid step"
    if not _is_number(item.get("min")) or not _is_number(item.get("max")):
        return "no range"
    return None


def _discrete_values(variable):
    values = list(variable.get("values") or [])
    if values:
        return values
    low = variable.get("min")
    high = variable.get("max")
    step = variable.get("step")
    if (variable.get("type") == "integer" and step is None
            and _is_number(low) and _is_number(high)):
        # T-258 (G-146): the GUI saves an integer as min/max only; step is 1.
        first = int(math.ceil(float(low)))
        last = int(math.floor(float(high)))
        return list(range(first, last + 1))
    if _is_number(low) and _is_number(high) and _is_number(step) and step > 0:
        count = int(round((float(high) - float(low)) / float(step)))
        return [float(low) + index * float(step) for index in range(count + 1)]
    return []


def encode(space, values):
    """Map one value mapping to normalised [0, 1] coordinates."""
    row = []
    for variable in space.variables:
        name = variable["name"]
        if name not in values:
            raise ValueError("missing value for %s" % name)
        value = values[name]
        kind = variable["type"]
        if variable.get("fixed"):
            coordinate = 0.0
        elif kind == "continuous":
            low = float(variable["min"])
            high = float(variable["max"])
            if high <= low:
                raise ValueError("%s has an empty range" % name)
            coordinate = (float(value) - low) / (high - low)
        elif kind in ("discrete", "categorical", "integer"):
            options = _discrete_values(variable)
            if not options:
                raise ValueError("%s has no legal values" % name)
            try:
                index = options.index(value)
            except ValueError:
                raise ValueError("%s=%r is not a legal value" % (name, value))
            coordinate = index / float(len(options) - 1) if len(options) > 1 else 0.0
        else:
            coordinate = 0.0
        if not (0.0 <= coordinate <= 1.0):
            raise ValueError("%s is outside its bounds" % name)
        row.append(coordinate)
    return row


def decode(space, row):
    """Map normalised [0, 1] coordinates to typed values, enforcing bounds."""
    result = {}
    if len(row) != len(space.variables):
        raise ValueError("expected %d coordinates, got %d"
                         % (len(space.variables), len(row)))
    for variable, coordinate in zip(space.variables, row):
        coordinate = float(coordinate)
        if not (0.0 <= coordinate <= 1.0):
            raise ValueError("%s coordinate %r is outside [0, 1]"
                             % (variable["name"], coordinate))
        kind = variable["type"]
        if variable.get("fixed"):
            result[variable["name"]] = variable.get("value")
            continue
        if kind == "continuous":
            low = float(variable["min"])
            high = float(variable["max"])
            result[variable["name"]] = low + (high - low) * coordinate
        elif kind in ("discrete", "integer", "categorical"):
            options = _discrete_values(variable)
            if not options:
                raise ValueError("%s has no legal values" % variable["name"])
            index = int(round(coordinate * (len(options) - 1)))
            index = min(len(options) - 1, max(0, index))
            result[variable["name"]] = options[index]
        else:
            result[variable["name"]] = coordinate
    return result


def latin_hypercube(dimensions, samples, seed=0):
    """Seeded LHS: one sample per equal-probability bin in every dimension."""
    if dimensions <= 0 or samples <= 0:
        return []
    rng = random.Random(seed)
    columns = []
    for _ in range(dimensions):
        bins = list(range(samples))
        rng.shuffle(bins)
        columns.append([(bin_index + rng.random()) / samples for bin_index in bins])
    return [[columns[d][i] for d in range(dimensions)] for i in range(samples)]


def sample_lhs(space, samples, seed=0):
    """Decoded LHS rows; fixed variables stay at their declared value."""
    active = [index for index, variable in enumerate(space.variables)
              if not variable.get("fixed") and variable["type"] != "derived"]
    rows = latin_hypercube(len(active), samples, seed)
    decoded = []
    for row in rows:
        values = {}
        for variable in space.variables:
            if variable.get("fixed"):
                values[variable["name"]] = variable.get("value")
            elif variable["type"] == "derived":
                values[variable["name"]] = variable.get("value")
        for slot, index in enumerate(active):
            variable = space.variables[index]
            coordinate = row[slot]
            kind = variable["type"]
            if kind == "continuous":
                low = float(variable["min"])
                high = float(variable["max"])
                values[variable["name"]] = low + (high - low) * coordinate
            else:
                options = _discrete_values(variable)
                position = int(round(coordinate * (len(options) - 1)))
                values[variable["name"]] = options[min(len(options) - 1, max(0, position))]
        decoded.append(values)
    return decoded


def validate_values(space, values):
    """Return P002 coupling violations and out-of-range problems."""
    problems = []
    for variable in space.variables:
        name = variable["name"]
        if name not in values:
            problems.append("P001:%s missing" % name)
            continue
        if variable.get("fixed"):
            continue
        kind = variable["type"]
        value = values[name]
        if kind == "continuous":
            if not _is_number(value) or not (float(variable["min"]) <= value <= float(variable["max"])):
                problems.append("P001:%s out of bounds" % name)
        elif kind in ("discrete", "integer", "categorical"):
            if value not in _discrete_values(variable):
                problems.append("P001:%s not a legal value" % name)
    for coupling in space.couplings:
        expression = coupling.get("expression") if isinstance(coupling, dict) else str(coupling)
        try:
            ok = bool(eval(expression, {"__builtins__": {}}, dict(values)))
        except Exception as exc:
            problems.append("P002:%s (%s)" % (expression, exc))
            continue
        if not ok:
            problems.append("P002:%s" % expression)
    return problems


__all__ = ["ParameterSpace", "build_space", "sample", "sample_lhs", "latin_hypercube",
           "encode", "decode", "validate", "validate_values", "order_space_filling",
           "fixed_names", "apply_values", "_discrete_values"]

@dataclass
class ParameterSpace:
    variables: list
    couplings: list = field(default_factory=list)


def build_space(study):
    parameters = (study.get("parameters") or []) if isinstance(study, dict) else (study or [])
    if isinstance(parameters, dict):
        parameters = [dict(value, name=name) for name, value in parameters.items()]
    variables = []
    for item in parameters:
        kind = item.get("type")
        if not kind:
            kind = "categorical" if item.get("values") else "continuous"
        variable = {
            "name": item.get("name") or item.get("id"),
            "type": kind,
            "min": item.get("min"),
            "max": item.get("max"),
            "values": list(item.get("values", [])),
            "step": item.get("step"),
            "fixed": False,
            "fixed_reason": None,
            "value": item.get("value"),
        }
        reason = fixed_reason(variable)
        if reason is None and item.get("fixed"):
            reason = "explicit"
        variable["fixed"] = bool(reason)
        variable["fixed_reason"] = reason
        variables.append(variable)
    return ParameterSpace(variables, list((study.get("couplings") or []) if isinstance(study, dict) else []))


def sample(space, n, seed=0):
    rng = random.Random(seed)
    n = max(0, int(n))
    columns = []
    for variable in space.variables:
        if variable["fixed"] or variable["type"] == "derived":
            columns.append([variable.get("value")] * n)
        elif variable["type"] in ("discrete", "categorical"):
            values = variable["values"] or [variable.get("value")]
            columns.append([values[rng.randrange(len(values))] for _ in range(n)])
        else:
            low = float(variable.get("min", 0.0))
            high = float(variable.get("max", 1.0))
            columns.append([low + (high - low) * rng.random() for _ in range(n)])
    return [[columns[j][i] for j in range(len(columns))] for i in range(n)]


def validate(space, x):
    violations = []
    values = dict(zip([variable["name"] for variable in space.variables], x))
    for coupling in space.couplings:
        expression = coupling.get("expression") if isinstance(coupling, dict) else str(coupling)
        try:
            ok = bool(eval(expression, {"__builtins__": {}}, values))
        except Exception as exc:
            violations.append("%s: %s" % (expression, exc))
            continue
        if not ok:
            violations.append(expression)
    return violations


def order_space_filling(space, X):
    if not X:
        return []
    remaining = list(range(len(X)))
    ordered = [remaining.pop(0)]
    while remaining:
        last = X[ordered[-1]]
        best = min(remaining, key=lambda i: sum((X[i][j] - last[j]) ** 2 for j in range(len(last))))
        remaining.remove(best)
        ordered.append(best)
    return [X[i] for i in ordered]


def sampled_names(space):
    """Names of variables that the DOE may vary."""
    return [variable["name"] for variable in space.variables
            if not variable.get("fixed") and variable["type"] != "derived"]


def fixed_names(space):
    """Names of variables that must keep their declared value."""
    return [variable["name"] for variable in space.variables if variable.get("fixed")]


def apply_values(space, values):
    """Copy a value mapping with fixed variables pinned to their declared value."""
    result = dict(values or {})
    for variable in space.variables:
        if variable.get("fixed") and variable.get("value") is not None:
            result[variable["name"]] = variable["value"]
    return result


__all__ = ["ParameterSpace", "build_space", "sample", "decode", "validate",
           "order_space_filling", "fixed_names", "apply_values", "fixed_reason",
           "sampled_names"]
