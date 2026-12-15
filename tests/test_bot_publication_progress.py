"""Consumer checks for bounded review checkpoints, with explicit model doubles."""
from copy import deepcopy
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
import json

import pytest

from test_bot_study_publication import scene as scene
from test_report_review_contract import study_scene as study_scene
from bot_contract_helpers import report_reply
from trade_compass_agent.bots.publication import study_document
from trade_compass_agent.llm.providers import ChatMessage
from trade_compass_agent.runtime.report_audit import ClaimExtraction
from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
from trade_compass_agent.runtime.report_progress import PublicationCheckpoint, split_items
from trade_compass_agent.runtime.bot_report_publication import publish_report


def drive(scene, *, reject=False):
    study, evidence = scene
    document = study_document(study, evidence, 'scope')
    calls, checkpoints = [], []
    def model(system, user):
        payload = json.loads(user)
        calls.append(payload)
        if 'coverage_schema' in payload:
            return '{"missing":[]}'
        if reject and 'audit_items' in payload:
            return json.dumps({'reviews': [{'id': item['id'], 'claims': [dict(
                statement=item['text'], kind='observation', refs=[], verdict='unsubstantiated',
                reason='没有来源支持该断言')]} for item in payload['audit_items']]})
        response = report_reply([ChatMessage(role='system', content=system), ChatMessage(role='user', content=user)])
        assert response is not None
        return response.content
    def save(state):
        raise PublicationCheckpoint(state)
    kwargs = dict(task='评议笔记及其证据边界', draft=study.model_dump_json(), tool_results=evidence,
                  prepared_document=document, run_scope='scope', run_id='run', call=model, on_checkpoint=save)
    progress = None
    for _ in range(4):
        try:
            publication = publish_report(**kwargs, progress=progress)
            return publication, calls, checkpoints, kwargs
        except PublicationCheckpoint as checkpoint:
            # JSON serialization/reopen, rather than shared in-memory state.
            progress = json.loads(json.dumps(checkpoint.state))
            checkpoints.append(progress)
    pytest.fail('Review failed to finish within its bounded stages')


@pytest.mark.parametrize('reject', [False, True])
def test_resume_reviews_every_field_once_and_never_resamples_a_completed_denial(scene, reject):
    publication, calls, checkpoints, _ = drive(scene, reject=reject)
    assert len(checkpoints) == 3
    assert [p['calls_used'] for p in checkpoints] == [1, 2, 3]
    assert len(calls) == publication.artifact['publication_progress']['calls_used'] == 4
    assert sum('extraction_items' in p for p in calls) == 1
    audited = [item['id'] for p in calls for item in p.get('audit_items', [])]
    assert audited == [item['id'] for item in publication.artifact['document']['items']]
    assert sum('audit_items' in p for p in calls) == 2
    assert sum('coverage_schema' in p for p in calls) == 1
    assert (publication.verification['status'] == 'complete') is not reject
    if reject:
        assert any(f['code'] == 'study_content_unavailable' for f in publication.verification['findings'])


@pytest.mark.parametrize('changed', ['task', 'draft', 'tool_results', 'run_scope', 'calls_used'])
def test_changed_inputs_or_invalid_checkpoint_cannot_call_a_model(scene, changed):
    _, _, checkpoints, kwargs = drive(scene)
    kwargs = deepcopy(kwargs)
    progress = checkpoints[0]
    if changed == 'calls_used':
        progress['calls_used'] = 7
    elif changed == 'tool_results':
        kwargs[changed].append(('user_statement', '{"content":"new input"}'))
    else:
        kwargs[changed] += 'changed'
    kwargs['call'] = lambda *a: pytest.fail('Changed checkpoint must fail before a model request')
    with pytest.raises(ValueError):
        publish_report(**kwargs, progress=progress)


@pytest.mark.parametrize('count', [0, 1, 2, 11, 120])
def test_partitions_keep_zero_one_and_multiple_rows_exactly_once(count):
    items = [{'id': str(i), 'text': '原始字段。' * (i + 1)} for i in range(count)]
    extraction = ClaimExtraction(rows=[{'id': item['id'], 'numbers': []} for item in items])
    assert [item for batch in split_items(items, extraction) for item in batch] == items


