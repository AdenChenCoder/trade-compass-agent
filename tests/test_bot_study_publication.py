"""The study being displayed is the study that receives independent review."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from trade_compass_agent.bots.models import StudyDocument
from trade_compass_agent.bots.publication import study_document
from trade_compass_agent.runtime.bot_report_publication import publish_report
from bot_contract_helpers import report_reply
from trade_compass_agent.llm.providers import ChatMessage


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.setattr('trade_compass_agent.llm.providers.create_chat_client',
                        lambda *a, **k: pytest.fail('Unit tests must not invoke a model'))


@pytest.fixture
def scene():
    source = {'id': 'source', 'name': '笔记', 'content': '突破之后可能上涨。'}
    study = StudyDocument(title='突破观点研究', claims=[dict(id='claim', statement='突破之后可能上涨。',
        source_id='source', quote=source['content'], reason='缺少实际事件证据，结论为证据不足。',
        assessment='insufficient', testability='needs_definition',
        conditions=['条件假设：趋势持续时继续观察。'], risks=['风险：趋势可能反转。'])],
        assumptions=['暂不推断因果关系。'], limitations=['没有可供验证的历史样本。'])
    return study, [('bot_read_source', json.dumps(source, ensure_ascii=False))]


def run(scene, *, prepared=True, reject=None):
    study, evidence = scene
    calls = []
    def model(system, user):
        payload = json.loads(user)
        calls.append(payload)
        if 'schema' in payload:
            return '{"schema_version":1,"items":[]}'  # Actual captured failure.
        if 'coverage_schema' in payload:
            # This task evaluates a note's evidence boundary; it does not ask
            # the Bot to retrieve missing historical data.
            return '{"missing":[]}'
        if 'audit_items' in payload and reject:
            return json.dumps({'reviews': [{'id': row['id'], 'claims': [dict(statement=row['text'],
                kind='observation', refs=[], verdict='unsubstantiated', reason='没有实际证据支持该断言')]
                if reject in row.get('text', '') else [], 'number_checks': []} for row in payload['audit_items']]})
        response = report_reply([ChatMessage(role='system', content=system), ChatMessage(role='user', content=user)])
        assert response is not None
        return response.content
    document = study_document(study, evidence, 'scope')
    publication = publish_report(task='提炼笔记观点、条件与风险，说明证据边界', draft=study.model_dump_json(),
        tool_results=evidence, run_scope='scope', run_id='run', call=model,
        **({'prepared_document': document} if prepared else {}))
    return publication, calls, document


def test_captured_empty_composer_cannot_erase_a_structured_study(scene):
    old, old_calls, _ = run(scene, prepared=False)
    assert len([p for p in old_calls if 'schema' in p]) == 2
    assert any(f['code'] == 'empty_report' for f in old.verification['findings'])
    publication, calls, document = run(scene)
    assert not any('schema' in payload for payload in calls)
    assert publication.verification['status'] == 'complete'
    assert publication.artifact['document_origin'] == 'structured'
    assert publication.artifact['document'] == document.model_dump()
    audited = next(payload['audit_items'] for payload in calls if 'audit_items' in payload)
    assert {item['id'] for item in audited} == {item.id for item in document.items}
    text = '\n'.join(item['text'] for item in audited)
    study = scene[0]
    for value in [study.title, study.claims[0].statement, study.claims[0].reason,
                  *study.claims[0].conditions, *study.claims[0].risks, *study.assumptions, *study.limitations]:
        assert value in text
    assert study.claims[0].reason in publication.text


@pytest.mark.parametrize('field', ['reason', 'conditions', 'risks', 'limitations'])
def test_a_rejected_visible_study_field_cannot_be_lost_to_make_completion_green(scene, field):
    study, evidence = scene
    study = deepcopy(study)
    if field in {'reason', 'conditions', 'risks'}:
        if field == 'reason':
            study.claims[0].reason = '未经证实的断言。'
        else:
            setattr(study.claims[0], field, ['未经证实的断言。'])
    else:
        study.limitations = ['未经证实的断言。']
    publication, _, _ = run((study, evidence), reject='未经证实')
    assert publication.verification['status'] == 'incomplete'
    assert any(f['code'] == 'study_content_unavailable' for f in publication.verification['findings'])
    assert '未经证实的断言。' not in publication.text
    assert '未经证实的断言。' in json.dumps(publication.artifact['document'], ensure_ascii=False)
    assert publication.verification['rejected_items']


def test_real_experiment_facts_and_entire_study_are_projected_without_mutating_receipts():
    fixture = json.loads((Path(__file__).parent / 'fixtures/bot_report_precision.json').read_text())
    evidence = fixture['tool_results']
    source = json.loads(next(raw for name, raw in evidence if name == 'bot_read_source'))
    experiment = json.loads(next(raw for name, raw in evidence if name == 'bot_run_experiment'))
    original = deepcopy(evidence)
    study = StudyDocument(title='事件统计', claims=[dict(id=experiment['claim_id'], statement='价格突破后通常上涨。',
        source_id=source['id'], quote=source['content'], reason='示例数据没有触发事件，不能支持投资判断。',
        assessment='insufficient', testability='quantifiable', experiment_ids=[experiment['experiment_id']])])
    document = study_document(study, evidence, 'scope')
    assert document.items and all(item.refs for item in document.items)
    assert evidence == original


def test_projection_covers_multiple_sources_with_identical_original_text(scene):
    study, evidence = scene
    other = deepcopy(study.claims[0])
    other.id = 'other'
    other.source_id = 'other'
    study.claims.append(other)
    evidence.append(('bot_read_source', json.dumps({'id': 'other', 'content': '突破之后可能上涨。'})))
    assert len(study_document(study, evidence, 'scope').items) > 5
