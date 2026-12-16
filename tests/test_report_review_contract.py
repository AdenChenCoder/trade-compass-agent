"""Review coverage declares all rows; Bot publication owns its subsequent write."""
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

import jsonschema
from pydantic import ValidationError
import pytest

from trade_compass_agent.runtime.report_audit import ClaimExtraction, FactAudit, item_coverage_schema
from trade_compass_agent.runtime.report_coverage import PublicationDestination


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('Review contract regressions must not invoke a model')
    monkeypatch.setattr('trade_compass_agent.llm.providers.create_chat_client', denied)


def capture(name):
    return json.loads((Path(__file__).parent / 'fixtures' / name).read_text())


@pytest.mark.parametrize('model,field,row_field', [(FactAudit, 'reviews', 'claims'),
                                                 (ClaimExtraction, 'rows', 'numbers')])
@pytest.mark.parametrize('count', [0, 1, 5, 121])
def test_schema_binds_each_requested_row_in_any_order(model, field, row_field, count):
    items = [{'id': f'item-{i}'} for i in range(count)]
    schema = item_coverage_schema(model, field, items)
    jsonschema.Draft202012Validator.check_schema(schema)
    valid = {field: [{'id': item['id'], row_field: []} for item in reversed(items)]}
    jsonschema.validate(valid, schema)
    if count:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({field: []}, schema)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({field: valid[field][1:]}, schema)
        wrong = deepcopy(valid)
        wrong[field][0]['id'] = 'other-item'
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(wrong, schema)
        if count > 1:
            duplicate = deepcopy(valid)
            duplicate[field][0]['id'] = duplicate[field][1]['id']
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(duplicate, schema)


def test_captured_empty_audit_is_excluded_by_declared_contract_without_retry_or_filling_rows():
    failed = capture('bot_review_coverage.json')
    # The original schema declared this empty result valid even for five inputs.
    jsonschema.validate(failed['audit'], FactAudit.model_json_schema())
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(failed['audit'], item_coverage_schema(FactAudit, 'reviews', failed['audit_items']))
    # Old extraction records remain readable; new producers declare the
    # value/comparison form instead of writing a legacy flat predicate.
    assert ClaimExtraction.model_validate(failed['extraction']).model_dump() == failed['extraction']
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(failed['extraction'], item_coverage_schema(ClaimExtraction, 'rows', failed['audit_items']))
    # A captured legacy review remains readable without losing source checks;
    # its index bindings are not part of the current declared request protocol.
    accepted = capture('bot_report_precision.json')
    schema = item_coverage_schema(FactAudit, 'reviews', accepted['audit_items'])
    for rows in (accepted['audit']['reviews'], list(reversed(accepted['audit']['reviews']))):
        parsed = FactAudit.model_validate({'reviews': rows})
        assert {row.id for row in parsed.reviews} == {item['id'] for item in accepted['audit_items']}
        for original, row in zip(rows, parsed.reviews, strict=True):
            assert len(row.claims) == len(original['claims'])
            assert [check.ref for check in row.number_checks] == [check['ref'] for check in original['number_checks']]
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({'reviews': rows}, schema)
    assert 'minItems' not in FactAudit.model_json_schema()['properties']['reviews']


def test_duplicate_input_ids_are_rejected():
    with pytest.raises(ValueError, match='unique'):
        item_coverage_schema(FactAudit, 'reviews', [{'id': 'same'}, {'id': 'same'}])
    with pytest.raises(ValueError, match='too many'):
        item_coverage_schema(FactAudit, 'reviews', [{'id': str(i)} for i in range(122)])


@pytest.mark.parametrize('values', [{'bot_id': '', 'work_id': 'w'},
    {'bot_id': 'b', 'work_id': 'w', 'state': 'completed'},
    {'bot_id': 'b', 'work_id': 'w', 'kind': 'external_send'}])
def test_publication_plan_cannot_claim_success_or_arbitrary_effects(values):
    with pytest.raises(ValidationError):
        PublicationDestination(**values)