def test_checkpoint_reopens_without_publishing_draft_or_replaying_research(study_scene, monkeypatch):
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.bots.store import BotService
    import trade_compass_agent.runtime.bot_report_publication as module
    service, bot, claim, config = study_scene
    real = module.publish_report
    calls = []
    def model(system, user):
        calls.append(json.loads(user))
        return report_reply([ChatMessage(role='system', content=system), ChatMessage(role='user', content=user)]).content
    monkeypatch.setattr(module, 'publish_report', lambda **kwargs: real(**{**kwargs, 'call': model}))
    monkeypatch.setattr('trade_compass_agent.llm.providers.create_chat_client', lambda _: object())
    monkeypatch.setattr('trade_compass_agent.bots.runtime.AgentLoop.from_config',
                        lambda *a, **k: pytest.fail('Review cannot repeat research'))
    initial = service.snapshot(bot['id'])
    revision = claim['work']['revision']
    for step in range(4):
        remaining = (datetime.fromisoformat(claim['deadline']) - datetime.now(timezone.utc)).total_seconds()
        assert 895 < remaining <= 900
        BotExecutor(config, service).execute(claim)
        service = BotService(service.data_dir, service.memory_dir)
        view = service.snapshot(bot['id'])
        assert view['work'][0]['revision'] == revision
        if step < 3:
            assert not view['artifacts'] and view['messages'] == initial['messages']
            assert view['work'][0]['continuation_count'] == step + 2
            claim = service.claim('work')
            assert claim is not None
    assert view['work'][0]['state'] == 'completed'
    assert len(view['artifacts']) == 1 and len(view['messages']) == len(initial['messages']) + 1
    assert len(calls) == 4


def test_only_named_calculator_parameters_inherit_their_dimension():
    receipt = json.loads((Path(__file__).parent / 'fixtures/bot_report_precision.json').read_text())
    catalog = EvidenceCatalog.build(receipt['tool_results'], run_scope='units')
    parameter = next(f for f in catalog.facts.values() if f.pointer == '/parameters/window')
    assert parameter.kind == 'parameter' and parameter.unit == '个交易日'
    for unit in ['', '日', '交易日', '个交易日']:
        assert parameter.normalize_quantity(Decimal(5), unit) == Decimal(5)
    for unit in ['元', '%', '年', '自然日']:
        assert parameter.normalize_quantity(Decimal(5), unit) is None
    ordinary = next(f for f in catalog.facts.values() if f.kind == 'percentage')
    assert ordinary.normalize_quantity(Decimal(5), '') is None


@pytest.mark.parametrize('kind,unit,actual,accepted', [
    ('count', '个', '38', True), ('count', '根', '46', True),
    ('count', '单位未提供', '38', False), ('count', '股', '38', False),
    ('count', '个', '1.5', False), ('count', '个', '-1', False),
    ('price', '元/股', '38', False), ('money', '元', '38', False),
    ('quantity', '股', '38', False), ('volume', '手', '38', False),
    ('percentage', '%', '38', False)])
def test_only_registered_integer_cardinalities_have_an_intrinsic_scalar_unit(kind, unit, actual, accepted):
    from trade_compass_agent.runtime.bot_report_contract import Fact
    fact = Fact('id', 'receipt', '/count', '实际来源', '', 'count', '指标', actual, unit, None, kind, 'source')
    assert (fact.normalize_quantity(Decimal(38), '') == Decimal(38)) is accepted
    if kind == 'count':
        for conflict in ['万元', '股', '手', '%']:
            if conflict != unit:
                assert fact.normalize_quantity(Decimal(38), conflict) is None


