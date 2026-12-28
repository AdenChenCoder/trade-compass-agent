"""Read-only, point-in-time comparisons over the original public research universe."""
from datetime import date
import re

from trade_compass_agent.evaluation import discovery_method_audit as audit
from trade_compass_agent.evaluation import discovery_reactions as reactions, discovery_sampling as sampling
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.llm.providers import check_execution_active
from trade_compass_agent.ops.trading_calendar import next_trading_day


HELP = ("read_history 键 起始日/response/截止日 可核查起始日全体样本直至指定收盘，日期用 YYYY-MM-DD，"
        "需已有事前抽样，连续且不晚于本日。返回覆盖数，run_python 的 evidence[同键]['result']['rows'] 按代码给出"
        "起始行业 board、当时是否登记判断或比较 registered、直接取证 access、事前抽中 sampled 和抽取概率 probability，"
        "及区间复合涨跌幅 subject_pct、固定原行业剔除自身后逐日可用同行中位数复合 reference_pct、"
        "两者差额 difference_pp（百分点）。缺报价保留 unavailable。"
        "自行选窗口和判据。事后异动只供查原因，不能证明当时可预见、假设成立或实际收益。")

_KEY = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})/response/([0-9]{4}-[0-9]{2}-[0-9]{2})")


def _series(basis, through):
    sample = basis["sample"]
    session = date.fromisoformat(sample["day"])
    inputs = sample["inputs"]
    if not isinstance(inputs, list) or len(inputs) != 2:
        raise ValueError("缺少起点行情。")
    series = {sample["day"]: dict(inputs=inputs)}
    for key, pair in basis["closes"]:
        session = next_trading_day(session)
        if (key != str(session) or key > through or not isinstance(pair, list)
                or len(pair) != 2 or pair[0] != inputs[1]):
            raise ValueError("观察日不连续。")
        series[key] = dict(inputs=pair)
        inputs = pair
    if str(session) != through or len(series) < 2:
        raise ValueError("观察区间不完整。")
    return series


def _measure(root, basis, through, market):
    sample = basis["sample"]
    start = sample["day"]
    series = _series(basis, through)
    rows = reactions.panel(root, series, start, through, market)
    strata = {(g["board"], g["access"]): (set(g["codes"]), g["size"]) for g in sample["strata"]}
    registered = set(basis["registered"])
    observed = unregistered = observed_sampled = 0
    for code, row in rows.items():
        if row.get("reason") in ("missing_session", "missing_origin"):
            raise ValueError("缺少可核验的交易日行情。")
        board = market[code]["today"]["BOARD_NAME"]
        access = basis["access"].get(code, "no_request")
        row.update(board=board, access=access, registered=code in registered, sampled=False)
        valid = row["status"] == "observed"
        observed += int(valid)
        if code not in registered:
            selected, size = strata[board, access]
            row.update(sampled=code in selected, probability=len(selected)/size)
            unregistered += int(valid)
            observed_sampled += int(valid and code in selected)
    status = "unavailable" if not observed else "observed" if observed == len(rows) else "partial"
    summary = dict(status=status,
                   start=start, through=through, sessions=len(series)-1,
                   universe=len(rows), observed=observed, unregistered=sample["population"],
                   observed_unregistered=unregistered, sampled=sample["sampled"], observed_sampled=observed_sampled,
                   inputs_digest=_hash(basis), rows_digest=_hash(rows))
    return dict(status="historical", result=summary), rows


class Windows:
    """Only this turn's permitted reports and current receipt can authorize a request."""

    def __init__(self, root, history, today, inputs):
        self.root, self.history, self.today, self.inputs = root, history, today, inputs
        self._cache = {}

    def read(self, key):
        if key in self._cache:
            return self._cache[key][1]
        match = _KEY.fullmatch(key)
        if not match or not match[1] < match[2] <= self.today:
            return dict(status="unavailable", gap="invalid_observation_window")
        start, through = match.groups()
        report = self.history.get(start)
        if not report or (report.get("sample") or {}).get("version") != 1:
            return dict(status="unavailable", gap="no_prior_sample")
        try:
            check_execution_active()
            closes = [[k, v["inputs"]] for k, v in sorted(self.history.items()) if start < k <= through]
            if through == self.today:
                closes.append([through, self.inputs])
            market = sampling._verified_market(self.root, report)
            registered, access = sampling.cohorts(market, report["actions"])
            basis = dict(sample=report["sample"], registered=sorted(registered), access=access, closes=closes)
            summary, rows = _measure(self.root, basis, through, market)
        except (KeyError, ValueError, TypeError, OSError, AttributeError, OverflowError):
            check_execution_active()
            return dict(status="unavailable", gap="historical_inputs_unavailable_or_changed")
        self._cache[key] = basis, summary, rows
        return summary

    def basis(self, key):
        return self._cache[key][0] if key in self._cache else None

    def recorded(self, key, basis):
        if key not in self._cache or self.basis(key) != basis:
            raise ValueError("复盘取证范围已改变。")
        return self._cache[key][1:]


def evidence(root, action, day, windows=None):
    """Program audits recompute from bound closes. The transient cache only serves the same turn."""
    key, basis = action["key"], action["response"]
    match = _KEY.fullmatch(key)
    if (not match or not match[1] < match[2] <= day or action["status"] != "historical"
            or action["request_hash"] != _hash(["read_history", {"key": key}, None])
            or basis["sample"]["day"] != match[1]):
        raise ValueError("复盘区间与请求不一致。")
    if windows is not None:
        summary, rows = windows.recorded(key, basis)
    else:
        try:
            market = audit.original_market(root, basis["sample"])
            summary, rows = _measure(root, basis, match[2], market)
        except (KeyError, TypeError, OSError, AttributeError, OverflowError) as exc:
            check_execution_active()
            raise ValueError("复盘资料已改变。") from exc
    if _hash(summary) != action["digest"]:
        raise ValueError("复盘结果与原始回执不一致。")
    return dict(status="historical", result=dict(summary["result"], rows=rows))
