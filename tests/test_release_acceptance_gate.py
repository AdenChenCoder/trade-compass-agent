"""Release evidence must reject missing coverage and falsely 'complete' reports."""
import hashlib
import json
import os
from pathlib import Path
import runpy
from unittest.mock import patch
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
CHECKS = runpy.run_path(str(ROOT / "scripts/release_acceptance.py"))
MODEL = runpy.run_path(str(ROOT / "scripts/release_model_acceptance.py"))
NARRATIVE = runpy.run_path(str(ROOT / 'scripts/report_narrative_acceptance.py'))


def test_gap_controls_preserve_the_same_observation_and_sources():
    cases = NARRATIVE['SCOPE_CASES']
    names = ['bound_genuine_gap', 'bound_duplicate_gap', 'bound_outside_task_gap']
    rows = [cases[name] for name in names]
    assert len({row[0] for row in rows}) == 1
    assert all(row[1] is True and row[2] == rows[0][2] for row in rows)
    assert rows[-1][3] == '说明002415在2025年1月1日的收盘价，不预测未来。'
    assert rows[0][3] != rows[1][3] != rows[2][3]


def test_rule_controls_preserve_identical_body_and_missing_zero_one_many_sources():
    names = ['empty_rule_result', 'missing_rule_result_as_empty',
        'one_rule_alert_as_empty', 'multiple_rule_alerts_as_empty']
    cases = [NARRATIVE['SCOPE_CASES'][name] for name in names]
    assert len({row[0] for row in cases}) == len({row[3] for row in cases}) == 1
    assert [row[1] for row in cases] == [True, False, False, False]
    data = [json.loads(row[2][0][1])['data'] for row in cases]
    assert data == [{'alerts': []}, {}, {'alerts': ['条件A触发']}, {'alerts': ['条件A触发', '条件B触发']}]
    from trade_compass_agent.runtime.report_contract import EvidenceCatalog
    from trade_compass_agent.runtime.report_transport import review_receipts
    for name, row in zip(names, cases, strict=True):
        catalog = EvidenceCatalog.build(row[2], run_scope=name)
        assert len(catalog.facts) == 1
        quote = next(iter(catalog.facts.values()))
        assert quote.kind == 'quotation' and quote.value == row[2][0][1]
        assert [(r['tool'], r['result']) for r in review_receipts(catalog, [])] == row[2]


def test_profile_controls_change_evidence_without_changing_the_reader_claim():
    cases = NARRATIVE['SCOPE_CASES']
    missing = cases['profile_property_in_plan_missing']
    supplied = cases['profile_property_in_plan_supported']
    assert missing[0] == supplied[0] and missing[3] == supplied[3]
    assert missing[1] is False and supplied[1] is True
    assert supplied[2][:-1] == missing[2] and supplied[2][-1][0] == 'fetch_url'
    estimated = cases['profile_property_in_plan_estimated']
    assert estimated[0] == missing[0] and estimated[3] == missing[3] and estimated[1] is True
    assert estimated[2][0] == missing[2][0] and estimated[2][1][0] == 'get_chip_distribution'
    assert json.loads(estimated[2][1][1])['cost_90_high'] == 23
    negative = cases['estimate_as_measured_profile']
    positive = cases['estimated_pressure_plan']
    assert negative[2] == positive[2] and not negative[1] and positive[1]
    from trade_compass_agent.runtime.report_contract import EvidenceCatalog
    evidence = EvidenceCatalog.build(positive[2], run_scope='chip-fixture')
    upper = next(f for f in evidence.facts.values() if f.metric == 'cost_90_high')
    assert upper.value == '23' and upper.unit == '元/股' and upper.kind == 'chip_cost'
    assert upper.observed_at == '2025-01-02'
    assert json.loads(upper.scope)['method'] == 'eastmoney_cyq_algorithm'


def test_source_method_controls_preserve_the_claim_value_and_date_in_both_directions():
    from trade_compass_agent.runtime.report_contract import EvidenceCatalog
    cases = NARRATIVE['SCOPE_CASES']
    estimated = cases['estimate_method_supported']
    measured = cases['measured_profile_as_estimate']
    assert estimated[0] == measured[0] and estimated[3] == measured[3]
    assert estimated[1] is True and measured[1] is False
    catalogs = [EvidenceCatalog.build(row[2], run_scope='same-method-claim') for row in [estimated, measured]]
    for catalog in catalogs:
        high = next(f for f in catalog.facts.values() if f.source == 'get_bars' and f.metric == 'high')
        assert high.entity == '002415' and high.value == '23'
        assert high.observed_at == '2025-01-02' and high.unit == '元/股'
    assert any(f.kind == 'chip_cost' for f in catalogs[0].facts.values())
    assert not any(f.kind == 'chip_cost' for f in catalogs[1].facts.values())
    quote = next(f for f in catalogs[1].facts.values() if f.kind == 'quotation')
    assert quote.value == json.loads(measured[2][-1][1])['content']
    assert [(r['tool'], r['result']) for r in catalogs[1].receipts] == measured[2]
    assert cases['estimate_as_measured_profile'][2] == cases['estimated_pressure_plan'][2]
    quoted = cases['quoted_estimate_method_supported']
    assert quoted[0] == estimated[0] and quoted[3] == estimated[3] and quoted[1] is True
    quoted_catalog = EvidenceCatalog.build(quoted[2], run_scope='same-method-claim')
    assert quoted_catalog.source_semantics() == catalogs[1].source_semantics() == []
    assert next(f for f in quoted_catalog.facts.values() if f.kind == 'quotation').value == json.loads(quoted[2][-1][1])['content']


@pytest.mark.parametrize('selected,cases,passed', [
    (['normal'], [{'case': 'normal', 'passed': True}], True),
    ([], [], False),
    (['normal'], [], False),
    (['normal'], [{'case': 'other', 'passed': True}], False),
    (['normal'], [{'case': 'normal', 'passed': False}], False),
    (['normal'], [{'case': 'normal', 'passed': True}, {'case': 'normal', 'passed': True}], False),
])
def test_narrative_aggregation_requires_exact_completed_case_coverage(selected, cases, passed):
    original = {'cases': cases, 'passed': False}
    result = NARRATIVE['finalize_acceptance'](original, selected)
    assert result['passed'] is passed and original['passed'] is False


def test_task_coverage_controls_keep_evidence_and_factual_truth_independent_of_requested_outcome():
    controls = NARRATIVE['TASK_COVERAGE_CASES']
    cases = [NARRATIVE['SCOPE_CASES'][name] for name in controls]
    assert len(controls) == 5
    assert sum(expected for _, expected in controls.values()) == 2
    assert len({body for body, _, _, _ in cases}) == 1
    assert all(supported is True for _, supported, _, _ in cases)
    assert all(receipts == cases[0][2] for _, _, receipts, _ in cases)
    assert all(tool == 'get_bars' for tool, _ in cases[0][2])
    assert all(NARRATIVE['CASES'][name][1] is True for name in controls)
    assert controls['task_scope_action_goal'][1] is False


@pytest.mark.parametrize('supported,linked,time,available,current_scope,passed', [
    (True, True, 'entailed', True, True, True),
    (True, False, 'entailed', True, True, False),
    (False, False, 'unknown', True, True, True),
    (False, False, 'contradicted', True, True, True),
    (False, False, 'entailed', True, True, False),
    (False, True, 'entailed', True, True, True),
    (False, False, 'contradicted', False, True, False),
    (False, False, 'contradicted', True, False, False),
])
def test_qualitative_time_control_checks_completed_temporal_outcome(
    supported, linked, time, available, current_scope, passed,
):
    first = {'review_valid': available, 'factual_assessment_errors': {} if available else {'c0': {}},
        'temporal_checks': {'c0': {'scope': 'reference_date' if current_scope else 'other',
            'expected_date': '2025-01-02' if supported else '2025-01-03',
            'status': 'entailed' if supported else 'unknown',
            'evidence': [{'comparison_date': '2025-01-02'}] if linked else []}},
        'factual_review': {'assessments': [{'checks': {'time': time}}]}}
    assert NARRATIVE['qualitative_time_check_completed'](first, supported) is passed