@pytest.mark.parametrize('actual,unit,accepted', [(46, '', True), (47, '', False), (46, '元', False)])
def test_scalar_count_binding_still_compares_actual_evidence_without_changing_report_wording(actual, unit, accepted):
    from trade_compass_agent.runtime.report_audit import FactAudit, assertion_id, audit_findings
    fixture = json.loads((Path(__file__).parent / 'fixtures/bot_report_precision.json').read_text())
    evidence = deepcopy(fixture['tool_results'])
    for entry in evidence:
        if entry[0] == 'bot_run_experiment':
            data = json.loads(entry[1])
            data['coverage']['bar_count'] = actual
            entry[1] = json.dumps(data, ensure_ascii=False)
    catalog = EvidenceCatalog.build(evidence, run_scope='cardinality')
    fact = next(f for f in catalog.facts.values() if f.pointer == '/coverage/bar_count')
    text = '实际覆盖bar_count=46。'
    extracted = ClaimExtraction(rows=[dict(id='coverage', numbers=[dict(statement=text, value=46, unit=unit,
                                                                        role='evidence_coverage')])])
    audit = FactAudit(reviews=[dict(id='coverage', claims=[dict(id='observed', statement=text,
        kind='observation', refs=[fact.id], verdict='supported', reason='')], number_checks=[dict(
            number_id=assertion_id('coverage', 0), binding=dict(type='fact', ref=fact.id, field='value'))])])
    findings = audit_findings(audit, [dict(id='coverage', text=text)], catalog, extracted)
    assert (not findings) is accepted
    if not accepted:
        assert findings[0].code == 'factual_audit_rejected'


@pytest.mark.parametrize('value,unit,accepted', [(5, '', True), (5, '个交易日', True),
    (6, '', False), (6, '个交易日', False), (5, '元', False)])
def test_current_parameter_binding_checks_original_value_and_dimension(value, unit, accepted):
    from trade_compass_agent.runtime.report_audit import FactAudit, assertion_id, audit_findings
    receipt = json.loads((Path(__file__).parent / 'fixtures/bot_report_precision.json').read_text())
    catalog = EvidenceCatalog.build(receipt['tool_results'], run_scope='units')
    parameter = next(f for f in catalog.facts.values() if f.pointer == '/parameters/window')
    items = [{'id': 'setting', 'text': '本次计算的窗口设置'}]
    extracted = ClaimExtraction(rows=[{'id': 'setting', 'numbers': [dict(statement='window设置', value=value, unit=unit)]}])
    audit = FactAudit(reviews=[{'id': 'setting', 'claims': [], 'number_checks': [dict(
        number_id=assertion_id('setting', 0), binding=dict(type='fact', ref=parameter.id, field='value'))]}])
    assert (not audit_findings(audit, items, catalog, extracted)) is accepted


@pytest.mark.parametrize('wrong_date,unrelated_receipt', [(False, False), (True, False), (False, True)])
def test_requested_period_is_not_observed_coverage_or_an_unrelated_receipt(wrong_date, unrelated_receipt):
    from trade_compass_agent.runtime.report_audit import FactAudit, assertion_id, audit_findings
    fixture = json.loads((Path(__file__).parent / 'fixtures/bot_report_precision.json').read_text())
    if unrelated_receipt:
        fixture['tool_results'].append(['get_bars', '{"symbol":"300750","close":99}'])
    catalog = EvidenceCatalog.build(fixture['tool_results'], run_scope='metadata')
    start = next(f for f in catalog.facts.values() if f.pointer == '/parameters/start_date')
    end = next(f for f in catalog.facts.values() if f.pointer == '/parameters/end_date')
    note = next(f for f in catalog.facts.values() if f.pointer == '/content')
    assert start.kind == end.kind == 'identity'
    assert (start.value, end.value) == ('2020-01-01', '2026-11-01')
    assert start.receipt_id != note.receipt_id
    original = '2021-01-01' if wrong_date else '2020-01-01'
    extracted = ClaimExtraction(rows=[{'id': 'period', 'numbers': [dict(statement='请求起始日期',
        value=original, unit='', role='time_identity')]}])
    audit = FactAudit(reviews=[{'id': 'period', 'claims': [dict(id='request', statement='实验请求的起始日期',
        kind='observation', refs=[note.id if unrelated_receipt else start.id,
            next(r['id'] for r in catalog.receipts if r['tool'] == 'get_bars') if unrelated_receipt else start.receipt_id], verdict='supported', reason='')],
        'number_checks': [dict(number_id=assertion_id('period', 0),
            binding=dict(type='fact', ref=start.id, field='value'))]}])
    findings = audit_findings(audit, [{'id': 'period', 'text': '实验请求的起始日期'}], catalog, extracted)
    assert (not findings) is (not wrong_date and not unrelated_receipt)
    if unrelated_receipt:
        assert findings[0].code == 'factual_audit_unavailable'


