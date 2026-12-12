"""Runtime metadata is a source for its own status, never market quantities."""
import json
from pathlib import Path

import pytest

from trade_compass_agent.bots.evidence import receipt_context
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog, ReportDocument
from trade_compass_agent.runtime.bot_report_publication import publish_report
from trade_compass_agent.runtime.report_audit import assertion_id


@pytest.mark.parametrize('quantity,denial', [(None, False), ('price', False), ('scalar', False), ('date', False), (None, True)])
def test_actual_publication_resolves_registered_metadata_without_granting_values_or_overriding_denials(quantity, denial):
    fixture = json.loads((Path(__file__).parent / 'fixtures/bot_report_precision.json').read_text())
    evidence = fixture['tool_results'] + [['bot_tool_info', json.dumps({'function': {
        'name': 'get_bars', 'description': '示例数据不能建立真实市场事实。'}})]]
    catalog = EvidenceCatalog.build(evidence, run_scope='runtime-context')
    method = next(f for f in catalog.facts.values() if f.pointer == '/method')
    text = {'price': '实际价格38元。', 'scalar': '实际数量38。', 'date': '实际日期2026-11-01。'}.get(
        quantity, '本次数据为示例，成交量单位未知。')
    document = ReportDocument(schema_version=1, items=[dict(id='context', type='inference',
        section='assessment', text=text, refs=[method.id])])
    requests = []
    def model(system, user):
        payload = json.loads(user)
        requests.append(payload)
        if 'extraction_items' in payload:
            return json.dumps({'rows': [dict(id='context', numbers=[dict(statement=text,
                value='2026-11-01' if quantity == 'date' else 38, unit='元' if quantity == 'price' else '',
                role='time_identity' if quantity == 'date' else 'business_quantity')]
                                             if quantity else [])]})
        if 'audit_items' in payload:
            experiment = next(r['id'] for r in payload['receipts'] if r['tool'] == 'bot_run_experiment')
            tool = next(r['id'] for r in payload['receipts'] if r['tool'] == 'bot_tool_info')
            return json.dumps({'reviews': [dict(id='context', claims=[dict(id='metadata', statement=text,
                kind='observation', refs=[experiment], verdict='contradicted' if denial else 'supported',
                reason='本条与元数据冲突' if denial else ''), dict(id='interpretation', statement='示例不能证明真实行情',
                    kind='analysis', refs=[tool, 'metadata'], verdict='supported', reason='')],
                number_checks=[dict(number_id=assertion_id('context', 0),
                    binding=dict(type='claim', claim_ref='metadata', representation='direct'))] if quantity else [])]})
        return '{"missing":[]}'
    pub = publish_report(task='说明本次验证的数据性质和边界', draft=text, tool_results=evidence,
                         prepared_document=document, run_scope='runtime-context', call=model)
    assert (pub.verification['status'] == 'complete') is (not quantity and not denial)
    assert sum('audit_items' in p for p in requests) == 1
    if quantity or denial:
        assert 'context' not in pub.artifact['rendered_items']
    else:
        assert text in pub.text
        assert pub.artifact['factual_audit']['reviews'][0]['claims'][0]['refs'] == [
            next(r['id'] for r in catalog.receipts if r['tool'] == 'bot_run_experiment')]


def test_metadata_projection_excludes_prices_returns_account_values_and_unregistered_receipts():
    data = {'experiment_id': 'owned', 'method': 'event_statistics', 'status': 'no_events',
            'baseline': {'mean_return': .9}, 'events': {'count': 10}, 'balance': 10000,
            'metadata': {'volume_unit': 'unknown', 'source': 'sample', 'close': 99, 'balance': 10000}}
    fact = receipt_context('bot_run_experiment', data, 'receipt')
    projection = json.loads(fact.value)
    assert fact.kind == 'runtime_metadata' and fact.unit == ''
    assert projection['metadata'] == {'source': 'sample', 'volume_unit': 'unknown'}
    assert not {'baseline', 'events', 'balance'} & projection.keys()
    assert receipt_context('get_bars', data, 'receipt') is None