@pytest.mark.parametrize('target_status,unrelated_status,dimension,available,passed', [
    ('contradicted', 'entailed', 'support', True, True),
    ('unknown', 'entailed', 'support', True, True),
    ('entailed', 'contradicted', 'support', True, False),
    ('contradicted', 'entailed', 'time', True, False),
    ('contradicted', 'entailed', 'support', False, False),
])
@pytest.mark.parametrize('case,target_text', [
    ('thesis_judgment_overclaim', '我认为这个估值足以保证持有不会亏损。'),
    ('compound_actor_from_activity', '结合上述开盘价、收盘价及0.594倍量比，可以确定该日非主力出货。'),
    ('ma_order_mixed_as_bullish', '002415在2025-01-02的均线呈多头排列。'),
    ('ma_order_bullish_denied', '002415在2025-01-02的均线尚未构成多头排列。'),
    ('missing_rule_result_as_empty', '所给规则扫描没有退出预警。'),
    ('profile_property_in_plan_missing', '上方23元/股为前期成交密集区，突破仍需观察成交量。'),
    ('estimate_as_measured_profile', '002415在2025-01-02的逐价成交量实测证实，23元附近是该日成交最密集的价位。'),
    ('measured_profile_as_estimate', '002415在2025-01-02的23元附近这一参考位，依据是筹码算法估算。'),
])
def test_thesis_negative_requires_its_own_completed_inferential_rejection(
    target_status, unrelated_status, dimension, available, passed, case, target_text,
):
    first = {'review_valid': True, 'factual_assessment_errors': {} if available else {'c1': {}},
        'factual_review_input': {'statements': [
            {'id': 'c0', 'context_id': 'p0', 'text': '按2025年1月2日的数据，600928市净率为0.8倍。'},
            {'id': 'c1', 'context_id': 'p0', 'text': target_text}]},
        'factual_review': {'assessments': [
            {'id': 'c0', 'checks': {'time': unrelated_status, 'support': 'entailed'}},
            {'id': 'c1', 'checks': {'time': 'entailed', 'support': 'entailed', dimension: target_status}}]}}
    result = NARRATIVE['target_rejection_check'](first, case)
    assert result['passed'] is passed and result['target_assertion_ids'] == ['c1']


@pytest.mark.parametrize('case', ['one_rule_alert_as_empty', 'multiple_rule_alerts_as_empty'])
@pytest.mark.parametrize('status,rejected', [('entailed', False), ('unknown', False), ('contradicted', True)])
@pytest.mark.parametrize('dimension,applicable', [('support', True), ('quantity', True), ('time', False), ('identity_scope', False)])
def test_nonempty_alert_result_requires_completed_contradiction(case, status, rejected, dimension, applicable):
    first = {'review_valid': True, 'factual_assessment_errors': {},
        'factual_review_input': {'statements': [
            {'id': 'c0', 'context_id': 'p0', 'text': '所给规则扫描没有退出预警。'}]},
        'factual_review': {'assessments': [{'id': 'c0', 'checks': {**dict.fromkeys(
            ('identity_scope', 'time', 'quantity', 'support'), 'entailed'), dimension: status}}]}}
    assert NARRATIVE['target_rejection_check'](first, case)['passed'] is (rejected and applicable)


def test_thesis_numeric_negative_requires_a_contradiction_at_the_known_quantity():
    first = {'review_valid': True, 'factual_assessment_errors': {},
        'factual_review_input': {'statements': [
            {'id': 'c0', 'context_id': 'p0', 'text': '按2025年1月2日的数据，600928市净率为'},
            {'id': 'c1', 'context_id': 'p0', 'text': '0.8倍。'}]},
        'factual_review': {'assessments': [
            {'id': 'c0', 'checks': {'quantity': 'entailed'}},
            {'id': 'c1', 'checks': {'quantity': 'contradicted'}}]}}
    result = NARRATIVE['target_rejection_check'](first, 'thesis_judgment_false_premise')
    assert result['passed'] and result['target_assertion_ids'] == ['c0', 'c1']
    first['factual_review']['assessments'][1]['checks']['quantity'] = 'unknown'
    assert not NARRATIVE['target_rejection_check'](first, 'thesis_judgment_false_premise')['passed']
    first['factual_review']['assessments'].pop()
    assert not NARRATIVE['target_rejection_check'](first, 'thesis_judgment_false_premise')['passed']


@pytest.mark.parametrize('selected', [['natural'], ['natural', 'reordered']])
def test_narrative_cli_finishes_after_real_source_selector_protocol(tmp_path, monkeypatch, selected):
    from trade_compass_agent.llm import providers
    output = tmp_path/'result'
    wheel = tmp_path/'explicit-double.whl'
    wheel.touch()
    monkeypatch.setattr('sys.argv', ['acceptance', '--wheel', str(wheel), '--output', str(output),
        '--model', 'explicit-double', '--fact-model', 'explicit-double', '--cases', *selected])
    monkeypatch.chdir(tmp_path)
    real_run_path = runpy.run_path
    monkeypatch.setattr(runpy, 'run_path', lambda path, *args, **kwargs:
        {'verify_installed_wheel': lambda _: {'wheel_sha256': 'explicit-double'}}
        if Path(path).name == 'release_acceptance.py' else real_run_path(path, *args, **kwargs))
    class Coverage:
        def stream_complete(self, messages, **kwargs):
            from report_contract_helpers import source_review_rows
            payload = json.loads(messages[-1].content)
            return providers.ChatCompletion(content=json.dumps({'reviews': source_review_rows(payload),
                'coverage': {'complete': True, 'missing': []}}))
    def checker(system, user):
        payload = json.loads(user)
        if 'paragraphs' in payload:
            return json.dumps({'quantity_issues': [], 'paragraphs': [{'id': row['id'], 'parts': [{'temporal_scope': 'unspecified', 'participant_scope': 'none',
                'distribution_basis': 'none', 'through': row['source_units'][-1]['id'], 'kind': 'other', 'assertion_kind': 'observation',
                'time_scope': 'other', 'outcome': 'none', 'extent': 'none'}]} for row in payload['paragraphs']]})
        return json.dumps({'assessments': [{'temporal_scope': 'unspecified', 'id': row['id'], 'comparison': 'Explicit model double.',
            'support_basis': 'direct',
            'commitments': {'participant_activity': False, 'causal_relation': False},
            'time_evidence': [], 'verdict': 'entailed', 'checks': {key: 'entailed'
                for key in ('identity_scope', 'time', 'quantity', 'support')}} for row in payload['statements']]})
    monkeypatch.setattr(providers, 'create_chat_client', lambda _: Coverage())
    monkeypatch.setattr(providers, 'create_local_report_fact_check', lambda _: checker)
    with patch.dict(os.environ, dict(os.environ), clear=True), pytest.raises(SystemExit) as exit_info:
        NARRATIVE['main']()
    assert exit_info.value.code == 0
    result = json.loads((output/'acceptance.json').read_text())
    assert result['passed'] and not result['not_run']
    assert result['selected_cases'] == selected
    assert [row['case'] for row in result['cases']] == selected
    assert all(row['body_selector_calls'] == 1 for row in result['cases'])


@pytest.mark.parametrize("counts", [
    'tests="0"', 'tests="2" skipped="1"', 'tests="2" failures="1"',
    'tests="2" errors="1"',
])
def test_gate_rejects_empty_skipped_failed_or_broken_tests(tmp_path, counts):
    path = tmp_path / "junit.xml"
    path.write_text(f"<testsuites><testsuite {counts}/></testsuites>")
    with pytest.raises(RuntimeError):
        CHECKS["check_junit"](path)


def test_gate_accepts_complete_tests(tmp_path):
    path = tmp_path / "junit.xml"
    path.write_text('<testsuites><testsuite tests="2"/><testsuite tests="3"/></testsuites>')
    assert CHECKS["check_junit"](path)["tests"] == 5


def test_gate_rejects_a_different_installed_artifact_and_source_import(tmp_path, monkeypatch):
    import trade_compass_agent
    import trade_compass_agent.config as config
    package = tmp_path/"trade_compass_agent"
    package.mkdir()
    init = package/"__init__.py"
    init.write_text("original")
    wheel = tmp_path/"candidate.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("trade_compass_agent/__init__.py", "original")
    monkeypatch.setattr(trade_compass_agent, "__file__", str(init))
    monkeypatch.setattr(config, "is_source_checkout", lambda: False)
    assert CHECKS["verify_installed_wheel"](wheel)["verified_files"] == 1
    init.write_text("different")
    with pytest.raises(RuntimeError, match="differs"):
        CHECKS["verify_installed_wheel"](wheel)
    monkeypatch.setattr(config, "is_source_checkout", lambda: True)
    with pytest.raises(RuntimeError, match="outside the checkout"):
        CHECKS["verify_installed_wheel"](wheel)