@pytest.fixture
def study_scene(tmp_path):
    from trade_compass_agent.bots.models import Action, CreateBot, MessageInput, StudyDocument
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.config import AppConfig
    service = BotService(tmp_path / 'data', tmp_path / 'memory')
    bot = service.create(CreateBot(request_id=uuid4().hex, name='研究员', instructions='研究原始笔记'))
    quote = '这个观点需要后续资料验证。'
    sent = service.send(bot['id'], MessageInput(request_id=uuid4().hex, content='评议笔记并保存研究成果：' + quote))
    service.finish(service.claim('coordinate'), Action(kind='start_work', title='评议', objective='评议原始笔记', text='收到'))
    worker = service.claim('work')
    study = StudyDocument(title='笔记评议', claims=[dict(id='claim', statement=quote,
        source_id=sent['source_ids'][0], quote=quote, testability='source_check', assessment='insufficient', reason='没有独立证据')])
    service.checkpoint(worker, [], Action(kind='finish_work', text='证据不足，需继续观察。', study=study))
    resumed = service.claim('work')
    return service, bot, resumed, AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir)


@pytest.mark.parametrize('failure', [None, 'report_write', 'study_write'])
def test_bot_study_commits_verified_report_reference_or_preserves_failure(study_scene, monkeypatch, failure):
    from trade_compass_agent.bots.runtime import BotExecutor
    from trade_compass_agent.bots.store import BotService
    from trade_compass_agent.runtime.bot_report_publication import publish_report as real_publish
    import trade_compass_agent.runtime.bot_report_publication as publication_module
    from bot_contract_helpers import report_reply
    from trade_compass_agent.llm.providers import ChatMessage
    service, bot, claim, config = study_scene
    observed = []
    def model(system, user):
        payload = json.loads(user)
        if 'coverage_schema' in payload:
            destination = payload['publication_destination']
            assert destination == PublicationDestination(bot_id=bot['id'], work_id=claim['work']['id']).model_dump()
            # The runtime has not yet persisted this report at review time.
            assert not (service.data_dir / 'report_artifacts').exists()
        response = report_reply([ChatMessage(role='system', content=system), ChatMessage(role='user', content=user)])
        assert response is not None
        return response.content
    def simulated_publication(**kwargs):
        observed.append(kwargs['publication_destination'])
        return real_publish(**{**kwargs, 'call': model})
    monkeypatch.setattr(publication_module, 'publish_report', simulated_publication)
    monkeypatch.setattr('trade_compass_agent.llm.providers.create_chat_client', lambda _: object())
    monkeypatch.setattr('trade_compass_agent.bots.runtime.AgentLoop.from_config',
                        lambda *a, **k: pytest.fail('Review checkpoint must not restart research'))
    def fail(*args, **kwargs):
        raise OSError('simulated write failure')
    if failure == 'report_write':
        monkeypatch.setattr(publication_module, 'persist_publication', fail)
    if failure == 'study_write':
        monkeypatch.setattr('trade_compass_agent.bots.store.atomic_write', fail)
    for _ in range(4):
        BotExecutor(config, service).execute(claim)
        service = BotService(service.data_dir, service.memory_dir)
        view = service.snapshot(bot['id'])
        current = next(r for r in view['runs'] if r['run_id'] == claim['run_id'])
        if current['status'] != 'completed' or view['work'][0]['state'] != 'queued':
            break
        claim = service.claim('work')
        assert claim is not None
    assert len(observed) == 4
    assert len(view['work']) == 1
    if failure:
        assert view['work'][0]['state'] != 'completed' and not view['artifacts']
        assert len(view['messages']) == 3 and '未完成' in view['messages'][-1]['content']
        assert not view['messages'][-1]['metadata'].get('artifact_id')
        assert next(r for r in view['runs'] if r['run_id'] == claim['run_id'])['status'] == 'failed'
    else:
        assert view['work'][0]['state'] == 'completed' and len(view['artifacts']) == 1
        artifact = service.read_artifact(bot['id'], view['artifacts'][0]['id'])['content']
        reference = artifact['verification']['artifact_id']
        saved = json.loads((service.data_dir / 'report_artifacts' / (reference + '.json')).read_text())
        assert saved['run_id'] == claim['run_id'] and artifact['verification']['run_id'] == claim['run_id']
        assert view['messages'][-1]['metadata']['artifact_id'] == view['artifacts'][0]['id']


