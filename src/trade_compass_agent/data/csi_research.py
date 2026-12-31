"""Dated observations from the public CSI index browser. Never use stock fallbacks."""
from datetime import date, timedelta
from hashlib import sha256
import re

from trade_compass_agent.data.csi_index import CSI_HOME, _history, _number, _request
from trade_compass_agent.data.providers import ProviderError
from trade_compass_agent.ops.trading_calendar import is_trading_day, next_trading_day

_FILES = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile/"
_CODE = re.compile(r"[0-9]{6}")
_AUX = re.compile(r"[A-Z0-9]+")


def categories():
    rows = _request(CSI_HOME + "index-list/tag-list")["data"]["shareIndexList"]
    choices = {r["tagId"]: r["tagName"] for r in rows if r.get("conditionType") == "index_classify"
               and re.fullmatch("[0-9]+", r["tagId"]) and r.get("tagName")}
    if not choices:
        raise ProviderError("没有可核对的股票指数分类")
    return dict(categories=choices)


def directory(category, page, day):
    """The publisher's directory is current, and may include non-equity and future entries."""
    if not re.fullmatch("[0-9]+", category) or page < 1:
        raise ValueError
    query = dict(sorter=dict(sortField="null", sortOrder=None), pager=dict(pageNum=page, pageSize=100),
                 indexFilter=dict(indexClassify=[category], currency=["CNY"], region=["china_mainland"]))
    doc = _request(CSI_HOME + "index-list/query-index-item", body=query)
    if (doc["currentPage"] != page or doc["pageSize"] != query["pager"]["pageSize"]
            or not isinstance(doc["total"], int) or not isinstance(doc["data"], list)):
        raise ProviderError("指数目录分页不完整")
    items = {}
    for r in doc["data"]:
        if (r.get("assetsClassifyEn") != "Equity" or r.get("regionEn") != "China Mainland"
                or r.get("currencyEn") != "CNY" or not _CODE.fullmatch(r["indexCode"])
                or not r.get("publishDate") or date.fromisoformat(r["publishDate"]) > day):
            continue
        symbol = "CSI:" + r["indexCode"]
        if symbol in items:
            raise ProviderError("指数目录代码重复")
        items[symbol] = dict(name=r["indexName"], category=r["indexClassify"], published=r["publishDate"])
    return dict(page=page, next_page=page + 1 if page * doc["pageSize"] < doc["total"] else None, indices=items)


def _identity(code, start):
    if not _AUX.fullmatch(code):
        raise ValueError
    item = _request(CSI_HOME + "indexInfo/index-basic-info/" + code)["data"]
    if (item["indexCode"] != code or item["currencyEn"] != "CNY" or item["indexType"] != "stock"
            or date.fromisoformat(item["publishDate"]) > start):
        raise ProviderError("指数身份、币种或发布日期不符")
    return item


def _counterpart(code, start):
    """Use the publisher's own association, not a derived code or a namesake net return series."""
    if not _CODE.fullmatch(code):
        raise ValueError
    price = _identity(code, start)
    name = price["indexFullNameCn"]
    if not name.endswith("指数") or name.endswith(("全收益指数", "净收益指数")):
        raise ProviderError("无法核对价格指数")
    label = price["indexShortNameEn"] + " TRI"
    candidates = _request(CSI_HOME + "perf/get-derivative-index", params={"indexCode": code})["data"]
    matches = [x["indexCode"] for x in candidates if x.get("indexNameEn") == label]
    if len(matches) != 1 or matches[0] == code:
        raise ProviderError("没有唯一的人民币全收益辅指数")
    total = _identity(matches[0], start)
    if (total["indexFullNameCn"] != name.removesuffix("指数") + "全收益指数"
            or total["indexShortNameEn"] != label):
        raise ProviderError("全收益系列与价格指数不对应")
    return matches[0]


def _sessions(start, end):
    if not start < end or not is_trading_day(start) or not is_trading_day(end):
        raise ValueError
    current = start
    while current <= end:
        yield current
        current = next_trading_day(current)