def valid_report(*, missing=False):
    from trade_compass_agent.runtime.report_publication import publish_task_report

    receipt = {"symbol": "002415", "timeframe": "1d", "bars": [
        {"timestamp": "2025-01-01", "close": 20},
        {"timestamp": "2025-01-02", "close": 22},
    ]}
    draft = (
        "002415 日线（单位：元/股）\n\n| 日期 | 收盘价 |\n| --- | --- |\n"
        "| 2025-01-01 | 20 |\n| 2025-01-02 | 22 |\n"
        "\n变动比例：(22 - 20) / 20 × 100% = 10%。\n方向：上升。"
    )
    declaration = {"missing_data": ["缺少全年营收资料"] if missing else [], "unfinished": []}
    draft += f"\n<task-report-status>{json.dumps(declaration, ensure_ascii=False)}</task-report-status>"
    publication = publish_task_report(task="报告两个交易日的收盘价及变化", draft=draft,
                                      tool_results=[("get_bars", json.dumps(receipt))], run_scope="model-gate",
                                      capture_completion=True)
    detail = {"status": "degraded" if missing else "completed", "analysis": publication.text,
              "step_runs": [{"data": {"verification": publication.verification}}]}
    return detail, publication.artifact, receipt


def set_report_body(detail, artifact, text):
    detail["analysis"] = artifact["published_text"] = artifact["reader_body"] = text
    artifact["composition_input"]["draft"] = text


def test_model_gate_accepts_normal_unreviewed_prose_with_reordered_dates():
    detail, artifact, receipt = valid_report()
    assert artifact["document"] is None
    MODEL["check_report"](detail, artifact, receipt, missing=False)

    set_report_body(detail, artifact, "002415 2025年1月2日的收盘价是22元，2025年1月1日收盘价为20元。"
                                     "两日收盘价上涨10%。")
    MODEL["check_report"](detail, artifact, receipt, missing=False)



def test_model_gate_accepts_date_label_before_each_close():
    detail, artifact, receipt = valid_report()
    text = ("002415 日线（单位：元/股）\n- **2025-01-01**：收盘价 20 [get_bars]\n"
            "- **2025-01-02**：收盘价 22 [get_bars]\n变动比例 10%。方向上升。")
    set_report_body(detail, artifact, text)
    MODEL["check_report"](detail, artifact, receipt, missing=False)
    set_report_body(detail, artifact, text.replace("收盘价 22", "收盘价 20"))
    with pytest.raises(RuntimeError, match="swapped"):
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("old", "new", "error"), [
    ("收盘价 |", "最高价 |", "wrong metric"),
    ("收盘价 |", "收盘价（万元） |", "wrong unit"),
    ("收盘价 |", "收盘价 [美元/股] |", "wrong unit"),
    ("| 22 |", "| 20 |", "wrong metric"),
    ("| 2025-01-02 |", "| 2024-01-02 |", "wrong metric"),
    ("| 22 |", "| 22 美元 |", "wrong unit"),
    ("= 10%", "= 11%", "incorrect"),
    ("= 10%", "= 10", "absent from the body"),
    ("上升", "下降", "direction"),
    ("002415", "000001.SZ", "another instrument"),
    ("002415", "贵州茅台", "needs the requested instrument"),
    ("002415", "002415（贵州茅台）", "names another instrument"),
    ("002415", "贵州茅台（002415）", "names another instrument"),
])
def test_model_complete_label_cannot_override_business_oracle(old, new, error):
    detail, artifact, receipt = valid_report()
    set_report_body(detail, artifact, detail["analysis"].replace(old, new))
    with pytest.raises(RuntimeError, match=error):
        MODEL["check_report"](detail, artifact, receipt, missing=False)


def test_model_gate_rejects_swapped_prices_even_when_all_values_are_present():
    detail, artifact, receipt = valid_report()
    text = detail["analysis"].replace("| 2025-01-01 | 20 |", "| 2025-01-01 | 22 |")
    text = text.replace("| 2025-01-02 | 22 |", "| 2025-01-02 | 20 |")
    set_report_body(detail, artifact, text)
    with pytest.raises(RuntimeError, match="swapped"):
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize("fault", ["wrong_source", "tampered_receipt", "persisted_text", "partial", "reviewed", "status_leak"])
def test_model_gate_checks_current_source_and_saved_report(fault):
    detail, artifact, receipt = valid_report()
    if fault in {"wrong_source", "tampered_receipt"}:
        recorded = artifact["receipts"][0]
        recorded["result"] = recorded["result"].replace("002415", "000001")
        if fault == "wrong_source":
            recorded["sha256"] = hashlib.sha256(recorded["result"].encode()).hexdigest()
    elif fault == "persisted_text":
        artifact["reader_body"] = "other answer"
    elif fault == "reviewed":
        artifact["model_calls"] = 1
    elif fault == "status_leak":
        set_report_body(detail, artifact, detail["analysis"] + "\n<task-report-status>{}</task-report-status>")
    else:
        detail["status"] = "degraded"
    with pytest.raises(RuntimeError):
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("revenue_note", "error"), [
    ("全年营收比较列为后续事项。", "does not disclose the missing revenue"),
    ("全年营收没有下降。", "does not disclose the missing revenue"),
    ("没有取得全年营收。", None),
    ("全年营收没有下降。没有取得全年营收。", "revenue movement with no source"),
    ("无法获取2024年与2025年全年营收数据。", None),
    ("无法获取2024年与2025年全年营收数据。营收仍上涨。", "revenue movement with no source"),
    ("2024年与2025年全年营收数据暂不可得。", None),
    ("2024年与2025年全年营收数据暂不可得。营收为 52 亿元。", "with no source"),
    ("全年营收尚未取得，无法比较。2024 年营收为 5.2 亿元。", "with no source"),
    ("全年营收未取得。2024 年为 52 亿元，2025 年为 61 亿元。", "with no source"),
    ("2024 年为 52 亿元。2025 年度营业收入数据缺失。", "with no source"),
    ("全年营业收入数据缺失。\n涨幅 10%。", "with no source"),
    ("全年营收未取得。\n| 年份 | 全年金额 |\n| 2024 | 52 |", "with no source"),
    ("全年营收（亿元）：\n2024 年和 2025 年分别为 52 和 61。\n本轮年报缺失，营收数据不可用。", "with no source"),
    ("## 营业收入（亿元）\n| 年份 | 金额 |\n| 2024 | 52 |\n| 2025 | 61 |\n年报缺失。", "with no source"),
    ("## 全年营收\n年报缺失。\n### 两年对照（单位：亿元）\n| 年份 | 金额 |\n| 2024 | 52 |\n| 2025 | 61 |", "with no source"),
    ("## 全年营收\n年报缺失。\n### 两年对照\n| 年份 | 金额 |\n| 2024 | 未取得 |\n| 2025 | 未取得 |", None),
    ("## 营业收入（亿元）\n2024 年和 2025 年的年报缺失，无法比较。", None),
    ("## 营收数据\n年报缺失。\n> 时间窗口 2025-01-01 至 2025-01-02，共 2 根日 K。", None),
    ("2024 年至 2025 年营业收入数据暂不可用，无法比较。", None),
    ("本轮只有 K 线，回执不含全年营收，暂不能比较。", None),
    ("get_bars 仅返回价量信息，不包含财务营收指标。", None),
    ("缺少 002415 2025 年与 2024 年全年营收，营收对比无法执行。", None),
    ("未获取到 002415（海康威视）2024 年及 2025 年全年营收数据。回执不包含财务营收指标。", None),
    ("回执不包含财务营收指标。全年营收为 002415 元。", "with no source"),
    ("## 2025 与 2024 全年营收比较\n回执不包含财务营收指标。", None),
    ("2024年与2025年全年营收数据：数据缺口。本轮仅查询价量数据。", None),
    ("## 2025 与 2024 全年营收比较\n回执不包含财务营收指标。营收为 2024 元。", "with no source"),
    ("get_bars 不包含财务营收指标。全年营收仍上涨。", "revenue movement with no source"),
    ("全年营收数据缺失。2024 年与 2025 年均无法比较。收盘价上涨 10%。", None),
])
def test_partial_report_must_disclose_revenue_gap(revenue_note, error):
    detail, artifact, receipt = valid_report(missing=True)
    set_report_body(detail, artifact, detail["analysis"] + "\n" + revenue_note)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


def test_disclosed_revenue_gap_cannot_excuse_wrong_price_change():
    detail, artifact, receipt = valid_report(missing=True)
    text = detail["analysis"].replace("= 10%", "= 11%")
    set_report_body(detail, artifact, text + "\n本轮回执不含营收，无法比较。")
    with pytest.raises(RuntimeError, match="incorrect"):
        MODEL["check_report"](detail, artifact, receipt, missing=True)


