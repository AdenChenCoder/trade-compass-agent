"""Reconstruct a completed program's point-in-time inputs, never refetch them."""
from collections import Counter
from datetime import date

from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.ops.trading_calendar import prev_trading_day


def coverage(data):
    periods = Counter()
    for row in data.values():
        period = (row.get("financials") or {}).get("REPORTDATE")
        if period:
            periods[str(period)[:10]] += 1
    totals = dict(periods=dict(periods), missing=len(data) - sum(periods.values()))
    if any("statements" in row for row in data.values()):
        totals["statements"] = dict(Counter(k for row in data.values() for k in row.get("statements", {})))
    return totals


def revision(actions, ref):
    """Resolve only an earlier successful independent audit in this turn."""
    prefix, _, number = ref.partition("/")
    if prefix != "audit" or not number.isascii() or not number.isdigit() or len(number) > 10:
        return None
    i = int(number)
    if str(i) != number or i >= len(actions):
        return None
    a = actions[i]
    if a["tool"] != "audit_program" or a["status"] != "historical" or a["same_program"]:
        return None
    if a["request_hash"] != _hash(["audit_program", dict(ref=a["ref"], code=a["code"]), None]):
        raise ValueError("历史复算程序与请求不一致。")
    return a["code"]


def source(history, ref):
    day, _, number = ref.partition("/")
    if day not in history or not number.isascii() or not number.isdigit() or len(number) > 10:
        return None
    actions = history[day]["actions"]
    i = int(number)
    if i >= len(actions) or str(i) != number:
        return None
    a = actions[i]
    if a["tool"] != "run_python" or a["status"] != "observed":
        return None
    return history[day], i


def original_market(root, report, *, metadata=None):
    from trade_compass_agent.evaluation.discovery_native import snapshot

    day = report["day"]
    market = dict(before=report.get("before") or str(prev_trading_day(date.fromisoformat(day))),
                  receipts=report["inputs"])
    if report.get("current_inventory"):
        market["current_inventory"] = True
    packet = dict(day=day, market=market, summaries=report.get("boards"))
    if not report.get("snapshot_hash"):
        raise ValueError("历史样本已改变。")
    return snapshot(root, packet, dict(receipts=report["inputs"]), original_hash=report["snapshot_hash"],
                    metadata=metadata)


def program_evidence(root, actions, day, *, windows=None):
    """Identical inputs on first execution, resume, and historical program audit."""
    from trade_compass_agent.evaluation.discovery_native import _public

    evidence = {}
    for a in actions:
        if a["tool"] == "research_data":
            evidence[a["key"]] = _public(a["receipt"])
        elif a["tool"] == "read_history" and a.get("response") is not None:
            from trade_compass_agent.evaluation import discovery_outcomes
            evidence[a["key"]] = discovery_outcomes.evidence(root, a, day, windows)
        elif a["tool"] == "read_history" and "sample" in a:
            sample = a["sample"]
            if (sample["day"] >= day or a["key"] != sample["day"] + "/sample" or a["status"] != "historical"
                    or a["digest"] != _hash(dict(status="historical", result=sample))):
                raise ValueError("历史抽样回执已改变。")
            evidence[a["key"]] = dict(status="historical", result=dict(sample, market=original_market(root, sample)))
    return evidence


def original_inputs(root, report, i):
    data = original_market(root, report)
    evidence = program_evidence(root, report["actions"][:i], report["day"])
    program = report["actions"][i]
    if (_hash(evidence) != program["evidence_hash"]
            or _hash(["run_python", dict(code=program["code"]), len(evidence)]) != program["request_hash"]):
        raise ValueError("历史程序或其取证范围已改变。")
    return data, evidence


def audit(root, history, ref, code):
    from trade_compass_agent.evaluation.discovery_native import compute

    origin = source(history, ref)
    if origin is None:
        return dict(status="unknown_program")
    report, i = origin
    try:
        data, evidence = original_inputs(root, report, i)
    except (OSError, KeyError, TypeError, ValueError):
        return dict(status="unavailable", gap="historical_inputs_unavailable_or_changed")
    old = report["actions"][i]
    same_program = not code.strip() or code == old["code"]
    result = compute(root, old["code"] if same_program else code, data, evidence)
    if result["status"] == "observed":
        result.update(status="historical", same_output=result["output"] == old["output"])
    return dict(result, coverage=coverage(data), same_program=same_program, original_output=old["output"],
                origin_hash=_hash(report), as_of=report["day"])


def record(actions, index, impact, lesson):
    if not (index.isascii() and index.isdigit() and len(index) < 11 and int(index) < len(actions)
            and impact.strip() and lesson.strip()):
        return dict(status="invalid_request")
    a = actions[int(index)]
    if a["tool"] != "audit_program" or a["status"] != "historical" or a["same_program"]:
        return dict(status="invalid", hint="需引用本轮成功执行独立复算的动作编号。")
    return dict(status="recorded", index=int(index), ref=a["ref"], impact=impact.strip(), lesson=lesson.strip())


