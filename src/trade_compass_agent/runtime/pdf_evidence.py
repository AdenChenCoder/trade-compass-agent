"""Bounded PDF extraction: original page/table coordinates, not model summaries."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import selectors
import subprocess
import sys
import time
from bisect import bisect_right
from itertools import accumulate


MAX_PAGES = 20
MAX_TABLES = 60
MAX_CELLS = 4000
MAX_PDF_INPUT_BYTES = 2 * 1024 * 1024
PUBLIC_FILING_BYTES = 8 * 1024 * 1024
PARSER_SECONDS = 30


def extract_pdf(body: bytes, *, max_chars: int = 30000, public_filing: bool = False,
                page_number: int | None = None) -> dict:
    """Keep parser CPU and pipe I/O within the caller's cancellation/deadline."""
    from trade_compass_agent.llm.providers import check_execution_active

    check_execution_active()
    if page_number is not None and (public_filing is not True or type(page_number) is not int or page_number < 1):
        raise ValueError("Invalid public filing page")
    if len(body) > (PUBLIC_FILING_BYTES if public_filing is True else MAX_PDF_INPUT_BYTES):
        return unavailable("input_size_limit", body)
    args = [sys.executable, "-m", __name__, str(max_chars)]
    if public_filing is True:
        args.append("public-filing")
        if page_number is not None:
            args.append(str(page_number))
    process = subprocess.Popen(
        args, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    start = time.monotonic()
    try:
        # Python 3.12 communicate() retries do not resume a partially written
        # input pipe. The worker reads all input before emitting its JSON, so
        # feed the bounded input explicitly, then drain stdout/stderr normally.
        os.set_blocking(process.stdin.fileno(), False)
        offset = 0
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdin, selectors.EVENT_WRITE)
            while offset < len(body):
                check_execution_active()
                if time.monotonic() - start >= PARSER_SECONDS:
                    return unavailable("parser_timeout", body)
                if selector.select(.1):
                    try:
                        offset += os.write(process.stdin.fileno(), body[offset:offset+65536])
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        return unavailable("parser_failed", body)
        process.stdin.close()
        process.stdin = None
        while True:
            check_execution_active()
            if time.monotonic() - start >= PARSER_SECONDS:
                return unavailable("parser_timeout", body)
            try:
                stdout, _ = process.communicate(timeout=.1)
                check_execution_active()
                if process.returncode != 0:
                    return unavailable("parser_failed", body)
                result = json.loads(stdout)
                if not isinstance(result, dict) or result.get("sha256") != hashlib.sha256(body).hexdigest():
                    return unavailable("parser_input_mismatch", body)
                return result
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=2)


def unavailable(reason, body=b""):
    return {"schema_version": 1, "status": "unavailable", "sha256": hashlib.sha256(body).hexdigest(),
            "pages": [], "limitations": [reason]}


def _positioned_table_lines(page, text, boxes):
    if not boxes:
        return []
    original = [(i, line) for i, line in enumerate(text.splitlines(), 1) if line.strip()]
    positioned = page.extract_text_lines(strip=False, return_chars=False)
    if [line for _, line in original] != [line["text"] for line in positioned]:
        return None
    return [i for (i, _), line in zip(original, positioned, strict=True)
            if any(line["x1"] > x0 and line["x0"] < x1 and line["bottom"] > top and line["top"] < bottom
                   for x0, top, x1, bottom in boxes)]


def table_text_lines(page):
    """Locate table text without changing the extracted page or displayed line numbers."""
    if isinstance(page.get("table_lines"), list):
        return set(page["table_lines"])
    # Older PDF uploads have the original table cells but no line positions.
    # Match exact rows modulo whitespace, including rows wrapped over lines.
    lines = ["".join(line.split()) for line in page["text"].splitlines()]
    offsets = list(accumulate(map(len, lines), initial=0))
    text = "".join(lines)
    result = set()
    for table in page.get("tables", []):
        for row in table["rows"]:
            cells = ["".join(cell.split()) for cell in row if isinstance(cell, str) and cell.strip()]
            if len(cells) < 2:
                continue
            key = "".join(cells)
            index = text.find(key)
            while index != -1:
                first, last = bisect_right(offsets, index), bisect_right(offsets, index + len(key) - 1)
                result.update(range(first, last + 1))
                index = text.find(key, index + len(key))
    return result


def extract_in_process(body: bytes, max_chars=30000, *, page_number=None) -> dict:
    """Worker-only entry point; production callers use the bounded subprocess."""
    import pdfplumber

    result = {"schema_version": 1, "status": "extracted", "sha256": hashlib.sha256(body).hexdigest(),
              "extractor": "pdfplumber", "extractor_version": pdfplumber.__version__,
              "pages": [], "limitations": [], "max_pages": MAX_PAGES}
    remaining, cells_left, tables_left = max_chars, MAX_CELLS, MAX_TABLES
    try:
        with pdfplumber.open(io.BytesIO(body)) as document:
            result["page_count"] = len(document.pages)
            start, count = 0, MAX_PAGES
            if page_number is not None:
                if type(page_number) is not int or not 1 <= page_number <= result["page_count"]:
                    return unavailable("page_out_of_range", body)
                start, count = page_number - 1, 1
                result["max_pages"] = count
            for index, page in enumerate(document.pages[start:start+count], start):
                text = page.extract_text() or ""
                if len(text) > remaining:
                    result["limitations"].append("text_limit")
                    # Do not emit incomplete page/table contexts as normal evidence.
                    break
                remaining -= len(text)
                record = {"page": index + 1, "width": page.width, "height": page.height,
                          "text": text, "tables": []}
                previous_bottom = 0
                found_tables = page.find_tables()
                if (table_lines := _positioned_table_lines(page, text, [table.bbox for table in found_tables])) is not None:
                    record["table_lines"] = table_lines
                for table in found_tables:
                    rows = table.extract()
                    size = sum(len(row) for row in rows)
                    if not tables_left or size > cells_left:
                        result["limitations"].append("table_limit")
                        break
                    cells_left -= size
                    tables_left -= 1
                    top = max(previous_bottom, 0)
                    context = (page.crop((0, top, page.width, table.bbox[1])).extract_text() or ""
                               if table.bbox[1] > top else "")
                    record["tables"].append({"index": len(record["tables"]) + 1,
                        "bbox": list(table.bbox), "rows": rows,
                        "row_cells": [[list(cell) if cell else None for cell in row.cells] for row in table.rows],
                        "context_before": context})
                    previous_bottom = table.bbox[3]
                result["pages"].append(record)
            if len(document.pages) > count:
                result["limitations"].append("page_limit")
    except Exception as exc:
        return unavailable("encrypted_pdf" if "password" in type(exc).__name__.lower() else "invalid_pdf", body)
    result["limitations"] = list(dict.fromkeys(result["limitations"]))
    if not any(page["text"].strip() for page in result["pages"]):
        result["status"] = "unavailable"
        result["limitations"].append("no_extractable_text")
    elif result["limitations"]:
        result["status"] = "partial"
    return result


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    public_filing = sys.argv[2:3] == ["public-filing"]
    limit = PUBLIC_FILING_BYTES if public_filing else MAX_PDF_INPUT_BYTES
    document = sys.stdin.buffer.read(limit + 1)
    try:
        if len(document) > limit:
            output = unavailable("input_size_limit", document)
        else:
            requested = int(sys.argv[3]) if public_filing and len(sys.argv) > 3 else None
            output = extract_in_process(document, int(sys.argv[1]), page_number=requested)
    except Exception:
        output = unavailable("parser_failed", document)
    sys.stdout.write(json.dumps(output, ensure_ascii=False))