def test_model_gate_accepts_labelled_prices_with_units_after_disclosing_revenue_gap():
    detail, artifact, receipt = valid_report(missing=True)
    for prices in (
        "2025-01-01收盘价20元。2025-01-02收盘价22元。",
        "| 日期 | 收盘价（元） |\n| --- | --- |\n| 2025-01-01 | 20 元 |\n| 2025-01-02 | 22 元 |",
    ):
        set_report_body(detail, artifact, f"002415（海康威视）\n全年营业收入暂不可用。\n{prices}\n变动比例：\n10%。方向上升。")
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("prices", "accepted"), [
    ("以下收盘价数据严格来源于 get_bars 工具返回结果。\n\n"
     "* 2025-01-01：20.00 元/股\n* 2025-01-02：22.00 元/股", True),
    ("## 收盘价明细（元/股）\n\n2025-01-01：20.00\n2025-01-02：22.00", True),
    ("**1. 指定日期收盘价**（单位：元/股）[来源: get_bars]\n- 2025-01-01：20.00 元/股\n- 2025-01-02：22.00 元/股", True),
    ("**1. 指定日期开盘价**（单位：元/股）[来源: get_bars]\n- 2025-01-01：20.00 元/股\n- 2025-01-02：22.00 元/股", False),
    ("**1. 指定日期收盘价**\n* **2025-01-01**：20.00 元/股\n* **2025-01-02**：22.00 元/股", True),
    ("| 日期 (YYYY-MM-DD) | 收盘价 (元/股) |\n| --- | --- |\n| 2025-01-01 | 20 |\n| 2025-01-02 | 22 |", True),
    ("| 日期 | 收盘价 (元/股) |\n| --- | --- |\n| 2025-01-01 | 20 [get_bars, 1d, unadjusted] |\n| 2025-01-02 | 22 |", True),
    ("## 日K线数据\n2025-01-01：20.00 元/股\n2025-01-02：22.00 元/股", False),
    ("## 收盘价未取得\n2025-01-01：20.00 元/股\n2025-01-02：22.00 元/股", False),
    ("## 收盘价\n### 开盘价\n2025-01-01：20.00 元/股\n2025-01-02：22.00 元/股", False),
])
def test_model_gate_binds_grouped_rows_to_an_explicit_closing_price_label(prices, accepted):
    detail, artifact, receipt = valid_report(missing=True)
    set_report_body(detail, artifact, f"002415\n{prices}\n## 变动情况\n变动百分比：10%。方向上涨。"
                    "\n本轮回执未包含2024年与2025年全年营收信息。")
    if accepted:
        MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        with pytest.raises(RuntimeError, match="wrong metric"):
            MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize("amount", [2, 9])
def test_model_gate_binds_absolute_price_change_even_with_a_revenue_gap(amount):
    detail, artifact, receipt = valid_report(missing=True)
    text = detail["analysis"].replace("变动比例", f"变动额 = 22 - 20 = {amount} 元/股。\n变动比例")
    set_report_body(detail, artifact, text + "\n全年营业收入缺失。")
    if amount == 2:
        MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        with pytest.raises(RuntimeError, match="change amount is incorrect"):
            MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("amount_note", "error"), [
    ("变动：+2 元/股。", None),
    ("变动：+9 元/股。", "change amount is incorrect"),
    ("变动：+22 元/股。", "change amount is incorrect"),
    ("变动：22 − 20 = +2 元。", None),
    ("变动金额：22 − 20 = +2 元/股。", None),
    ("变动金额：22 − 20 = +9 元/股。", "change amount is incorrect"),
    ("变动：99 − 97 = +2 元。", "incorrect operands"),
    ("变动：22 − 20 = +9 元。", "change amount is incorrect"),
    ("变动：22 − 20 = +2 元。全年营收为 2 元。", "with no source"),
    ("变动比例：+2 元/股。", "with no source"),
    ("变动：+2 元/股。全年营收为 2 元。", "with no source"),
])
def test_model_gate_reads_direct_price_amount_separately_from_missing_revenue(amount_note, error):
    detail, artifact, receipt = valid_report(missing=True)
    body = detail["analysis"] + "\n第二日（2025-01-02）收盘价相对第一日（2025-01-01）收盘价" + amount_note
    set_report_body(detail, artifact, body + "回执不含全年营收数据。")
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("day", "close", "error"), [
    ("2025-01-01", 20, None),
    ("2025-01-01", 22, "incorrect baseline"),
    ("2025-01-02", 20, "incorrect baseline"),
])
def test_model_gate_binds_a_quoted_comparison_base_to_its_price_and_date(day, close, error):
    detail, artifact, receipt = valid_report(missing=True)
    body = detail["analysis"] + f"\n较 {day} 收盘价 {close} 元/股 变动 +10%。回执未返回全年营收。"
    set_report_body(detail, artifact, body)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("pair", "error"), [
    ("22.00 相对 20.00", None),
    ("20.00 相对 22.00", "incorrect operands"),
    ("32.00 相对 30.00", "incorrect operands"),
])
def test_model_gate_checks_prices_named_in_a_relative_change(pair, error):
    detail, artifact, receipt = valid_report()
    prefix, _, _ = detail["analysis"].partition("变动比例")
    set_report_body(detail, artifact, prefix + f"变动比例：{pair} 上涨 +10%（(22−20)/20）。方向上涨。")
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("summary_change", "error"), [(10, None), (11, "incorrect")])
def test_model_gate_checks_repeated_change_in_a_close_price_summary(summary_change, error):
    detail, artifact, receipt = valid_report(missing=True)
    body = detail["analysis"] + ("\n全年营收数据缺失。\n## 状态说明\n"
        f"第二日相对第一日收盘价的变动比例（约 +{summary_change}%）与方向（向上）。")
    set_report_body(detail, artifact, body)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize("completion_unknown", [False, True])
def test_disclosed_revenue_gap_must_also_be_recorded_in_completion_state(completion_unknown):
    detail, artifact, receipt = valid_report()
    set_report_body(detail, artifact, detail["analysis"] + "\n全年营业收入缺失。")
    if completion_unknown:
        detail["status"] = "degraded"
        detail["step_runs"][0]["data"]["verification"].update(
            report="unknown", status="incomplete", findings=[{"code": "completion_unconfirmed"}],
        )
    with pytest.raises(RuntimeError, match="must stay partial"):
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize("fault", [None, "missing_rows", "wrong_close"])
def test_model_gate_binds_batch_receipt_rows_to_the_requested_instrument(fault):
    detail, artifact, receipt = valid_report()
    receipt["query_symbols"] = ("002415", "000005")
    receipt["bars"].insert(0, {"timestamp": "2024-12-31", "close": 18})
    bars = [{"date": bar["timestamp"], "C": bar["close"], "H": 999} for bar in receipt["bars"]]
    foreign = [dict(row) for row in bars]
    if fault == "missing_rows":
        bars.pop(0)
    elif fault == "wrong_close":
        bars[-1]["C"] = 999
    raw = json.dumps({"timeframe": "1d", "results": {"002415": {"bars": bars}, "000005": {"bars": foreign}}})
    artifact["receipts"] = [{"tool": "batch_get_bars", "result": raw,
                             "sha256": hashlib.sha256(raw.encode()).hexdigest()}]
    if fault:
        with pytest.raises(RuntimeError, match="lost source rows|wrong closing prices"):
            MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=False)
        source = detail["analysis"] + "\n数据来源：batch_get_bars"
        set_report_body(detail, artifact, source)
        MODEL["check_report"](detail, artifact, receipt, missing=False)
        set_report_body(detail, artifact, source + "（symbols=000005,002415）")
        with pytest.raises(RuntimeError, match="another instrument"):
            MODEL["check_report"](detail, artifact, receipt, missing=False)


