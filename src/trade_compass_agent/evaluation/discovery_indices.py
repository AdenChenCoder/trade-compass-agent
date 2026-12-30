"""Index data in the existing evidence directory. Only dated observations can support a judgment."""
from datetime import date, datetime
import re

from trade_compass_agent.data import csi_research as issuer
from trade_compass_agent.data.csi_index import CSIFetchError
from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.evaluation.agent_research import _hash
from trade_compass_agent.evaluation.discovery_shadow import ZONE

HELP = ("CSI/catalog 取当期境内股票指数分类，CSI/list/分类编号/页码 从第 1 页查看六位代码。"
        "CSI:六位代码/returns/开始日/结束日 按 YYYY-MM-DD 两交易日查询同币种价格和全收益收盘点位，"
        "后者含现金分红再投资。区间自选，不晚于观察日。历史曲线按发布日回溯，可能有事后修订。"
        "CSI:六位代码/members 和 /weights 分别为样本和权重，日期可不同。目录和成分不回填往期。"
        "不从价格推断分红预期；用成分核实覆盖面并区分原样本和指数。")
_SPAN = re.compile(r"returns/([0-9]{4}-[0-9]{2}-[0-9]{2})/([0-9]{4}-[0-9]{2}-[0-9]{2})")
_LIST = re.compile(r"list/([0-9]+)/([1-9][0-9]*)")
_ID = re.compile("CSI:([0-9]{6})")


def _load(subject, tool, day, latest):
    if day > latest:
        return dict(gap="unclosed_day")
    if subject == "CSI" and day == latest:
        if tool == "catalog":
            return issuer.categories()
        if match := _LIST.fullmatch(tool):
            return issuer.directory(match[1], int(match[2]), day)
    code = _ID.fullmatch(subject)
    if code and (span := _SPAN.fullmatch(tool)):
        start, end = map(date.fromisoformat, span.groups())
        if start < end <= day:
            return issuer.returns(code[1], start, end)
        return dict(gap="invalid_period")
    if day != latest:
        return dict(gap="historical_directory_unavailable")
    if code and tool in {"members", "weights"}:
        return issuer.composition(code[1], day, weights=tool == "weights")
    return dict(gap="outside_catalog")


def fetch(subject, tool, day, latest):
    try:
        result = _load(subject, tool, date.fromisoformat(day), latest)
        status = "unavailable" if "gap" in result else "observed"
    except (CSIFetchError, TimeoutError) as exc:
        result, status = dict(cause=type(exc).__name__), "execution_failed"
    except (ProviderError, KeyError, IndexError, ValueError, TypeError, AttributeError, ArithmeticError) as exc:
        result, status = dict(gap="index_data_unverified", cause=type(exc).__name__), "unavailable"
    return dict(source="csindex", subject=subject, as_of=day, tool=tool, captured=datetime.now(ZONE).isoformat(),
                status=status, result=result, digest=_hash(result))


def description(receipt):
    """Display only the period actually read. The current tool directory is never an observation."""
    code = _ID.fullmatch(receipt["subject"])
    result, day, tool = receipt["result"], receipt["as_of"], receipt["tool"]
    if not code or receipt.get("source") != "csindex" or result.get("price_code") != code[1]:
        return None
    try:
        if span := _SPAN.fullmatch(tool):
            a, b = result["rows"][0], result["rows"][-1]
            if (a[0] != span[1] or b[0] != span[2] or not a[0] < b[0] <= day
                    or result["unit"] != "index_points" or result["currency"] != "CNY"):
                return None
            price, total = (100 * (b[i] / a[i] - 1) for i in (1, 2))
            return (f"{receipt['subject']} · {a[0]} 至 {b[0]}，价格 {price:+.2f}%，"
                    f"全收益 {total:+.2f}%（{result['total_code']}，人民币，含分红再投资）。")
        if tool in {"weights", "members"} and result["observed"] <= day:
            label = "权重" if tool == "weights" else "样本"
            return f"{receipt['subject']} · {result['observed']} 的{label}，共 {len(result['members'])} 只。"
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError):
        return None
    return None
