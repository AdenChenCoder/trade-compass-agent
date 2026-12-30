import hashlib
import json
import subprocess
import sys
import time

import pytest

from trade_compass_agent.llm.providers import llm_request_deadline
from trade_compass_agent.runtime import pdf_evidence
from trade_compass_agent.runtime.report_quality import report_facts
from trade_compass_agent.runtime.tools import fetch_url


def small_pdf(padding_bytes=0, *, page_count=1):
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
    if page_count > 1:
        kids = " ".join(f"{n} 0 R" for n in [3, *range(6, 5 + page_count)])
        objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode()
        objects.extend([objects[2]] * (page_count - 1))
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


def test_larger_public_disclosure_is_separate_from_ordinary_and_user_documents():
    body = small_pdf(pdf_evidence.MAX_PDF_INPUT_BYTES + 1)
    assert pdf_evidence.extract_pdf(body)["limitations"] == ["input_size_limit"]
    parsed = pdf_evidence.extract_pdf(body, public_filing=True)
    assert parsed["status"] == "extracted" and parsed["sha256"] == hashlib.sha256(body).hexdigest()
    assert parsed["pages"][0]["tables"][0]["rows"][1] == ["Revenue", "100"]
    assert pdf_evidence.extract_pdf(b" " * (pdf_evidence.PUBLIC_FILING_BYTES+1),
                                    public_filing=True)["limitations"] == ["input_size_limit"]
    for wrong in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            pdf_evidence.extract_pdf(body, public_filing=True, page_number=wrong)
    with pytest.raises(ValueError):
        pdf_evidence.extract_pdf(body, page_number=1)
    assert pdf_evidence.extract_pdf(body, public_filing=True, page_number=1)["pages"] == parsed["pages"]
    assert pdf_evidence.extract_pdf(body, public_filing=True, page_number=2)["status"] == "unavailable"


def test_public_filing_worker_keeps_absolute_page_after_first_batch():
    body = small_pdf(page_count=23)
    initial = pdf_evidence.extract_pdf(body, public_filing=True)
    assert initial["status"] == "partial" and initial["page_count"] == 23
    assert initial["pages"][-1]["page"] == pdf_evidence.MAX_PAGES
    later = pdf_evidence.extract_pdf(body, public_filing=True, page_number=22)
    assert later["sha256"] == initial["sha256"] and later["page_count"] == 23
    assert later["limitations"] == ["page_limit"]
    assert later["pages"] == [dict(initial["pages"][0], page=22)]