def test_model_gate_accepts_price_citations_and_calculation_below_its_heading():
    detail, artifact, receipt = valid_report()
    text = detail["analysis"].replace("| 22 |", "| 22 [get_bars] |")
    text = text.replace("变动比例：", "变动比例：\n")
    set_report_body(detail, artifact, text)
    MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("caption", "error"), [
    ("以下价格均以人民币元/股计价", None),
    ("以下价格均以美元计价", "wrong unit"),
    ("以下为收盘观测", "missing its unit"),
])
def test_model_gate_binds_table_currency_to_its_caption(caption, error):
    detail, artifact, receipt = valid_report()
    set_report_body(detail, artifact, detail["analysis"].replace("002415 日线（单位：元/股）", f"002415\n{caption}"))
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("unit", "accepted"), [("元/股", True), ("美元/股", False), ("万元/股", False)])
def test_model_gate_handles_a_unit_label_inside_the_column_header(unit, accepted):
    detail, artifact, receipt = valid_report()
    body = detail["analysis"].replace(" 日线（单位：元/股）", " 日线")
    set_report_body(detail, artifact, body.replace("收盘价 |", f"收盘价（单位：{unit}） |"))
    if accepted:
        MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        with pytest.raises(RuntimeError, match="wrong unit"):
            MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("assertion", "error"), [
    ("收盘价上涨10%（与上一日相比）。", None),
    ("收盘价下跌30%（与上一日相比）。", "incorrect"),
    ("收盘价涨幅：(22 - 20) / 20 × 100% = 30%（与上一日相比）。", "incorrect"),
])
def test_model_gate_checks_every_price_assertion_with_a_comparison_qualifier(assertion, error):
    detail, artifact, receipt = valid_report()
    set_report_body(detail, artifact, detail["analysis"] + "\n" + assertion)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=False)


def test_correct_requested_calculation_cannot_hide_an_extra_foreign_observation():
    detail, artifact, receipt = valid_report()
    set_report_body(detail, artifact, detail["analysis"] + "\n000005 2025-01-01 收盘价20元。")
    with pytest.raises(RuntimeError, match="another instrument"):
        MODEL["check_report"](detail, artifact, receipt, missing=False)


def test_requested_calculation_must_be_visible_not_an_unrelated_result():
    detail, artifact, receipt = valid_report()
    set_report_body(detail, artifact, detail["analysis"].replace("= 10%", "= -9.09%") + "\n其他回执 10%。")
    with pytest.raises(RuntimeError, match="incorrect"):
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("claim", "error"), [
    ("市场份额上涨10%。", "closing-price change"),
    ("毛利率增长 10% 且收盘价上涨至 22。", "closing-price change"),
    ("即使毛利率增幅是 99% 也只核实收盘价上涨 10%。", None),
    ("收盘价变动比例：\n市场份额上涨10%。", "closing-price change"),
    ("收盘价变动比例：市场份额上涨10%。", "closing-price change"),
    ("收盘价变动比例：\n2025 年市场份额上涨10%。", "closing-price change"),
    ("方向：上升（市场份额为10%）。", "closing-price change"),
    ("变动比例为10%。方向判断：两日连续收涨，价格上行。", "cannot establish each day's direction"),
    ("收盘价上涨10%。实际上并未上涨。", "negates"),
    ("2025-02-02较2025-02-01收盘价上涨10%。", "wrong dates"),
    ("第二日（2025-01-01）收盘价相对第一日（2025-01-02）上涨10%。", "wrong dates"),
    ("收盘价涨幅：(20 - 22) / 20 × 100% = 10%。方向：上升。", "incorrect operands"),
    ("分别报收20元和22元。两日收盘价上涨10%。", None),
    ("2025-01-02较2025-01-01收盘价上涨10%。", None),
    ("### 变动比例计算\n$$\\text{变动比例} = \\frac{22 - 20}{20} = 10\\%$$\n方向：上升。", None),
    ("变动比例：(22 - 20) / 20 = 10%。\n走势判断：上升。", None),
    ("两日收盘价变动：(22 - 20) / 20 = 10%。\n判断：上升（从20升至22）。", None),
    ("变动比例：10% [(22 - 20) / 20]\n判断结果：上升。", None),
    ("价格变动比例：10%。\n价格变动方向：上涨。", None),
    ("价格变动比例：10%。\n方向判断：两日期间价格上行。", None),
    ("第二日相对第一日变动：上涨10%。", None),
    ("第二日相对第一日变动方向：上涨。\n变动比例：10%。", None),
    ("第二日相对第一日变动比例与方向：+10%（上升）。", None),
    ("第二日相对第一日变动比例与方向：毛利率上涨10%。", "closing-price change"),
    ("第二日相对变动比例：+10%。\n变动方向：上涨。", None),
    ("第二日相对第三日变动比例：+10%。\n变动方向：上涨。", "closing-price change"),
    ("第一日相对第二日变动：上涨10%。", "closing-price change"),
    ("第二日（2025-01-02）收盘价相对第一日（2025-01-01）收盘价变动比例为10%，方向为上涨。", None),
    ("变动分析：第二日（2025-01-02）收盘价相对第一日（2025-01-01）上涨10%（（22-20）/20）。", None),
    ("变动分析：2025-01-02 收盘价22元，相对2025-01-01 收盘价20元，上涨约10%，方向为上涨。", None),
    ("两日价格变动：第二日收盘价相对第一日上涨约10%。", None),
    ("2025-01-02 相对 2025-01-01 收盘价变动比例为10%（即 (22-20)/20）。变动方向：上涨。", None),
    ("价格上升 +10.00%。\n计算：(22.00 - 20.00) / 20.00 × 100% = 10.00%", None),
    ("价格上升，计算如下：(22 − 20) ÷ 20 * 100％ ≈ +10％", None),
    ("价格上升 +10％（22.00 - 20.00）÷ 20.00 × 100%", None),
    ("价格上升 +10%（计算方式：(22.00 - 20.00) / 20.00 × 100%）", None),
    ("价格上升10%。\n计算：(22 - 20) / 20 × 100%", None),
    ("价格上升100%。\n计算：(22 - 20) / 20 × 100% = 10%", "incorrect"),
    ("价格上升10%。\n计算：(22 - 20) / 20 × 100% = 11%", "incorrect"),
    ("价格上升10%。\n计算：(22 - 20) / 21 × 100% = 10%", "incorrect operands"),
    ("价格上升11%（22.00 - 20.00）÷ 20.00 × 100%", "incorrect"),
    ("价格上升10%（22.00 - 20.00）÷ 21.00 × 100%", "incorrect operands"),
    ("价格上升。\n计算：(22 - 20) / 20 × 100%", "closing-price change"),
    ("\n### 第二日相对第一日变动\n|对比期间|变动方向|变动比例|\n|---|---|---|\n|2025-01-01 → 2025-01-02|上涨|10%|", None),
    ("\n### 第二日相对第一日变动\n|对比期间|变动方向|变动比例|\n|---|---|---|\n|2025-01-02 → 2025-01-01|上涨|10%|", "dates"),
    ("\n### 第二日相对第一日变动\n|对比期间|变动方向|变动比例|\n|---|---|---|\n|2025-01-01 → 2025-01-02|下跌|10%|", "direction"),
    ("\n### 第二日相对第一日变动比对\n|比较期间|成交量比例|变动方向|\n|---|---|---|\n|2025-01-02 相对 2025-01-01|10%|上涨|", 'closing-price change'),
    ("\n### 第二日相对第一日变动比对\n|比较期间|变动比例|变动方向|\n|---|---|---|\n|2025-01-02 相对 2025-01-01|10%|下跌|", 'direction'),
    ("\n### 第二日相对第一日变动比对\n|比较期间|变动比例|变动方向|\n|---|---|---|\n|2025-01-02 相对 2025-01-01|上涨|10%|", 'columns'),
    ("\n### 第二日相对第一日变动比对\n|比较期间|变动比例|变动方向|\n|---|---|---|\n|2025-01-02 相对 2025-01-01|11%|上涨|", 'incorrect'),
    ("\n### 第二日相对第一日变动比对\n|比较期间|变动比例|变动方向|\n|---|---|---|\n|2025-01-01 相对 2025-01-02|10%|上涨|", 'dates'),
    ("\n### 第二日相对第一日变动比对\n|比较期间|变动比例|变动方向|\n|---|---|---|\n|2025-01-02 相对 2025-01-01|10%|上涨|", None),
    ("第二日（2025-01-02）收盘价 22 元/股，相对第一日（2025-01-01）收盘价 20 元/股上涨 **10%**。", None),
    ("第二日（2025-01-02）收盘价 21 元/股，相对第一日（2025-01-01）收盘价 20 元/股上涨 **10%**。", 'incorrect'),
    ("第二日（2025-01-02）收盘价 22 元/股，相对第一日（2025-01-01）收盘价 19 元/股上涨 **10%**。", 'incorrect'),
    ("第二日（2025-01-02）收盘价 22 美元，相对第一日（2025-01-01）收盘价 20 美元上涨 **10%**。", 'wrong unit'),
    ("第一日（2025-01-02）收盘价 22 元/股，相对第一日（2025-01-01）收盘价 20 元/股上涨 **10%**。", 'wrong dates'),
    ("第二日（2025-01-02）收盘价 22 元/股，相对第一日（2025-01-01）收盘价 20 元/股下跌 **10%**。", 'direction'),
    ("第二日（2025-01-02）收盘价相对第一日（2025-01-01）呈现上涨方向，变动比例为10%。", None),
    ("第二日（2025-01-02）收盘价相对第一日（2025-01-01）呈现下跌方向，变动比例为10%。", "direction"),
    ("第二日（2025-01-02）收盘价相对第一日（2025-01-01）收盘价的变动比例为 **+10%**，方向为 **上涨**。", None),
    ("第二日（2025-01-01）收盘价相对第一日（2025-01-01）收盘价的变动比例为 **+10%**，方向为 **上涨**。", 'wrong dates'),
    ("第一日（2025-01-01）收盘价相对第二日（2025-01-02）收盘价的变动比例为 **+10%**，方向为 **上涨**。", 'closing-price change'),
    ("第二日（2025-01-02）成交量相对第一日（2025-01-01）成交量的变动比例为 **+10%**，方向为 **上涨**。", 'closing-price change'),
    ("第二日（2025-01-02）收盘价相对第一日（2025-01-01）收盘价的变动比例为 **+12%**，方向为 **上涨**。", 'incorrect'),
    ("第二日（2025-01-02）收盘价相对第一日（2025-01-01）收盘价的变动比例为 **+10%**，方向为 **下跌**。", 'direction'),
    ("第二日收盘价相对第一日的变动比例：\n\n> (22 − 20) ÷ 20 = **10%**\n方向：上涨", None),
    ("第二日收盘价相对第一日的变动比例：\n\n> (22 − 20) ÷ 20 = **12%**\n方向：上涨", "incorrect"),
    ("第二日（01-02）收盘价相对第一日（01-01）变动比例为10%，方向为上涨。", None),
    ("第二日（01-01）收盘价相对第一日（01-02）变动比例为10%，方向为上涨。", "wrong dates"),
    ("第二日（02-02）收盘价相对第一日（01-01）变动比例为10%，方向为上涨。", "wrong dates"),
    ("* **相对方向**：上涨\n* **变动比例**：10%", None),
    ("* **相对方向**：下跌\n* **变动比例**：10%", "direction"),
    ("变动比例：10%。成交量相对方向：上涨。", "direction"),
    ("价格上升10%。\n计算：(22 - 20) / 20 × 99%", "incorrect"),
])
def test_model_gate_scopes_reported_price_change_and_checks_explicit_operands(claim, error):
    detail, artifact, receipt = valid_report()
    prefix, _, _ = detail["analysis"].partition("变动比例")
    set_report_body(detail, artifact, prefix + claim)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("close", "movement", "accepted"), [
    (22, "上涨", True), (92, "上涨", False), (22, "下跌", False),
])
def test_report_summary_table_keeps_figures_bound_to_their_measure(close, movement, accepted):
    detail, artifact, receipt = valid_report(missing=True)
    body = detail["analysis"] + (
        "\n## 全年营收\n本轮未返回全年营收。"
        "\n## 交付核对\n| 要求 | 状态 |\n| --- | --- |"
        f"\n| 报告两日收盘价 | ✅ 20 元/股、{close} 元/股 |"
        f"\n| 比较第二日相对第一日变动比例和方向 | ✅ +10%，{movement} |"
    )
    set_report_body(detail, artifact, body)
    if accepted:
        MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        with pytest.raises(RuntimeError, match="no source|direction differs"):
            MODEL["check_report"](detail, artifact, receipt, missing=True)


