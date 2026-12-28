"""Offline paired method checks. No writes to live preferences or model instructions."""
from math import isfinite


def compare(baseline, candidate):
    """Compare the same sealed tasks, keeping uncertainty and operational failures distinct."""
    def index(rows):
        result = {}
        for row in rows:
            key = row["case"]
            if not key or key in result or not row["digest"]:
                raise ValueError("ambiguous trial case")
            if row["status"] not in ("completed", "failed", "incomplete"):
                raise ValueError("unknown trial status")
            if type(row["cost"]) not in (float, int) or not isfinite(row["cost"]) or row["cost"] < 0:
                raise ValueError("invalid trial cost")
            if any(v is not None and type(v) is not bool for v in (row["answer"], row["truth"])):
                raise ValueError("expected a boolean decision or unknown")
            result[key] = row
        return result

    left, right = index(baseline), index(candidate)
    if not left or left.keys() != right.keys():
        raise ValueError("unpaired trial")
    result = dict(gains=[], regressions=[], unsupported=[], failures=[], unknown=[], known=0,
                  cost_delta=sum(right[k]["cost"] - left[k]["cost"] for k in left))
    for key, a in left.items():
        b = right[key]
        if a["digest"] != b["digest"] or a["truth"] != b["truth"]:
            raise ValueError("changed trial basis")
        if a["status"] != "completed" or b["status"] != "completed":
            result["failures"].append(key)
        elif a["truth"] is None:
            result["unknown"].append(key)
            if b["answer"] is not None:
                result["unsupported"].append(key)
        else:
            result["known"] += 1
            if a["answer"] != b["answer"]:
                if b["answer"] == a["truth"]:
                    result["gains"].append(key)
                elif a["answer"] == a["truth"] or a["answer"] is None:
                    result["regressions"].append(key)
    result["decision"] = ("incomplete" if result["failures"] else
                          "hold" if result["regressions"] or result["unsupported"] or not result["gains"]
                          else "review")
    return result
