"""Constraint evaluation and normalized margins."""


def evaluate(results, study):
    values = {}
    for constraint in study.get("constraints") or []:
        kind = constraint.get("kind")
        key = constraint.get("id", kind)
        if kind == "stress":
            values[key] = results.get("max_stress", 0.0)
        elif kind == "displacement":
            values[key] = results.get("displacement", 0.0)
        elif kind == "rotation":
            values[key] = results.get("rotation_deg", 0.0)
        elif kind == "bolt_force":
            values[key] = results.get("bolt_force", 0.0)
        elif kind == "mass":
            values[key] = results.get("mass", 0.0)
        else:
            values[key] = results.get(kind, 0.0)
    return values


def margins(values, study):
    result = {}
    for constraint in study.get("constraints") or []:
        key = constraint.get("id", constraint.get("kind"))
        limit = constraint.get("limit")
        if isinstance(limit, dict):
            limit = limit.get("value")
        if limit in (None, 0):
            result[key] = 0.0
            continue
        value = values.get(key, 0.0)
        more = constraint.get("more_is_better", False)
        result[key] = (value - limit) / abs(limit) if more else (limit - value) / abs(limit)
    return result


def feasible(margins_map):
    return all(value >= 0 for value in margins_map.values())


__all__ = ["evaluate", "margins", "feasible"]