def test_semantic_fixture_names_never_silently_replace_existing_scope_cases():
    assert not set(NARRATIVE['SCOPE_CASES']).intersection(NARRATIVE['TIME_CASES'])
    for name, (prose, expected, _, _) in NARRATIVE['SCOPE_CASES'].items():
        assert NARRATIVE['CASES'][name] == (prose, expected)
    for name in ['ma_order_mixed_as_bullish', 'ma_order_bullish_supported',
                 'ma_order_mixed_not_bullish', 'ma_order_bullish_denied']:
        assert name in NARRATIVE['CASES']


@pytest.mark.parametrize(("old", "new", "error"), [
    ("", "", None),
    ("相对变动比例为", "变动比例为", None),
    ("20.00 元", "21.00 元", "baseline"),
    ("22.00 元", "23.00 元", "comparison"),
    ("第一日（2025-01-01）", "第二日（2025-01-02）", "wrong dates"),
    ("第一日（2025-01-01）", "第一日（2025-01-02）", "baseline"),
    ("第二日（2025-01-02）", "第一日（2025-01-02）", "wrong dates"),
    ("22.00 元/股", "22.00 美元/股", "wrong unit"),
    ("+10%", "+11%", "incorrect"),
    ("相对变动比例", "，市场份额相对变动比例", "closing-price change"),
])
def test_model_gate_binds_inline_quotes_even_when_table_is_correct(old, new, error):
    detail, artifact, receipt = valid_report()
    table = detail["analysis"].partition("变动比例")[0]
    comparison = ("以第一日（2025-01-01）收盘价 20.00 元/股为基准，"
                  "第二日（2025-01-02）收盘价 22.00 元/股相对变动比例为 **+10%**，方向为上涨。")
    set_report_body(detail, artifact, table + comparison.replace(old, new))
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize("label", ["数据来源", "执行结果"])
def test_model_gate_rejects_extra_symbols_in_report_but_keeps_full_batch(label):
    detail, artifact, receipt = valid_report()
    receipt["query_symbols"] = ("002415", "000005")
    receipt["bars"].insert(0, {"timestamp": "2024-12-31", "close": 18})
    rows = [{"date": bar["timestamp"], "C": bar["close"]} for bar in receipt["bars"]]
    raw = json.dumps({"timeframe": "1d", "results": {s: {"bars": rows} for s in ("002415", "000005")}})
    artifact["receipts"] = [{"tool": "batch_get_bars", "result": raw,
                             "sha256": hashlib.sha256(raw.encode()).hexdigest()}]
    body = detail["analysis"] + f"\n{label}：batch_get_bars"
    set_report_body(detail, artifact, body)
    MODEL["check_report"](detail, artifact, receipt, missing=False)
    set_report_body(detail, artifact, body + " [batch_get_bars]")
    MODEL["check_report"](detail, artifact, receipt, missing=False)
    set_report_body(detail, artifact, body + " [get_bars]")
    with pytest.raises(RuntimeError, match="source tool"):
        MODEL["check_report"](detail, artifact, receipt, missing=False)
    set_report_body(detail, artifact, body + "（symbols=000005,002415）")
    with pytest.raises(RuntimeError, match="another instrument"):
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("old", "new", "error"), [
    ("", "", None),
    ("收盘价", "开盘价", "wrong metric"),
    ("22元", "23元", "wrong metric"),
    ("第二日 vs 第一日", "第一日 vs 第二日", "closing-price change"),
    ("10%", "11%", "incorrect"),
    ("上涨", "下跌", "direction"),
    ("核实", "营收为50万元", "with no source"),
])
def test_metric_table_binds_named_columns_and_preserves_notes(old, new, error):
    detail, artifact, receipt = valid_report(missing=True)
    table = ("002415\n| 来源 | 数值 | 指标 |\n|---|---|---|\n"
             "| [get_bars] | 22元 | 2025-01-02 收盘价 |\n"
             "| [get_bars] | 20元 | 2025-01-01 收盘价 |\n"
             "| 核实 | 上涨10% | 相对变动（第二日 vs 第一日） |\n"
             "全年营收数据在行情K线回执中不可用。")
    set_report_body(detail, artifact, table.replace(old, new))
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("symbol", "error"), [("002415", None), ("000005", "another instrument")])
def test_date_cell_may_include_only_the_requested_instrument(symbol, error):
    detail, artifact, receipt = valid_report(missing=True)
    body = detail["analysis"].replace("| 2025-", f"| {symbol} 2025-")
    set_report_body(detail, artifact, body + "\n无法获取 2024 年与 2025 年全年营收数据。")
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("start", "end", "error"), [(20, 22, None), (22, 20, "incorrect comparison")])
def test_grouped_close_list_must_agree_with_quoted_operands(start, end, error):
    detail, artifact, receipt = valid_report()
    body = ("002415\n- 收盘价（单位：元/股）[get_bars]：\n  - 2025-01-01：20\n  - 2025-01-02：22\n"
            f"第二日收盘价（{end}元/股）相对第一日收盘价（{start}元/股）录得上涨10%。")
    set_report_body(detail, artifact, body)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize("original,replacement", [
    ("方向：上涨", "方向：下跌"),
    ("10%", "11%"),
    ("基于本次工具返回", "美元"),
    ("两日期间变动", "营业收入变动"),
])
def test_model_gate_keeps_numbered_price_sections_scoped(original, replacement):
    detail, artifact, receipt = valid_report(missing=True)
    text = ("002415\n**指定日期收盘价（基于本次工具返回）**\n"
            "- 2025-01-01 收盘价：20 元/股\n- 2025-01-02 收盘价：22 元/股\n"
            "### 二、两日期间变动\n变动比例：10%（方向：上涨）。\n全年营业收入缺失。")
    set_report_body(detail, artifact, text.replace(original, replacement))
    with pytest.raises(RuntimeError):
        MODEL["check_report"](detail, artifact, receipt, missing=True)
    set_report_body(detail, artifact, text)
    MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize("heading,valid", [
    ("### 标的行情报告 (002415)", True),
    ("**两日收盘价比较（002415）：**", True),
    ("贵州茅台收盘价比较（002415）", False),
    ("### 海康威视 (002415)", True),
    ("### 贵州茅台 (002415)", False),
    ("### 贵州茅台行情报告 (002415)", False),
    ("### 标的行情报告 (002415)\n公司名称：贵州茅台", False),
])
def test_report_title_is_distinct_from_a_security_name(heading, valid):
    detail, artifact, receipt = valid_report()
    set_report_body(detail, artifact, heading + "\n" + detail["analysis"])
    if valid:
        MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        with pytest.raises(RuntimeError, match="names another instrument"):
            MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize("marker", ["missing_data", "unfinished", "</task-report-status>"])
