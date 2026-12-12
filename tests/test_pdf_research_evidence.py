import hashlib
import json
import subprocess
import sys
import time

import pytest

from trade_compass_agent.llm.providers import llm_request_deadline
from trade_compass_agent.runtime import pdf_evidence
from trade_compass_agent.runtime.pdf_metrics import financial_table_facts
from trade_compass_agent.runtime.report_quality import report_facts, report_issues
from trade_compass_agent.runtime.tools import fetch_url


def small_pdf(padding_bytes=0):
    """A tiny generated ruled table; no fonts, external files or network required."""
    stream = b"BT /F1 12 Tf 55 635 Td (Metric) Tj 150 0 Td (Value) Tj ET\nBT /F1 12 Tf 55 605 Td (Revenue) Tj 150 0 Td (100) Tj ET\n"
    stream += b"50 650 m 350 650 l S 50 620 m 350 620 l S 50 590 m 350 590 l S 50 590 m 50 650 l S 200 590 m 200 650 l S 350 590 m 350 650 l S\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"endstream",
    ]
    if padding_bytes:
        objects.append(f"<< /Length {padding_bytes} >>\nstream\n".encode() + b" " * padding_bytes + b"\nendstream")
    result, offsets = b"%PDF-1.4\n", [0]
    for n, body in enumerate(objects, 1):
        offsets.append(len(result))
        result += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    start = len(result)
    result += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    result += b"".join(f"{offset:010} 00000 n \n".encode() for offset in offsets[1:])
    return (
        result
        + f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF".encode()
    )


def table(
    rows, *, top=600, bottom=750, context="主要会计数据和财务指标\n单位：元 币种：人民币", index=1
):
    return {
        "index": index,
        "rows": rows,
        "bbox": [50, top, 550, bottom],
        "context_before": context,
        "row_cells": [
            [
                [50 + col * 100, top + i * 20, 150 + col * 100, top + (i + 1) * 20]
                if cell is not None
                else None
                for col, cell in enumerate(row)
            ]
            for i, row in enumerate(rows)
        ],
    }


def packet():
    header = [
        "项目",
        "本报告期",
        "本报告期比上年同期增减(%)",
        "年初至报告期末",
        "年初至报告期末比上年同期增减(%)",
    ]
    return {
        "schema_version": 1,
        "status": "extracted",
        "sha256": "a" * 64,
        "source_url": "https://example.org/quarter.pdf",
        "retrieved_at": "2026-11-01T10:00:00+08:00",
        "pages": [
            {
                "page": 1,
                "width": 600,
                "height": 800,
                "text": "证券代码：000858\n2025年第二季度报告",
                "tables": [
                    table(
                        [
                            header,
                            [
                                "归属于上市公司股东的净利润",
                                "200,000,000",
                                "3",
                                "1,000,000,000",
                                "10",
                            ],
                        ]
                    )
                ],
            },
            {
                "page": 2,
                "width": 600,
                "height": 800,
                "text": "2025年第二季度报告",
                "tables": [
                    table(
                        [["经营活动产生的现金流量净额", "不适用", "不适用", "300,000,000", "20"]],
                        top=60,
                        bottom=150,
                        context="2025年第二季度报告",
                    )
                ],
            },
        ],
    }


def tool_packet(evidence):
    return [("fetch_url", json.dumps({"pdf_evidence": evidence}))]


def test_real_pdf_decoder_and_normal_tool_entry_preserve_table_cells(monkeypatch):
    body = small_pdf()
    monkeypatch.setattr(
        fetch_url,
        "_fetch_with_redirects",
        lambda *a, **kw: fetch_url._HTTPResult(
            200, "OK", {"content-type": "application/pdf"}, body
        ),
    )
    result = json.loads(fetch_url.tool_fetch_url("https://example.org/report.pdf?token=secret"))
    evidence = result["pdf_evidence"]
    assert evidence["status"] == "extracted" and evidence["page_count"] == 1
    assert evidence["pages"][0]["tables"][0]["rows"] == [["Metric", "Value"], ["Revenue", "100"]]
    assert evidence["pages"][0]["tables"][0]["row_cells"][1][1] == [200, 180, 350, 210]
    assert evidence["pages"][0]["table_lines"] == [1, 2]
    assert "secret" not in json.dumps(result)
    assert (
        evidence["reported_metrics"] == []
    )  # A table without issuer/units isn't verified finance.