def _closes(code, start, end):
    # Page by calendar year. No synthetic OHLC or interpolation across missing sessions.
    close = {}
    while start <= end:
        through = min(end, date(start.year, 12, 31))
        if any(is_trading_day(start + timedelta(days=i)) for i in range((through - start).days + 1)):
            for day, row in _history(code, start, through).items():
                value = _number(row["close"])
                if value <= 0:
                    raise ProviderError("收盘指数点位无效")
                close[day.date()] = value
        start = through + timedelta(days=1)
    return close


def returns(code, start, end):
    """Point series over exactly the same trading sessions, in ascending order."""
    total = _counterpart(code, start)
    expected = list(_sessions(start, end))
    prices = _closes(code, start, end)
    reinvested = _closes(total, start, end)
    if sorted(prices) != expected or sorted(reinvested) != expected:
        raise ProviderError("价格和全收益必须覆盖同一完整交易日区间")
    rows = [[d.isoformat(), prices[d], reinvested[d]] for d in expected]
    return dict(price_code=code, total_code=total, currency="CNY", unit="index_points",
                columns=["day", "price_close", "total_return_close"], rows=rows)


def _table(raw):
    import xlrd

    # Read only the publisher's binary workbook, never HTML or embedded ZIP content.
    if not raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") or len(raw) > 8 * 1024 * 1024:
        raise ProviderError("指数样本文件格式不符")
    try:
        with xlrd.open_workbook(file_contents=raw, on_demand=True) as book:
            sheet = book.sheet_by_index(0)
            return [sheet.row_values(i) for i in range(sheet.nrows)]
    except (xlrd.XLRDError, IndexError) as exc:
        raise ProviderError("样本文件无法读取") from exc


def composition(code, day, *, weights):
    """A membership date and a weight date are different observations."""
    if not _CODE.fullmatch(code):
        raise ValueError
    _identity(code, day)
    suffix = f"cons/{code}cons.xls"
    if weights:
        info = _request(CSI_HOME + "indexInfo/index-details-data", params={"indexCode": code, "fileLang": 2})["data"]
        entry, = info["样本权重"]
        path = entry["filePath"].split("?", 1)[0]
        match = re.fullmatch(re.escape(_FILES) + rf"closeweightlintiao/([0-9]{{8}})/{code}closeweight\.xls", path)
        if not match or match[1] > day.strftime("%Y%m%d"):
            raise ProviderError("无法确认权重文件时点")
        suffix = path.removeprefix(_FILES)
    raw = _request(_FILES + suffix, binary=True)
    header, *rows = _table(raw)
    fields = ["日期Date", "指数代码IndexCode", "成份券代码ConstituentCode", "交易所英文名称Exchange(Eng)"]
    if weights:
        fields.append("权重(%)weight")
    cols = ["".join(cell.split()) for cell in header]
    if not rows or any(cols.count(field) != 1 for field in fields):
        raise ProviderError("无法确认成分表的列含义")
    indices = [cols.index(name) for name in fields]
    exchanges = {"Shanghai Stock Exchange": "SH", "Shenzhen Stock Exchange": "SZ", "Beijing Stock Exchange": "BJ"}
    result = {}
    stamp = rows[0][indices[0]]
    observed = date.fromisoformat(stamp)
    if (stamp != observed.strftime("%Y%m%d") or observed > day or not is_trading_day(observed)
            or (not weights and observed != day) or (weights and stamp != match[1])):
        raise ProviderError("样本或权重日期不符")
    for row in rows:
        d, symbol, issuer, exchange, *pct = (row[i] for i in indices)
        if d != stamp or symbol != code or not _CODE.fullmatch(issuer) or exchange not in exchanges:
            raise ProviderError("成分证券身份或日期不符")
        stock = issuer + "." + exchanges[exchange]
        if stock in result:
            raise ProviderError("成分证券重复")
        result[stock] = _number(pct[0]) if weights else None
    bars = _history(code, observed, observed)
    if len(bars) != 1 or _number(next(iter(bars.values()))["consNumber"]) != len(result):
        raise ProviderError("成分数与发布方当日样本数不符")
    if weights and (any(v < 0 or v > 100 for v in result.values())
                    or abs(sum(result.values()) - 100) > len(result) * 0.0005 + 1e-8):
        raise ProviderError("权重总和不符合发布精度")
    return dict(price_code=code, observed=str(observed), members=sorted(result), file_sha256=sha256(raw).hexdigest(),
                **({"weights_pct": result} if weights else {}))
