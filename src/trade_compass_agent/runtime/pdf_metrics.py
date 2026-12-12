"""Conservative mappings for labelled A-share financial tables, with cell receipts."""
from __future__ import annotations

import re
from decimal import Decimal

from trade_compass_agent.data.metadata import EvidenceStatus, evidence_status
from trade_compass_agent.runtime.report_metrics import _METRICS, _SCALE, _number, _period


def _clean(value):
    return re.sub(r"\s+", "", str(value or ""))


def _label(value):
    return re.sub(r"^(?:[一二三四五六七八九十]+、|其中[:：])", "", _clean(value))


def _columns(table):
    for row in table.get("row_cells", []):
        if row and all(cell is not None for cell in row):
            return [coordinate for cell in row for coordinate in (cell[0], cell[2])]
    return []


def _continues(previous, page, table):
    if not previous or table["index"] != 1:
        return False
    prev_page, prev_table, _ = previous
    context = re.sub(r"[^\n]*20\d{2}[^\n]*季度报告[^\n]*|\d+\s*/\s*\d+|第\d+页", "", table["context_before"])
    left, right = _columns(prev_table), _columns(table)
    return (page["page"] == prev_page["page"] + 1 and not context.strip()
            and prev_table["bbox"][3] > prev_page["height"] - 110 and table["bbox"][1] < 110
            and bool(left) and len(left) == len(right)
            and all(abs(a-b) < 1 for a, b in zip(left, right)))