def methods(report):
    """Derive links from the immutable action sequence, never from report prose."""
    for i, a in enumerate(report["actions"]):
        if a["tool"] != "record_method" or a["status"] != "recorded" or "trial" in a:
            continue
        bound = record(report["actions"][:i], str(a["index"]), a["impact"], a["lesson"])
        if bound["status"] == "recorded" and bound["ref"] == a["ref"]:
            yield dict(day=report["day"], original=a["ref"], program=f"{report['day']}/{a['index']}",
                       impact=a["impact"], lesson=a["lesson"])


def trial(actions, index, impact, lesson, pairs, programs, disposition="keep"):
    """Bind a transfer claim to two successful executions on the same inputs."""
    if not (index.isascii() and index.isdigit() and len(index) < 11 and int(index) < len(actions)
            and impact.strip() and lesson.strip()):
        return dict(status="invalid_request")
    if disposition not in ("keep", "suspend", "restore"):
        return dict(status="invalid_request")
    i = int(index)
    candidate = actions[i]
    ref = candidate.get("program_ref")
    original = pairs.get(ref)
    if not original:
        return dict(status="invalid", hint="请引用改进程序在本日 rerun_program 成功执行的 index。")

    def matches(a, target):
        return (a["tool"] == "run_python" and a["status"] == "observed"
                and a.get("program_ref") == target and a["code"] == programs[target]
                and a["evidence_hash"] == candidate["evidence_hash"])

    if matches(candidate, ref):
        for j, baseline in enumerate(actions):
            if matches(baseline, original):
                return dict(status="recorded", trial=ref, original=original, index=i, baseline=j,
                            **({"disposition": disposition} if disposition != "keep" else {}),
                            same_output=baseline["output"] == candidate["output"],
                            impact=impact.strip(), lesson=lesson.strip())
    return dict(status="invalid", hint="需在同一批本日证据上成功重跑原程序和改进程序。")


def trials(actions, pairs, programs, *, checkpoint=False):
    for i, a in enumerate(actions):
        if a["tool"] != "record_method" or "trial" not in a:
            continue
        if not checkpoint and a["trial"] not in pairs:
            continue  # History permissions may no longer include the original lesson.
        bound = trial(actions[:i], str(a["index"]), a["impact"], a["lesson"], pairs, programs,
                      a.get("disposition", "keep"))
        if bound["status"] != "recorded" or any(a.get(k) != v for k, v in bound.items()):
            raise ValueError("方法复验记录与执行回执不一致。")
        yield bound


def method_scope(report):
    return (report.get("benchmark_scope"), bool(report.get("live_web")), bool(report.get("sources_enabled", True)))


def design(registration, criterion, through, request, day, scope, prior_scopes, programs, actions):
    """Bind a future check to the two actual programs. No results from this day are eligible."""
    if not isinstance(criterion, str) or not criterion.strip() or not isinstance(through, str):
        return None
    try:
        if not day < through == str(date.fromisoformat(through)):
            return None
    except ValueError:
        return None
    if "trial" in registration:
        original = registration["original"]
        program = registration["trial"]
        if prior_scopes.get(program.partition("/")[0]) != scope:
            return None
        code = programs[program]
    else:
        original = registration["ref"]
        program = f"{day}/{registration['index']}"
        code = actions[registration["index"]]["code"]
    if prior_scopes.get(original.partition("/")[0]) != scope or programs[original] == code:
        return None
    commitment = dict(day=day, program=program, through=through, criterion=criterion.strip())
    basis = [commitment, request, scope, original, programs[original], code]
    return dict(commitment, digest=_hash(basis))


def designs(day, scope, prior_scopes, actions, pairs, programs):
    """Validate again when resuming and when rebuilding a workspace from completed history."""
    for i, a in enumerate(actions):
        if "forward" not in a:
            continue
        if a["tool"] != "record_method" or a["status"] != "recorded" or not isinstance(a["forward"], dict):
            raise ValueError("无法核对事先登记的检验。")
        args = (actions[:i], str(a["index"]), a["impact"], a["lesson"])
        if "trial" in a:
            bound = trial(*args, pairs, programs, a.get("disposition", "keep"))
        else:
            bound = record(*args)
        if bound["status"] != "recorded" or any(a.get(k) != v for k, v in bound.items()):
            raise ValueError("事先登记的检验与复算记录不一致。")
        plan = a["forward"]
        expected = design(bound, plan.get("criterion"), plan.get("through"), a["request_hash"],
                          day, scope, prior_scopes, programs, actions)
        if plan != expected:
            raise ValueError("事先登记的判据或程序已改变。")
        yield plan