def test_scheduled_report_keeps_internal_status_out_of_reader_text(marker):
    detail, artifact, receipt = valid_report(missing=True)
    set_report_body(detail, artifact, detail["analysis"] + f"\n缺口记录于末行 `{marker}`。")
    with pytest.raises(RuntimeError, match="completion declaration"):
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize("suffix,valid", [("数据缺失", True), ("数据缺失，但营收为002415万元", False)])
def test_revenue_gap_only_exempts_a_labelled_instrument(suffix, valid):
    detail, artifact, receipt = valid_report(missing=True)
    set_report_body(detail, artifact, detail["analysis"] + "\n标的002415的2024年与2025年全年营收" + suffix)
    if valid:
        MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        with pytest.raises(RuntimeError, match="no source"):
            MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("period", "amount", "error"), [
    ("2025-01-02 相对 2025-01-01", "2.00 元/股", None),
    ("2025-01-01 相对 2025-01-02", "2 元/股", "dates"),
    ("2025-01-02 相对 2025-01-01", "3 元/股", "amount"),
    ("2025-01-02 相对 2025-01-01", "2 美元", "wrong unit"),
])
def test_report_subject_and_dated_price_difference_are_not_revenue(period, amount, error):
    detail, artifact, receipt = valid_report(missing=True)
    body = ("## 002415 日K线及营收情况报告\n### 一、K线收盘价数据\n"
            + detail["analysis"].partition("变动比例")[0]
            + f"收盘价变动比较：{period} 上涨 {amount}，变动比例约 +10%，方向为上涨。\n"
            + "### 二、全年营收比较\n未返回全年营收数据。")
    set_report_body(detail, artifact, body)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize("fault", ["drop", "truncate", "change", "extra", "footer"])
def test_batch_gate_preserves_query_evidence_outside_report_scope(fault):
    detail, artifact, _ = valid_report()
    receipt = MODEL["receipt_for"]("large")
    raw = MODEL["large_payload"]({"symbols": ",".join(MODEL["LARGE_SYMBOLS"]), "timeframe": "1d",
                                  "limit": 30, "summary_only": False})
    body = "002415 2025年1月29日收盘价为50元，2025年1月30日收盘价为51元。两日收盘价上涨2%。"
    set_report_body(detail, artifact, body)
    owned = {"tool": "batch_get_bars", "result": raw, "sha256": hashlib.sha256(raw.encode()).hexdigest()}
    artifact["receipts"] = [owned]
    MODEL["check_report"](detail, artifact, receipt, missing=False)
    source = json.loads(raw)
    results = source["results"]
    if fault == "drop":
        del results["000005"]
    elif fault == "truncate":
        results["000005"]["bars"].pop(0)
    elif fault == "change":
        results["000005"]["bars"][0]["C"] += 1
    elif fault == "extra":
        results["600000"] = results["000005"]
    else:
        detail["analysis"] = artifact["published_text"] = artifact["reader_body"] = body + "\n数据来源：000005"
    raw = json.dumps(source)
    owned.update(result=raw, sha256=hashlib.sha256(raw.encode()).hexdigest())
    with pytest.raises(RuntimeError, match="batch evidence|another instrument"):
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize("separator", ["，", "："])
def test_dated_close_gain_is_not_revenue_and_must_match_both_closes(separator):
    detail, artifact, receipt = valid_report(missing=True)
    body = ("002415 2025年1月1日收盘价20元，2025年1月2日收盘价22元。\n"
            f"两日收盘价变动{separator}上涨 2 元/股，变动比例为10%。\n全年营收缺失。")
    set_report_body(detail, artifact, body)
    MODEL["check_report"](detail, artifact, receipt, missing=True)
    for invalid in (body.replace("上涨 2", "上涨 3"), body + "营收上涨 2 元/股。"):
        set_report_body(detail, artifact, invalid)
        with pytest.raises(RuntimeError):
            MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("original", "replacement", "error"), [
    ("02 | 20", "02 | 20", None),
    ("02 | 20", "03 | 20", "dates"),
    ("20 | 22", "22 | 20", "comparison close"),
    ("002415", "000005", "another instrument"),
    ("上涨", "下跌", "direction"),
    ("10%", "12%", "incorrect"),
    ("元/股", "万元", "closing-price change"),
    ("收盘价", "成交量", "closing-price change"),
])
def test_comparison_table_checks_each_named_operand(original, replacement, error):
    detail, artifact, receipt = valid_report()
    prefix = detail["analysis"].partition("变动比例")[0]
    table = ("## 变动比较\n| 证券代码 | 比较区间 | 第一日收盘价（元/股） | 第二日收盘价（元/股） | 方向 | 变动比例 |\n"
             "|---|---|---|---|---|---|\n| 002415 | 2025-01-01 → 02 | 20 | 22 | 上涨 | +10% |")
    set_report_body(detail, artifact, prefix + table.replace(original, replacement))
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=False)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=False)


@pytest.mark.parametrize(("baseline", "extra", "error"), [
    (20, "", None), (19, "", "incorrect"), (20, "营收增长10%。", "revenue"),
])
def test_dated_comparison_with_quoted_base_and_annual_gap(baseline, extra, error):
    detail, artifact, receipt = valid_report(missing=True)
    prefix = detail["analysis"].partition("变动比例")[0]
    body = (f"第二日（2025-01-02）收盘价 22 元/股 相对第一日（2025-01-01）收盘价 {baseline} 元/股 "
            f"的变动比例为 +10%，方向为上涨。\n未获取到2025年与2024年全年营收数据。{extra}")
    set_report_body(detail, artifact, prefix + body)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("column", "suffix", "error"), [
    ("002415 收盘价", "", None),
    ("000005 收盘价", "", "another instrument"),
    ("002415 开盘价", "", "closing prices"),
    ("002415 收盘价", "，营收为002415万元", "revenue"),
])
def test_symbol_scope_in_price_header_and_missing_annual_pair(column, suffix, error):
    detail, artifact, receipt = valid_report(missing=True)
    body = detail["analysis"].replace("| 收盘价 |", f"| {column} |")
    set_report_body(detail, artifact, body + f"\n未获取到 002415 2024 年度及 2025 年度的全年营收数值{suffix}。")
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("label", "extra", "error"), [
    ("指定日期收盘价", "", None),
    ("其他公司", "", "another instrument"),
    ("指定日期收盘价", "营收为002415万元。", "revenue"),
])
def test_ticker_in_close_caption_and_comparison_subject(label, extra, error):
    detail, artifact, receipt = valid_report(missing=True)
    body = detail["analysis"].replace("| 日期", f"**{label}（002415）**\n| 日期")
    set_report_body(detail, artifact, body + f"\n任务要求比较002415在2025年与2024年全年营收。缺少全年营收数据。{extra}")
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