@pytest.mark.parametrize("body,truncated", [(b"%PDF-broken", False), (small_pdf(), True)])
def test_failed_or_truncated_pdf_never_becomes_normal_text_evidence(monkeypatch, body, truncated):
    monkeypatch.setattr(
        fetch_url,
        "_fetch_with_redirects",
        lambda *a, **kw: fetch_url._HTTPResult(
            200, "OK", {"content-type": "application/pdf"}, body, truncated=truncated
        ),
    )
    result = json.loads(fetch_url.tool_fetch_url("https://example.org/report.pdf"))
    assert result["unavailable"] is True and result["pdf_evidence"]["reported_metrics"] == []
    assert not report_facts([("fetch_url", json.dumps(result))])


def test_pdf_parser_pipe_and_process_are_cancelled_by_parent_deadline(monkeypatch):
    actual, processes = subprocess.Popen, []

    def blocked(*args, **kwargs):
        p = actual([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        processes.append(p)
        return p

    monkeypatch.setattr(pdf_evidence.subprocess, "Popen", blocked)
    started = time.monotonic()
    with llm_request_deadline(started + 0.12):
        with pytest.raises(TimeoutError):
            pdf_evidence.extract_pdf(b"x" * 1_000_000)
    assert time.monotonic() - started < 1.5 and all(p.poll() is not None for p in processes)


def test_pdf_parser_resumes_large_input_after_a_slow_start(monkeypatch):
    actual = subprocess.Popen
    worker = ("import hashlib,json,sys,time; time.sleep(.2); body=sys.stdin.buffer.read(); "
              "print(json.dumps({'size':len(body),'sha256':hashlib.sha256(body).hexdigest(),"
              "'padding':'x'*100000}))")
    monkeypatch.setattr(pdf_evidence.subprocess, "Popen",
                        lambda *a, **kw: actual([sys.executable, "-c", worker], **kw))
    body = b"sample-pdf-input" * 60000
    with llm_request_deadline(time.monotonic() + 3):
        result = pdf_evidence.extract_pdf(body)
    assert result["size"] == len(body) and result["sha256"] == hashlib.sha256(body).hexdigest()
    assert len(result["padding"]) == 100000


def test_real_pdf_worker_decodes_the_complete_upload_near_the_two_mib_limit():
    limit = 2 * 1024 * 1024
    body = small_pdf(padding_bytes=limit - 1024)
    assert 1_000_001 < len(body) <= limit
    evidence = pdf_evidence.extract_pdf(body)
    assert evidence["status"] == "extracted" and evidence["sha256"] == hashlib.sha256(body).hexdigest()
    assert evidence["pages"][0]["tables"][0]["rows"] == [["Metric", "Value"], ["Revenue", "100"]]


def test_pdf_worker_rejects_one_byte_over_the_limit_before_starting(monkeypatch):
    def unexpected_process(*_args, **_kwargs):
        pytest.fail("oversized input must not start the PDF worker")

    monkeypatch.setattr(pdf_evidence.subprocess, "Popen", unexpected_process)
    body = b"x" * (2 * 1024 * 1024 + 1)
    evidence = pdf_evidence.extract_pdf(body)
    assert evidence == pdf_evidence.unavailable("input_size_limit", body)


def test_pdf_worker_does_not_accept_evidence_for_a_different_input(monkeypatch):
    actual = subprocess.Popen
    worker = ("import hashlib,json,sys; body=sys.stdin.buffer.read(); "
              "print(json.dumps({'status':'extracted','sha256':hashlib.sha256(body[:-1]).hexdigest()}))")
    monkeypatch.setattr(pdf_evidence.subprocess, "Popen",
                        lambda *a, **kw: actual([sys.executable, "-c", worker], **kw))
    body = small_pdf()
    assert pdf_evidence.extract_pdf(body) == pdf_evidence.unavailable("parser_input_mismatch", body)


def test_quarter_and_cumulative_cells_keep_their_headers_units_and_pages():
    rows, gaps = financial_table_facts(packet())
    profit = [r for r in rows if r["metric"] == "归母净利润" and r["kind"] == "amount"]
    assert [(r["period"], r["value"], r["column"]) for r in profit] == [
        ("2025:04-06", "200000000", 2),
        ("2025:01-06", "1000000000", 4),
    ]
    cash = next(r for r in rows if r["metric"] == "经营现金流净额" and r["kind"] == "amount")
    assert cash["page"] == 2 and cash["header_ref"]["page"] == cash["unit_ref"]["page"] == 1
    assert cash["value"] == "300000000" and any("不适用" in gap for gap in gaps)
    assert report_issues("000858 2025年上半年归母净利润1亿元", tool_packet(packet()))
    assert not report_issues(
        "000858 2025年第二季度归母净利润2亿元；2025年上半年归母净利润10亿元", tool_packet(packet())
    )
    assert report_issues(
        "000858归母净利润1亿元", tool_packet(packet())
    )  # Matches neither declared period.


@pytest.mark.parametrize("change", ["unit", "currency", "title", "identity", "parent_statement"])
def test_missing_or_conflicting_meaning_is_not_guessed(change):
    e = packet()
    t = e["pages"][0]["tables"][0]
    if change == "unit":
        t["context_before"] = "主要财务数据"
    if change == "currency":
        t["context_before"] = "主要财务数据 单位：元 币种：美元"
    if change == "title":
        e["pages"][0]["text"] = "证券代码：000858"
        e["pages"][1]["text"] = ""
    if change == "identity":
        e["pages"][0]["text"] += "证券代码：600519"
    if change == "parent_statement":
        t["context_before"] = "母公司利润表 单位：元 币种：人民币"
    assert financial_table_facts(e)[0] == []


def test_bot_pdf_fact_displays_the_original_page_and_attachment_source():
    from trade_compass_agent.runtime.report_contract import EvidenceCatalog

    pdf = packet()
    pdf["source_id"] = "f" * 32
    pdf["symbol"] = "600519"
    candidate = EvidenceCatalog.build(
        [("bot_inspect_pdf_source", json.dumps({"status": "extracted", "pdf_evidence": pdf}, ensure_ascii=False))],
        run_scope="bot-pdf",
    )
    amount, = [fact for fact in candidate.facts.values() if
               fact.metric == "归母净利润" and fact.value == "200000000" and fact.unit == "元"]
    coordinates = json.loads(amount.scope)
    assert amount.entity == "000858"
    assert coordinates["bot_source_id"] == pdf["source_id"]
    assert coordinates["pdf_cell"]["column"] == 2 and coordinates["pdf_cell"]["source_sha256"] == pdf["sha256"]
    assert "原件第 1 页" in amount.display() and "已上传的 PDF" in amount.display()


def test_uploaded_pdf_review_input_keeps_page_text_and_cells_without_repeating_geometry():
    from trade_compass_agent.runtime.report_contract import EvidenceCatalog
    from trade_compass_agent.runtime.report_publication import _review_receipts

    pdf = {**packet(), "status": "partial", "limitations": ["table_limit"]}
    raw = json.dumps({"status": pdf["status"], "pdf_evidence": pdf}, ensure_ascii=False)
    catalog = EvidenceCatalog.build([("bot_inspect_pdf_source", raw), ("fetch_url", raw)], run_scope="pdf-review")
    projected, fetched = _review_receipts(catalog.receipts)
    candidate = json.loads(projected["result"])["pdf_evidence"]
    assert candidate["sha256"] == pdf["sha256"] and candidate["limitations"] == pdf["limitations"]
    for page, original in zip(candidate["pages"], pdf["pages"], strict=True):
        assert page["page"] == original["page"] and page["text"] == original["text"]
        for table, source in zip(page["tables"], original["tables"], strict=True):
            assert table["rows"] == source["rows"] and table["context_before"] == source["context_before"]
            assert "row_cells" not in table and "bbox" not in table
    assert catalog.receipts[0]["result"] == raw and projected["id"] == catalog.receipts[0]["id"]
    assert fetched == catalog.receipts[1]


@pytest.mark.parametrize("entry", ["inspect", "read"])
def test_pdf_report_does_not_publish_original_pages_as_facts(entry):
    from report_contract_helpers import report_facts as model_facts
    from trade_compass_agent.runtime.report_publication import publish_report

    source_id = "b" * 32
    pdf = {**packet(), "name": "第二季度报告.pdf", "source_id": source_id}
    irrelevant = "本报告期为 200,000,000 元。"
    pdf["pages"][0]["text"] += "\n" + irrelevant
    inspected = ("bot_inspect_pdf_source", json.dumps({"status": "extracted", "pdf_evidence": pdf}))
    read = ("bot_read_source", json.dumps({"id": source_id, "name": pdf["name"], "authority": "evidence",
            "media_type": "application/pdf", "content": pdf["pages"][0]["text"], "extraction": pdf}))
    receipts = [read, inspected] if entry == "read" else [inspected]

    def call(_, raw):
        payload = json.loads(raw)
        if "schema" not in payload:
            return json.dumps({"missing": []})
        amount = next(row for row in model_facts(payload) if row["metric"] == "归母净利润" and row["value"] == "1000000000")
        items = [{"type": "fact", "id": "cumulative", "section": "overview", "ref": amount["id"]}]
        if not payload.get("validation_errors"):
            page = next((row for row in payload.get("pdf_pages", []) if irrelevant in row["lines"]), None)
            if page is None:
                page = next(row for row in model_facts(payload) if irrelevant in row["value"])
            ref = source_id if entry == "read" else page["id"]
            items.append({"type": "fact", "id": "raw_page", "section": "overview", "ref": ref})
        return json.dumps({"schema_version": 1, "items": items})

    result = publish_report(task="只核对年初至报告期末的累计归母净利润", draft=irrelevant, tool_results=receipts,
                            run_scope="pdf-report-specific-period", call=call)
    assert result.verification["status"] == "complete"
    assert "1000000000元" in result.text and "原件第 1 页" in result.text
    assert irrelevant not in result.text
    assert any(finding["item_id"] == "raw_page" and finding["code"] == "invalid_evidence"
               for finding in result.artifact["attempts"][0]["findings"])
    assert [(row["tool"], row["result"]) for row in result.artifact["receipts"]] == receipts


@pytest.mark.parametrize("entry", ["inspect", "read", "invalid_range", "another_source"])
def test_pdf_report_publishes_only_selected_original_lines(entry):
    from report_contract_helpers import report_facts as model_facts
    from trade_compass_agent.runtime.report_publication import publish_report

    source_id = "c" * 32
    pdf = {**packet(), "name": "审议通知.pdf", "source_id": source_id}
    line = "方案尚待股东大会审议。"
    pdf["pages"][1]["text"] = f"另项资料\n{line}\n另项决议"
    receipts = [("bot_read_source", json.dumps({"id": source_id, "name": pdf["name"], "authority": "evidence",
                "media_type": "application/pdf", "content": pdf["pages"][1]["text"], "extraction": pdf}))]
    if entry != "read":
        receipts = [("bot_inspect_pdf_source", json.dumps({"status": "extracted", "pdf_evidence": pdf}))]
    if entry == "another_source":
        receipts.append(("bot_read_source", json.dumps({"authority": "evidence", "content": line})))

    def call(_, raw):
        payload = json.loads(raw)
        if "schema" not in payload:
            return json.dumps({"missing": []})
        page = next((row for row in payload.get("pdf_pages", []) if line in row["lines"]), None) if entry != "another_source" else None
        if page is None:
            page = next(row for row in model_facts(payload) if line in row["value"])
        return json.dumps({"schema_version": 1, "items": [{"id": "quote", "type": "pdf_excerpt", "section": "overview",
            "ref": page["id"], "start_line": 2, "end_line": 45 if entry == "invalid_range" else 2}]})

    result = publish_report(task="逐字引用关于方案审议的原句并写明页码", draft="方案已通过。", tool_results=receipts,
                            run_scope="pdf-report-explicit-quote", call=call)
    if entry in {"invalid_range", "another_source"}:
        assert result.verification["status"] == "incomplete" and line not in result.text
        return
    assert result.verification["status"] == "complete"
    assert f"> {line}" in result.text and "原件第 2 页" in result.text and "审议通知.pdf" in result.text
    assert "另项资料" not in result.text and "另项决议" not in result.text and "方案已通过" not in result.text
    excerpt, = result.artifact["published_document"]["items"]
    source = next(row for row in result.artifact["facts"] if row["id"] == result.artifact["reference_bindings"][excerpt["ref"]])
    assert json.loads(source["scope"])["pdf_page"] == {"page": 2, "source_sha256": pdf["sha256"]}


@pytest.mark.parametrize("line_coordinates", [True, False])
def test_cumulative_pdf_observation_cannot_republish_the_comparative_table_row(line_coordinates):
    from report_contract_helpers import report_facts as model_facts
    from trade_compass_agent.runtime.report_publication import publish_report

    pdf = {**packet(), "name": "第二季度报告.pdf", "source_id": "d" * 32}
    page = pdf["pages"][0]
    other_period = "200,000,000"
    row = page["tables"][0]["rows"][1]
    if line_coordinates:
        page["table_lines"] = [4]
        table_text, end_line = " ".join(row), 4
    else:
        table_text, end_line = " ".join(row[:2]) + "\n" + " ".join(row[2:]), 5
    page["text"] += "\n报表未经审计。\n" + table_text
    receipts = [("bot_inspect_pdf_source", json.dumps({"status": "extracted", "pdf_evidence": pdf}))]

    def call(_, raw):
        payload = json.loads(raw)
        if "schema" not in payload:
            return json.dumps({"missing": []})
        amount = next(row for row in model_facts(payload) if row["metric"] == "归母净利润" and row["value"] == "1000000000")
        source = next(entry for entry in payload["pdf_pages"] if entry["page"] == 1)
        items = [{"type": "fact", "id": "cumulative", "section": "overview", "ref": amount["id"]}]
        if not payload.get("validation_errors"):
            items.append({"type": "pdf_excerpt", "id": "copied_row", "section": "overview", "ref": source["id"],
                          "start_line": 3, "end_line": end_line})
        return json.dumps({"schema_version": 1, "items": items})

    result = publish_report(task="核对年初至报告期末累计归母净利润，只列该期数值", draft=other_period,
                            tool_results=receipts, run_scope="cumulative-only", call=call)
    assert result.verification["status"] == "complete"
    assert "1000000000元" in result.text and other_period not in result.text
    assert any(row["item_id"] == "copied_row" and row["code"] == "invalid_evidence"
               for row in result.artifact["attempts"][0]["findings"])
    assert result.artifact["receipts"][0]["result"] == receipts[0][1]


@pytest.mark.parametrize("change", ["new_section", "columns", "skipped_page"])
def test_cross_page_continuation_requires_actual_matching_layout(change):
    e = packet()
    p = e["pages"][1]
    t = p["tables"][0]
    if change == "new_section":
        t["context_before"] += "\n母公司现金流量表"
    if change == "columns":
        t["row_cells"][0][1][0] += 4
    if change == "skipped_page":
        p["page"] = 3
    rows, _ = financial_table_facts(e)
    assert not any(r["metric"] == "经营现金流净额" for r in rows)


def test_swapped_and_duplicate_headers_are_not_interpreted_by_fixed_column_numbers():
    e = packet()
    t = e["pages"][0]["tables"][0]
    t["rows"][0][1], t["rows"][0][3] = t["rows"][0][3], t["rows"][0][1]
    rows, _ = financial_table_facts(e)
    assert (
        next(
            r
            for r in rows
            if r["metric"] == "归母净利润" and r["kind"] == "amount" and r["period"] == "2025:01-06"
        )["value"]
        == "200000000"
    )
    t["rows"][0][3] = t["rows"][0][1]
    rows, gaps = financial_table_facts(e)
    assert not any(r["metric"] == "归母净利润" and r["kind"] == "amount" for r in rows)
    assert any("重复" in gap for gap in gaps)


def test_source_table_growth_uses_exact_metric_and_operand_cells():
    e = packet()
    e["pages"] = e["pages"][:1]
    e["pages"][0]["tables"] = [
        table(
            [
                ["项目", "2025年上半年", "2024年上半年"],
                ["一、营业总收入", "1,200", "1,000"],
                ["其中：营业收入", "1,100", "1,000"],
            ],
            context="合并利润表 单位：万元 币种：人民币",
        )
    ]
    rows, _ = financial_table_facts(e)
    yoy = {r["metric"]: r for r in rows if r["kind"] == "yoy"}
    assert yoy["营业总收入"]["value"] == "20.0" and yoy["营业收入"]["value"] == "10.0"
    assert yoy["营业总收入"]["operand_refs"][0]["column"] == 2
    assert report_issues("000858 2025年上半年营业总收入同比10%", tool_packet(e))
    assert not report_issues("000858 2025年上半年营业总收入0.12亿元，同比20%", tool_packet(e))


def test_pdf_table_provenance_survives_dispatch_and_does_not_trust_forged_normalized_values():
    e = packet()
    e["reported_metrics"] = [{"symbol": "000858", "value": "1"}]
    nested = [
        (
            "dispatch_specialists",
            json.dumps(
                {
                    "results": [
                        {
                            "specialist": "equity_research",
                            "output": json.dumps(
                                {
                                    "research_evidence": {
                                        "schema_version": 1,
                                        "receipts": [
                                            {
                                                "tool": "fetch_url",
                                                "result": json.dumps({"pdf_evidence": e}),
                                            }
                                        ],
                                    }
                                }
                            ),
                        }
                    ]
                }
            ),
        )
    ]
    assert report_facts(nested)["000858"]["reported_metrics"][0]["source_sha256"] == "a" * 64
    assert report_issues("000858 2025年上半年归母净利润1亿元", nested)


def test_frozen_comparison_checks_provided_pdf_without_executing_fetch(tmp_path, monkeypatch):
    from trade_compass_agent.config import AppConfig
    from trade_compass_agent.evaluation.agent_research import ResearchCase, compare_research
    from trade_compass_agent.llm.providers import ChatCompletion
    from types import SimpleNamespace

    case = ResearchCase.model_validate(
        {
            "symbol": "000858",
            "as_of": "2026-11-01T12:00:00+08:00",
            "receipts": [
                {
                    "id": "pdf",
                    "tool": "fetch_url",
                    "source": "frozen",
                    "observed_at": "2025-06-30T23:59:59+08:00",
                    "available_at": "2026-11-01T10:00:00+08:00",
                    "payload": {"pdf_evidence": packet()},
                }
            ],
        }
    )
    monkeypatch.setattr(
        fetch_url, "tool_fetch_url", lambda *a: pytest.fail("frozen comparison fetched live data")
    )
    result = compare_research(
        case,
        AppConfig(data_dir=tmp_path / "data", memory_dir=tmp_path / "memory"),
        variants=("single",),
        client_factory=lambda _: SimpleNamespace(
            complete=lambda *a, **kw: ChatCompletion(
                content=json.dumps(
                    {
                        "status": "completed",
                        "rating": "hold",
                        "confidence": 0.7,
                        "reasoning": "000858 2025年上半年归母净利润1亿元",
                    }
                )
            )
        ),
    )
    decision = result["runs"][0]["result"]["decisions"][0]
    assert decision["status"] == "needs_review" and decision["rating"] is None
    # One research request plus the bounded two attempts to bind the report.
    # This double deliberately keeps returning a decision instead of a report
    # document, so the incomplete result must remain visible after exhaustion.
    assert result["runs"][0]["model_calls"] == 3
    assert (
        result["runs"][0]["result"]["research_evidence"]["receipts"][0]["origin"]
        == "caller_supplied_frozen"
    )


def test_announcement_search_returns_only_well_formed_document_links(monkeypatch):
    from types import SimpleNamespace
    from trade_compass_agent.runtime.tools.search import tool_search_announcements

    rows = [
        {"title": "季度报告", "art_code": value}
        for value in ("AN202610301831245502", "../../secret", "")
    ]
    monkeypatch.setattr(
        "requests.get",
        lambda *a, **kw: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {"data": {"list": rows}}
        ),
    )
    result = json.loads(tool_search_announcements(None, symbol="600519"))
    assert (
        result["announcements"][0]["url"]
        == "https://pdf.dfcfw.com/pdf/H2_AN202610301831245502_1.pdf"
    )
    assert all("url" not in row for row in result["announcements"][1:])


def test_pdf_numbers_reach_http_correction_and_saved_session(client, tmp_path, monkeypatch, structured_http_report):
    from types import SimpleNamespace
    from trade_compass_agent.config import AppConfig, AgentConfig, LLMConfig
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
    from trade_compass_agent.runtime import loop
    from trade_compass_agent.runtime.market_stack import MarketStack

    config = AppConfig(
        data_dir=tmp_path / "data",
        memory_dir=tmp_path / "memory",
        data_provider="sample",
        llm=LLMConfig(provider="disabled"),
        agent=AgentConfig(learning_enabled=False, llm_session_titles=False),
    )
    monkeypatch.setattr(
        "trade_compass_agent.web.agent_api._get_cached_stack",
        lambda: (config, MarketStack.from_config(config)),
    )
    reads = []

    def fetch(*args, **kwargs):
        reads.append(args[0])
        return fetch_url._HTTPResult(200, "OK", {"content-type": "application/pdf"}, small_pdf())

    monkeypatch.setattr(fetch_url, "_fetch_with_redirects", fetch)
    monkeypatch.setattr(pdf_evidence, "extract_pdf", lambda *a, **kw: packet())
    wrong = "000858 2025年上半年归母净利润1亿元。"
    correct = "1000000000元"
    calls = []

    def answer(messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return ChatCompletion(
                content=None,
                tool_calls=[
                    ToolCall("pdf", "fetch_url", '{"url":"https://example.org/report.pdf"}')
                ],
            )
        from report_contract_helpers import report_reply
        reply = report_reply(messages)
        if reply:
            assert kwargs.get("tools") is None
            return reply
        return ChatCompletion(content=wrong)

    monkeypatch.setattr(
        loop, "create_chat_client", lambda _: SimpleNamespace(stream_complete=answer)
    )
    result = client.post(
        "/api/agent/turn", json={"session_id": "pdf-reader", "message": "读取并核对财报"}
    )
    assert result.status_code == 200 and correct in result.json()["summary"]
    messages = client.get("/api/agent/sessions/pdf-reader/messages").json()
    assert correct in json.dumps(messages, ensure_ascii=False) and wrong not in json.dumps(
        messages, ensure_ascii=False
    )
    assert len(reads) == 1 and not (config.data_dir / "signals.jsonl").exists()
