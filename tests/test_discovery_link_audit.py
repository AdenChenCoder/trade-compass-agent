from copy import deepcopy
from datetime import date
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("audit", Path(__file__).parents[1]/"scripts/discovery_link_audit.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_reopen_and_review_either_side():
    a, b = "000001.SZ", "600001.SH"
    docs = {c: dict(article=["AN"+"1"*17+str(i), "公告", "2026-01-01"],
                    doc=dict(pages=[dict(page=1, text="证券代码："+c[:6]+" 运价上涨导致采购成本增长")]))
            for i, c in enumerate([a, b])}
    result = dict(issuers={c: dict(source=d["article"][0], page=1, quote="运价上涨导致采购成本增长",
                                   driver="运价", pricing="未核实", test="复查成本") for c, d in docs.items()},
                  links=[dict(a=a, b=b, reason="同受运输费用影响", invalidate="合同锁价")])
    day = date(2026, 1, 2)
    record = module.assess(day, docs, result)
    def check(current):
        return module.revisit(record, docs, result, date(2026, 1, 3), current)[0]["state"]
    assert check(deepcopy(docs)) == "unchanged"
    assert check({a: docs[a]}) == "gap"
    for code in docs:
        other = deepcopy(docs)
        other[code]["article"][2] = "2026-01-03"
        assert check(other) == "review"
        other[code]["article"][2] = "2026-01-04"
        with pytest.raises(ValueError):
            check(other)
    with pytest.raises(ValueError):
        check({a: docs[b], b: docs[a]})
    record["pairs"][0]["status"] = "verified"
    with pytest.raises(ValueError):
        check(docs)
    result["issuers"][a]["quote"] = "公司经营没有任何变化"
    with pytest.raises(ValueError):
        module.assess(day, docs, result)


def test_issuer_boundary_before_report_year():
    assert module._bound("000001.SZ", "证券代码 : 000001\n2026 年")
    assert not module._bound("000001.SZ", "证券代码 : 0000012")
    assert module._bound("600001.SH", "公司代码：600001 公司简称：样本")
    assert not module._bound("600001.SH", "公司代码：600001")
    assert not module._bound("600001.SH", "证券代码：600001 股票代码：600002")


def test_challenge_requires_two_independent_sources():
    a, b = "000001.SZ", "600001.SH"
    quote = "新订单增长带动销售"
    docs = {c: dict(article=["AN"+str(i)*18, "公告", "2026-01-01"],
                    doc=dict(pages=[dict(page=1, text="证券代码："+c[:6]+" "+quote)]))
            for i, c in enumerate([a, b])}
    result = dict(issuers={c: dict(source=d["article"][0], page=1, quote=quote,
                                   driver="订单", pricing="未知", test="核对交付") for c, d in docs.items()},
                  links=[dict(a=a, b=b, reason="共同需求", invalidate="取消订单")])
    record = module.assess(date(2026, 1, 2), docs, result)
    library = {c: {d["article"][0]: d} for c, d in docs.items()}
    review = dict(a=b, b=a, finding="limited", reason="未见交付", next="查销售",
                  sources=[dict(code=c, article=d["article"][0], quote=quote, page=1) for c, d in docs.items()])

    def read():
        return module.challenge(record, docs, result, [review], library)["rows"][0]["status"]

    assert read() == "limited"
    saved = module.challenge(record, docs, result, [review], library)
    def due(current):
        return module.review_due(record, docs, result, [review], library, saved,
                                 date(2026, 1, 3), docs, current)[0]["state"]

    assert due(library) == "unchanged"
    revised = deepcopy(library)
    revised[a][docs[a]["article"][0]]["doc"]["pages"][0]["text"] += " 更正"
    assert due(revised) == "review"
    del revised[b]
    assert due(revised) == "gap"
    review["sources"].pop()
    assert read() == "gap"
    review["sources"][0]["quote"] = "订单已经全部取消"
    with pytest.raises(ValueError):
        read()