def financial_table_facts(evidence):
    """Return normalized facts and explicit gaps; never accept an LLM transcription."""
    if evidence_status(evidence) is not EvidenceStatus.AVAILABLE:
        return [], ["PDF来源为样例、合成或不可用资料"]
    if evidence.get("schema_version") != 1 or evidence.get("status") not in {"extracted", "partial"}:
        return [], ["PDF正文未取得"]
    pages = evidence.get("pages", [])
    identities = [(p["page"], m[0], m[1]) for p in pages
                  for m in re.finditer(r"证券代码\s*[:：]\s*(\d{6})", p["text"])]
    symbols = {i[2] for i in identities}
    titles = {m.groups() for p in pages for m in re.finditer(r"(20\d{2})\s*年\s*第([一二三四1234])季度报告", p["text"])}
    if len(symbols) != 1:
        return [], ["未取得唯一的发行人证券代码"]
    symbol = next(iter(symbols))
    quarter = cumulative = None
    if len(titles) == 1:
        year, q = next(iter(titles))
        number = "一二三四1234".index(q) % 4 + 1
        quarter, cumulative = f"{year}:{(number-1)*3+1:02d}-{number*3:02d}", f"{year}:01-{number*3:02d}"
    facts, gaps, previous = [], [], None
    for page in pages:
        for table in page.get("tables", []):
            rows = table["rows"]
            if not rows:
                continue
            context = _clean(table["context_before"])
            units = list(re.finditer(r"单位[:：](亿元|万元|元|个|家)(?:币种[:：](人民币|美元|港元))?", context))
            unit_match = units[-1] if units else None
            unit = unit_match[1] if unit_match and (unit_match[1] in {"个", "家"} or unit_match[2] == "人民币") else None
            own_unit = {"page": page["page"], "quote": unit_match[0]} if unit else None
            header = [_clean(cell) for cell in rows[0]]
            mapping = []
            provenance = None
            if unit in {"元", "万元", "亿元"} and re.search(r"主要会计数据|主要财务数据|合并利润表|合并现金流量表", context):
                if re.search(r"母公司(?:利润|现金流量|资产负债)表", context):
                    continue
                for col, label in enumerate(header[1:], 1):
                    period = _period(label)
                    if "年初至报告期末" in label:
                        period = cumulative
                    elif label.startswith("本报告期") and not label.startswith("本报告期末"):
                        period = quarter
                    if period:
                        kind = "yoy" if ("上年同期" in label or "同比" in label) and "%" in label else "amount"
                        mapping.append((col, period, kind))
                if mapping:
                    ambiguous = {(period, kind) for _, period, kind in mapping
                                 if sum((p, k) == (period, kind) for _, p, k in mapping) > 1}
                    if ambiguous:
                        gaps.append(f"第{page['page']}页表{table['index']}：重复的指标期间列，未选择其中一列")
                        mapping = [m for m in mapping if m[1:] not in ambiguous]
                    provenance = {"mapping": mapping, "unit": unit, "unit_ref": own_unit,
                                  "header_ref": {"page": page["page"], "table": table["index"], "row": 1, "cells": rows[0]}}
            elif _continues(previous, page, table):
                provenance = previous[2]
                mapping, unit = provenance["mapping"], provenance["unit"]
            table_facts = []

            def add(metric, period, kind, raw, row, col, metadata, source_unit=None):
                number = _number(_clean(raw))
                if number is None or (kind == "count" and (number < 0 or number != number.to_integral_value())):
                    gaps.append(f"第{page['page']}页表{table['index']}行{row+1}列{col+1}：空白或不适用，未当成零")
                    return
                amount_unit = source_unit or ("%" if kind == "yoy" else unit)
                if amount_unit not in _SCALE or not period:
                    return
                cell = table["row_cells"][row][col]
                if cell is None:
                    return
                value = number * _SCALE[amount_unit]
                table_facts.append({"symbol": symbol, "metric": metric, "period": period,
                    "kind": kind, "value": str(value), "raw_value": str(number), "unit": amount_unit,
                    "excerpt": " | ".join(str(c or "") for c in rows[row]),
                    "page": page["page"], "table": table["index"], "row": row+1, "column": col+1,
                    "bbox": cell, "header_ref": metadata["header_ref"], "unit_ref": metadata["unit_ref"],
                    "identity_ref": {"page": identities[0][0], "quote": identities[0][1]},
                    "source_sha256": evidence["sha256"], "source": evidence.get("source_url", ""),
                    "retrieved_at": evidence.get("retrieved_at"), "tool": "fetch_url"})

            if provenance:
                changed_header = False
                start = 1 if provenance["header_ref"]["page"] == page["page"] else 0
                for index, row in enumerate(rows[start:], start):
                    # A changed header inside a continued table terminates the mapping.
                    if any(_clean(cell) in {"本报告期末", "上年度末", "项目"} for cell in row):
                        changed_header = True
                        break
                    metric = _METRICS.get(_label(row[0]))
                    if not metric:
                        continue
                    for col, period, kind in mapping:
                        if col < len(row):
                            add(metric, period, kind, row[col], index, col, provenance)
                previous = None if changed_header else (page, table, provenance)
            else:
                previous = None
                # Sales breakdown: the row declares cumulative sales; the second
                # header names product/channel columns. Do not merge categories.
                if (unit in {"元", "万元", "亿元"} and len(rows) >= 3
                        and "销售情况" in context and "主营业务收入" in _clean(rows[2][0])
                        and "年初至报告期末" in _clean(rows[2][0]) and cumulative):
                    meta = {"unit_ref": own_unit, "header_ref": {"page": page["page"], "table": table["index"],
                            "row": 2, "cells": rows[:2]}}
                    for col, label in enumerate(rows[1][1:], 1):
                        metric = _METRICS.get(_clean(label) + "收入")
                        if metric:
                            add(metric, cumulative, "amount", rows[2][col], 2, col, meta)
                    # Derive share only when the table explicitly partitions
                    # all sales channels into direct and wholesale revenue.
                    groups = [_clean(cell) for cell in rows[0]]
                    if groups.count("按销售渠道") == 1:
                        start = groups.index("按销售渠道")
                        end = next((i for i in range(start + 1, len(groups)) if groups[i]), len(groups))
                        labels = [_clean(cell) for cell in rows[1][start:end]]
                        pair = [r for r in table_facts if r["metric"] in {"直销收入", "批发代理收入"}]
                        if len(labels) == 2 and set(labels) == {"直销", "批发代理"} and len(pair) == 2:
                            total = sum(Decimal(r["value"]) for r in pair)
                            if total > 0 and all(Decimal(r["value"]) >= 0 for r in pair):
                                direct = next(r for r in pair if r["metric"] == "直销收入")
                                value = str(Decimal(direct["value"]) / total * 100)
                                table_facts.append({**direct, "metric": "直销收入占比", "kind": "share",
                                    "value": value, "raw_value": value, "unit": "%", "share_basis": "主营业务收入",
                                    "calculation": "直销收入/(直销收入+批发代理收入)*100",
                                    "operands": pair})
                # Dealer changes require explicit cumulative increase/decrease
                # columns in the same table; period-end total is not a change.
                elif unit in {"个", "家"} and cumulative and "经销商数量" in "".join(header):
                    meta = {"unit_ref": own_unit, "header_ref": {"page": page["page"], "table": table["index"],
                            "row": 1, "cells": rows[0]}}
                    for index, row in enumerate(rows[1:], 1):
                        scope = _clean(row[0])
                        if scope not in {"国内", "国外", "海外"}:
                            continue
                        changes = []
                        for action in ("增加", "减少"):
                            columns = [i for i, h in enumerate(header) if h == f"年初至报告期末{action}数量"]
                            if len(columns) == 1:
                                col = columns[0]
                                before = len(table_facts)
                                add(scope + "经销商" + action, cumulative, "count", row[col], index, col, meta, "家")
                                if len(table_facts) > before:
                                    changes.append(table_facts[-1])
                        if len(changes) == 2:
                            net = str(Decimal(changes[0]["value"]) - Decimal(changes[1]["value"]))
                            table_facts.append({**changes[0], "metric": scope + "经销商净变动", "value": net,
                                "raw_value": net, "calculation": "增加-减少",
                                "operand_refs": [{k: c[k] for k in ("page", "table", "row", "column", "raw_value")} for c in changes]})
            # Only two explicit year columns in the same row can supply a growth
            # calculation. Never combine periods or independent documents.
            for metric in {f["metric"] for f in table_facts}:
                amounts = [f for f in table_facts if f["metric"] == metric and f["kind"] == "amount"]
                if len(amounts) != 2:
                    continue
                old, new = sorted(amounts, key=lambda f: f["period"])
                if (new["period"][5:] != old["period"][5:] or int(new["period"][:4]) != int(old["period"][:4]) + 1
                        or Decimal(old["value"]) <= 0 or old["row"] != new["row"]):
                    continue
                value = str((Decimal(new["value"]) / Decimal(old["value"]) - 1) * 100)
                table_facts.append({**new, "kind": "yoy", "value": value, "raw_value": value, "unit": "%",
                    "calculation": "(本期/上年同期-1)*100",
                    "operand_refs": [{k: c[k] for k in ("page", "table", "row", "column", "raw_value")} for c in (new, old)]})
            if not table_facts:
                gaps.append(f"第{page['page']}页表{table['index']}：未识别为受支持且单位、期间明确的财务表")
            facts.extend(table_facts)
    return facts, list(dict.fromkeys(gaps))
