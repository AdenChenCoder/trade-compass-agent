"""Captured Bot publication: display precision cannot become a factual conflict."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path

import pytest

from trade_compass_agent.runtime.report_audit import ClaimExtraction, FactAudit, audit_findings
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog, Fact, ReportDocument, validate_document


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Precision regressions must not invoke a model')
    monkeypatch.setattr('trade_compass_agent.llm.providers.create_chat_client', forbidden)


@pytest.fixture
def capture():
    return json.loads((Path(__file__).parent / 'fixtures/bot_report_precision.json').read_text())


def catalog_for(capture, changed_mean=None):
    original = EvidenceCatalog.build(capture['tool_results'], run_scope=capture['run_scope'])
    tools = deepcopy(capture['tool_results'])
    if changed_mean is not None:
        for result in tools:
            if result[0] == 'bot_run_experiment':
                body = json.loads(result[1])
                body['baseline']['mean_return'] = changed_mean
                result[1] = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    catalog = EvidenceCatalog.build(tools, run_scope=capture['run_scope'])
    document = deepcopy(capture['document'])
    changed_ids = {fact.id: next(new.id for new in catalog.facts.values()
                   if (new.metric, new.pointer, new.subject) == (fact.metric, fact.pointer, fact.subject))
                   for fact in original.facts.values()}
    for item in document['items']:
        if item.get('ref') in changed_ids:
            item['ref'] = changed_ids[item['ref']]
        if 'refs' in item:
            item['refs'] = [changed_ids.get(ref, ref) for ref in item['refs']]
    findings, rendered, _ = validate_document(ReportDocument.model_validate(document), catalog)
    assert all(f.category == 'data' for f in findings)
    return catalog, rendered


def review(capture, catalog):
    return audit_findings(FactAudit.model_validate(capture['audit']), capture['audit_items'], catalog,
                          ClaimExtraction.model_validate(capture['extraction']))


def test_captured_real_assertions_pass_without_rewriting_source_or_analysis(capture):
    catalog, rendered = catalog_for(capture)
    assert not review(capture, catalog)
    mean = catalog.resolve('fact-baseline-mean')
    assert mean.value == '0.590539055031571600' and mean.display_decimals == 2
    assert '0.59%' in rendered['fact-baseline-mean']
    assert '0.974864028415645100%' not in rendered['fact-baseline-median']
    assert '71.05%' in rendered['fact-baseline-positive']
    assert any(f.metric == '/events/count' and f.value == '0' for f in catalog.facts.values())
    assert not any(f.metric == '/events/mean_return' for f in catalog.facts.values())
    # The previous exact-only comparison rejected this same supported output.
    catalog.facts = {key: replace(f, display_decimals=None) for key, f in catalog.facts.items()}
    catalog.derived = {key: replace(f, display_decimals=None) for key, f in catalog.derived.items()}
    assert review(capture, catalog)[0].code == 'factual_audit_rejected'


def test_changed_evidence_is_rejected_without_different_report_wording(capture):
    catalog, _ = catalog_for(capture, changed_mean=.006005390550315716)
    assert review(capture, catalog)[0].code == 'factual_audit_rejected'


@pytest.mark.parametrize('value,unit,accepted', [
    ('0.59', '%', True), ('0.5905', '%', True), ('0.60', '%', False),
    ('0.5904', '%', False), ('0.59', '元', False), ('0.59', '', False),
    ('0', '%', False), ('0.00', '%', False),
])
def test_explicit_precision_checks_actual_value_and_unit(capture, value, unit, accepted):
    catalog, _ = catalog_for(capture)
    capture['extraction']['rows'][0]['numbers'][7].update(value=value, unit=unit)
    assert (not review(capture, catalog)) is accepted


def test_supported_numbers_cannot_clear_an_actual_semantic_rejection(capture):
    catalog, _ = catalog_for(capture)
    capture['audit']['reviews'][0]['claims'][5].update(kind='observation', verdict='contradicted', reason='来源统计口径不支持该事实断言')
    assert review(capture, catalog)[0].code == 'factual_audit_rejected'


@pytest.mark.parametrize('relation,value,accepted', [('gt', '.59', True), ('gt', '.60', False),
                                                  ('eq', '.59', True), ('le', '.59', False)])
def test_rounding_does_not_change_inequality_boundaries(capture, relation, value, accepted):
    catalog, _ = catalog_for(capture)
    capture['extraction']['rows'][0]['numbers'][7].update(value=value, relation=relation)
    assert (not review(capture, catalog)) is accepted


def test_source_observations_keep_exact_comparison_and_tiny_values_keep_their_sign():
    source = Fact('id', 'r', '/value', '真实来源', '', 'metric', '指标', '0.590539', '%', None, 'percentage', 'source')
    assert source.display_decimals is None and not source.matches_display_value(Decimal('.59'))
    tiny = replace(source, value='.000001', display_decimals=2)
    assert tiny.display_value() == '.000001' and not tiny.matches_display_value(Decimal('0.00'))
    negative = replace(source, value='-1.25', display_decimals=2)
    assert negative.matches_display_value(Decimal('-1.3'))
    assert not negative.matches_display_value(Decimal('1.3'))
    assert not negative.matches_display_value(Decimal('-1'))


@pytest.mark.parametrize('changes', [{'display_decimals': 0}, {'display_decimals': True},
                                   {'display_decimals': 2, 'kind': 'count'},
                                   {'display_decimals': 2, 'unit': '元'}])
def test_display_metadata_cannot_grant_rounding_to_counts_prices_or_invalid_precision(changes):
    source = Fact('id', 'r', '/value', '来源', '', 'metric', '指标', '.590539', '%', None, 'percentage', 'source')
    with pytest.raises(ValueError, match='显示精度'):
        replace(source, **changes)


def test_captured_publication_and_persisted_artifact_keep_only_actual_data_gaps(capture, tmp_path):
    from trade_compass_agent.runtime.bot_report_publication import publish_report, persist_publication
    calls = []
    def recorded_model(system, user):
        payload = json.loads(user)
        calls.append(list(payload))
        if 'schema' in payload:
            # Preserve the real initial empty response and its one bounded repair.
            return json.dumps(capture['document'] if 'previous_document' in payload
                              else {'schema_version': 1, 'items': []}, ensure_ascii=False)
        if 'extraction_schema' in payload:
            return json.dumps(capture['extraction'], ensure_ascii=False)
        if 'audit_items' in payload:
            return json.dumps(capture['audit'], ensure_ascii=False)
        assert 'coverage_schema' in payload
        return json.dumps(capture['coverage'], ensure_ascii=False)
    publication = publish_report(task=capture['task'], draft=capture['draft'],
        tool_results=capture['tool_results'], current_tool_results=[], run_scope=capture['run_scope'],
        call=recorded_model, run_id='precision-publication')
    assert len(calls) == 5
    assert publication.verification['execution'] == 'completed'
    assert publication.verification['findings'] and all(f['category'] == 'data' for f in publication.verification['findings'])
    assert '平均毛收益约0.59%' in publication.text and '上涨比例约71.1%' in publication.text
    assert '0.590539055031571600%' not in publication.text
    assert '0.59%' in publication.text and '71.05%' in publication.text
    stored = persist_publication(tmp_path / 'data', publication)
    artifact = json.loads((tmp_path / 'data/report_artifacts' / (stored['artifact_id'] + '.json')).read_text())
    mean = next(f for f in artifact['facts'] if f['metric'] == '/baseline/mean_return')
    assert mean['value'] == '0.590539055031571600' and mean['display_decimals'] == 2
    assert artifact['factual_extraction'] == capture['extraction']
    assert artifact['factual_audit'] == FactAudit.model_validate(capture['audit']).model_dump()
    assert artifact['receipts'][1]['result'] == capture['tool_results'][1][1]