@pytest.mark.parametrize("defect,expected", [
    (None, None), ("changed_count", "factual_audit_rejected"), ("wrong_unit", "factual_audit_rejected"),
    ("swapped_id", "factual_audit_unavailable"), ("missing", "factual_audit_rejected"),
    ("denied", "factual_audit_rejected"),
])
def test_single_delegated_audit_checks_original_number_identity_and_evidence(defect, expected):
    from trade_compass_agent.runtime.bot_report_contract import EvidenceCatalog
    from trade_compass_agent.runtime.bot_report_publication import _recover_delegated_audit
    from trade_compass_agent.runtime.report_audit import AUDIT_PROMPT, audit_findings

    results = capture("bot_report_precision.json")["tool_results"]
    if defect == "changed_count":
        for entry in results:
            if entry[0] == "bot_run_experiment":
                data = json.loads(entry[1])
                data["coverage"]["bar_count"] = 47
                entry[1] = json.dumps(data)
    catalog = EvidenceCatalog.build(results, run_scope="delegated")
    fact = next(f for f in catalog.facts.values() if f.pointer == "/coverage/bar_count")
    text = "实际覆盖 46 个样本。假如增加 20%，再评估代表性。"
    items = [{"id": "coverage", "text": text}]
    claims = ClaimExtraction(rows=[dict(id="coverage", numbers=[
        dict(statement=text, value=46, unit="元" if defect == "wrong_unit" else "", role="evidence_coverage"),
        dict(statement=text, value=20, unit="%"),
    ])])
    phases = []

    def review(prompt, raw):
        payload = json.loads(raw)
        assert payload["extracted_numbers"] == claims.for_audit()
        phase = payload["audit_step"]
        phases.append(phase)
        if phase == "inventory":
            return json.dumps({"assertions": ["实际覆盖 46 个样本。"]})
        if phase == "assertion":
            return json.dumps({**payload["selected_assertion"], "kind": "observation",
                               "verdict": "contradicted" if defect == "denied" else "supported",
                               "refs": [fact.id], "reason": "记录相互冲突" if defect == "denied" else ""})
        number_id = payload["selected_number"]["number_id"]
        if number_id == "coverage/number/0":
            binding = (dict(type="unavailable", reason="缺少样本记录") if defect == "missing"
                       else dict(type="fact", ref=fact.id, field="value"))
        else:
            binding = dict(type="not_asserted", reason="条件假设。")
            if defect == "swapped_id":
                number_id = "coverage/number/0"
        return json.dumps({"number_id": number_id, "binding": binding})

    result = _recover_delegated_audit({"audit_items": items, "receipts": catalog.receipts}, claims,
                                      AUDIT_PROMPT, review, lambda: None, [])
    assert phases == ["inventory", "assertion", "number_bindings", "number_bindings"]
    findings = audit_findings(result, items, catalog, claims)
    assert [finding.code for finding in findings] == ([expected] if expected else [])


def test_interrupted_item_shares_split_budget_and_parent_cancellation():
    from trade_compass_agent.llm.providers import LLMExecutionCancelled
    from trade_compass_agent.runtime.bot_report_publication import _recover_delegated_audit
    from trade_compass_agent.runtime.exceptions import LLMIncompleteResponseError
    from trade_compass_agent.runtime.report_audit import UnavailableAuditRow

    items = [{"id": item, "text": item} for item in ("a", "b", "c")]
    extraction = ClaimExtraction(rows=[{"id": item["id"], "numbers": []} for item in items])
    calls = []

    def model(prompt, raw):
        payload = json.loads(raw)
        step = payload.get("audit_step")
        calls.append(step)
        if step == "inventory":
            return '{"assertions":["a"]}'
        if step == "assertion":
            return json.dumps({**payload["selected_assertion"], "kind": "analysis",
                               "refs": [], "verdict": "supported", "reason": ""})
        raise LLMIncompleteResponseError("审阅输出中断")

    result = _recover_delegated_audit({"audit_items": items}, extraction, "", model, lambda: None, [])
    assert calls == [None] * 4 + ["inventory", "assertion"]
    assert [r.id for r in result.reviews if isinstance(r, UnavailableAuditRow)] == ["b", "c"]

    calls.clear()

    def cancel():
        if "inventory" in calls:
            raise LLMExecutionCancelled()

    with pytest.raises(LLMExecutionCancelled):
        _recover_delegated_audit({"audit_items": items}, extraction, "", model, cancel, [])
    assert calls == [None] * 4 + ["inventory"]