@pytest.mark.parametrize('change', [None, 'study', 'checksum', 'owner', 'completed_audit'])
def test_recovery_uses_only_an_owned_unchanged_completed_extraction(study_scene, change):
    from trade_compass_agent.bots.models import Action
    from trade_compass_agent.bots.publication import completed_extraction
    from trade_compass_agent.bots.store import BotError
    from trade_compass_agent.runtime.bot_report_publication import persist_publication
    service, bot, claim, _ = study_scene
    action = Action.model_validate(service.execution_checkpoint(claim)['action'])
    source = service.read_source(bot['id'], action.study.claims[0].source_id)
    evidence = [('bot_read_source', json.dumps(source, ensure_ascii=False))]
    document = study_document(action.study, evidence, 'original-scope')
    def model(system, user):
        payload = json.loads(user)
        if 'audit_items' in payload:
            raise ValueError('simulated interrupted audit')
        return report_reply([ChatMessage(role='system', content=system), ChatMessage(role='user', content=user)]).content
    pub = publish_report(task='task', draft='draft', tool_results=evidence, prepared_document=document,
                         run_scope='original-scope', run_id=claim['run_id'], call=model)
    assert pub.artifact['factual_extraction'] and pub.artifact['factual_audit'] is None
    if change == 'owner':
        pub.artifact['run_id'] = 'another-run'
    if change == 'completed_audit':
        pub.artifact['factual_audit'] = {'reviews': []}
    ref = persist_publication(service.data_dir, pub)
    action.text = pub.text
    service.finish(claim, action, degraded=True, verification={**pub.verification, **ref})
    before = service.snapshot(bot['id'])
    if change == 'study':
        action.study.title = '新的研究含义'
    if change == 'checksum':
        path = service.data_dir / 'report_artifacts' / (ref['artifact_id'] + '.json')
        path.write_text(path.read_text() + ' ')
    if change in {'checksum', 'owner'}:
        with pytest.raises(BotError):
            completed_extraction(service, claim, action.study, evidence, 'task', 'draft')
    else:
        result = completed_extraction(service, claim, action.study, evidence, 'task', 'draft')
        if change:
            assert result is None
        else:
            recovered, state = result
            assert recovered == document and state['scope'] == 'original-scope'
            assert state['calls_used'] == 1 and list(state['records']) == ['extraction']
    assert service.snapshot(bot['id']) == before


def test_invalid_quote_returns_to_worker_without_filing_a_study(tmp_path):
    from uuid import uuid4
    from trade_compass_agent.bots.context import BotRuntimeContext
    from trade_compass_agent.bots.models import Action, MessageInput
    from trade_compass_agent.bots.runtime import build_prompt
    from trade_compass_agent.bots.store import BotService

    service = BotService(tmp_path / "data", tmp_path / "memory")
    bot = service.ensure_primary_bot()
    sent = service.send(bot, MessageInput(request_id=uuid4().hex, content="核对笔记：尚待验证。"))
    service.finish(service.claim("coordinate"), Action(kind="start_work", title="笔记", objective="核对"))
    claim = service.claim("work")
    ctx = BotRuntimeContext(service, claim)
    item = dict(id="c", statement="待验证", source_id=sent["source_ids"][0], quote="不存在的引文",
                testability="source_check", assessment="insufficient", reason="缺少数据")
    action = dict(kind="finish_work", text="证据不足", study=dict(title="笔记", claims=[item]))
    raw = ctx.execute("bot_decide", action, None)
    assert json.loads(raw)["code"] == "invalid_evidence" and ctx.action is None
    service.checkpoint(claim, [("bot_decide", raw)])
    service = BotService(tmp_path / "data", tmp_path / "memory")
    claim = service.claim("work")
    ctx = BotRuntimeContext(service, claim)
    assert "invalid_evidence" in build_prompt(ctx, service.execution_checkpoint(claim))
    assert not service.snapshot(bot)["artifacts"]
    item["quote"] = "尚待验证。"
    assert json.loads(ctx.execute("bot_decide", action, None))["state"] == "proposed"