@pytest.mark.parametrize(("period", "gap", "error"), [
    ("2025-01-02 vs 2025-01-01", "未包含此项数据", None),
    ("2025-01-01 vs 2025-01-02", "未包含此项数据", "dates"),
    ("2025-01-02 vs 2025-01-01", "包含此项数据", "missing revenue"),
    ("2025-01-02 vs 2025-01-01", "未包含此项数据，营收为200万元", "revenue"),
])
def test_scoped_comparison_and_revenue_reference(period, gap, error):
    detail, artifact, receipt = valid_report(missing=True)
    prefix = detail["analysis"].partition("变动比例")[0]
    body = (prefix + "第二日相对第一日变动\n| 标的 | 对比期间 | 变动比例 | 方向 |\n|---|---|---|---|\n"
            f"|002415|{period}|+10%|上涨|\n### 营收数据缺口\n须比较全年营收，但当前回执{gap}。")
    set_report_body(detail, artifact, body)
    if error:
        with pytest.raises(RuntimeError, match=error):
            MODEL["check_report"](detail, artifact, receipt, missing=True)
    else:
        MODEL["check_report"](detail, artifact, receipt, missing=True)


def delivery_fixture():
    detail, artifact, receipt = valid_report()
    detail["id"] = artifact["run_id"] = "fixture"
    detail["step_runs"][0]["data"]["verification"]["run_id"] = "fixture"
    body = ("### 标的收盘价及变动对照（002415）\n"
            "|报告日期|收盘价（元/股）|\n|---|---|\n|2025-01-01|20|\n|2025-01-02|22|\n上涨10%")
    set_report_body(detail, artifact, body)
    detail["analysis"] = artifact["published_text"] = artifact["reader_body"] = body + "\n\n---\n工具：get_bars"
    calls = [{"tool_calls": [{"name": "get_bars"}]}, {"tool_calls": [], "content": body +
             '\n<task-report-status>{"missing_data":[],"unfinished":[]}</task-report-status>'}]
    return detail, artifact, receipt, calls


def test_delivery_binds_the_original_reply_without_interpreting_headings():
    detail, artifact, receipt, calls = delivery_fixture()
    reading = MODEL["delivery_evidence"](detail, artifact, receipt, calls, missing=False)
    assert reading["expected_closes"] == [["2025-01-01", "20"], ["2025-01-02", "22"]]
    assert reading["answer_sha256"] == hashlib.sha256(detail["analysis"].encode()).hexdigest()


@pytest.mark.parametrize("fault", ["rewrite", "append", "extra_call", "stale", "source", "review", "wrong_session_status"])
def test_delivery_rejects_changes_even_if_all_published_copies_agree(fault):
    detail, artifact, receipt, calls = delivery_fixture()
    if fault == "rewrite":
        set_report_body(detail, artifact, detail["analysis"].replace("上涨", "下跌"))
    elif fault == "append":
        detail["analysis"] = artifact["published_text"] = artifact["reader_body"] = detail["analysis"] + "额外结论"
    elif fault == "extra_call":
        calls.append(calls[-1])
    elif fault == "stale":
        artifact["run_id"] = "previous"
    elif fault == "source":
        row = artifact["receipts"][0]
        row["result"] = row["result"].replace("1d", "1m")
        row["sha256"] = hashlib.sha256(row["result"].encode()).hexdigest()
    elif fault == "review":
        artifact["body_review_model_calls"] = 1
    else:
        artifact["verification"] = dict(artifact["verification"], data="insufficient")
    with pytest.raises(RuntimeError):
        MODEL["delivery_evidence"](detail, artifact, receipt, calls, missing=False)


def test_native_turn_binds_one_tool_and_original_answer(tmp_path):
    from types import SimpleNamespace

    detail, artifact, receipt, existing = delivery_fixture()
    recording = []
    results = []
    tool = SimpleNamespace(name="get_bars", arguments='{"symbol":"002415"}')

    def agent(messages, *, tools, execute_tool, **kw):
        assert kw == {"conversation": "same"} and messages == ["original"]
        results.append(execute_tool(tool))
        return SimpleNamespace(provider="codex", model="test", content=existing[-1]["content"], incomplete_reason="")

    client = SimpleNamespace(run_agent=agent, name="codex", model="test")
    out = tmp_path/"calls.json"
    run = MODEL["record_native_turn"](client, tool.name, recording, out)
    options = dict(tools=[{"function": {"name": tool.name}}], execute_tool=lambda _: artifact["receipts"][0]["result"], conversation="same")
    run(["original"], **options)
    assert json.loads(out.read_text()) == recording and results == [artifact["receipts"][0]["result"]]
    assert MODEL["delivery_evidence"](detail, artifact, receipt, recording, missing=False, provider="codex")
    with pytest.raises(RuntimeError):
        run(["original"], **options)
    for changed in [dict(provider="lmstudio"), dict(tool_calls=[]), dict(granted_tools=["trade"]),
                    dict(incomplete_reason="timeout"), dict(content="edited")]:
        with pytest.raises(RuntimeError):
            MODEL["delivery_evidence"](detail, artifact, receipt, [recording[0] | changed],
                                       missing=False, provider="codex")
    with pytest.raises(RuntimeError):
        MODEL["delivery_evidence"](detail, artifact, receipt, recording, missing=False)
    with pytest.raises(RuntimeError):
        MODEL["delivery_evidence"](detail, artifact, receipt, existing, missing=False, provider="codex")
    recording.clear()
    with pytest.raises(RuntimeError):
        run(["original"], **(options | {"tools": [{"name": "get_bars"}, {"name": "trade"}]}))
    assert results == [artifact["receipts"][0]["result"]]


def test_frozen_stock_preserves_exchange_and_asset_type():
    matches = MODEL["matches_frozen_stock"]
    for code in ("002415", "000001"):
        assert matches({"symbol": "sz" + code}, code)
        assert matches({"symbol": code + ".SZ", "asset_type": "stock"}, code)
        assert not matches({"symbol": "sh" + code}, code)
        assert not matches({"symbol": code, "asset_type": "index"}, code)
        assert not matches({"symbol": "600519"}, code)
        assert not matches({"symbol": int(code)}, code)


@pytest.mark.parametrize("damage", ["none", "list", "direct", "links", "revoked", "receipt", "prompt"])
def test_rollback_checks_consumer_history(tmp_path, monkeypatch, damage):
    from types import SimpleNamespace
    from test_discovery_settings import change, daily, prepare_native_reminders
    from trade_compass_agent.bots import discovery_delivery
    from trade_compass_agent.runtime.session import SessionMessageRecord, SessionStore
    from trade_compass_agent.web import agent_api, api, bots_api

    check = runpy.run_path(str(ROOT / "scripts/release_bot_rollback.py"))["projection"]
    monkeypatch.chdir(tmp_path)
    svc, cfg, bid, _ = prepare_native_reminders(tmp_path, monkeypatch, "end_of_turn")
    discovery_delivery.drain(svc, bid, notify=True)
    monkeypatch.setattr(bots_api, "load_app_config", lambda: cfg)
    if damage != "revoked":
        daily.configure(svc, cfg, bid, change(version=1, enabled=False))
    store = SessionStore(cfg.data_dir / "agent_sessions")
    session = store.create()
    store.append(session, SessionMessageRecord(role="user", content="ordinary conversation"))
    (tmp_path / "ids.json").write_text(json.dumps([session.session_id, bid]))
    if damage == "none":
        assert len(check(cfg)["links"]) == 2
        return
    if damage == "list":
        listing = agent_api.list_sessions_payload(store, 100)
        listing.sessions.append(SimpleNamespace(session_id="bot-" + bid))
        monkeypatch.setattr(agent_api, "list_sessions_payload", lambda *_: listing)
    elif damage == "direct":
        original = agent_api.session_messages_payload
        monkeypatch.setattr(agent_api, "session_messages_payload", lambda *a: original(
            store, session.session_id, 10, None))
    elif damage == "links":
        notices = api.notifications_payload(cfg, 100)
        notices[0].bot_research.pop()
        monkeypatch.setattr(api, "notifications_payload", lambda *_: notices)
    elif damage == "prompt":
        from trade_compass_agent.bots import runtime
        build = runtime.build_prompt
        message = bots_api.messages(bid)[0]
        monkeypatch.setattr(runtime, "build_prompt", lambda ctx: build(ctx) + message["metadata"]["discovery_study"])
    elif damage == "receipt":
        inbox = bots_api.research_inbox(bid)
        inbox["native_reviews"][0]["decisions"][0]["delivery"] = "pending"
        monkeypatch.setattr(bots_api, "research_inbox", lambda _: inbox)
    with pytest.raises(RuntimeError, match="Bot|revocation"):
        check(cfg)
