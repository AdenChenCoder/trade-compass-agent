import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from trade_compass_agent.bots.context import BotCheckpoint, BotRuntimeContext
from trade_compass_agent.bots.models import Action, ControlInput, CreateBot, MessageInput, ResolveInput, SourceInput
from trade_compass_agent.bots.runtime import BotExecutor, build_prompt, work_requirements
from trade_compass_agent.bots.store import BotError, BotService
from trade_compass_agent.config import AppConfig


def key():
    return uuid4().hex


@pytest.fixture
def scene(tmp_path):
    service = BotService(tmp_path / 'data', tmp_path / 'memory')
    bot = service.create(CreateBot(request_id=key(), name='研究员', instructions='研究用户笔记'))
    sent = service.send(bot['id'], MessageInput(request_id=key(), content='帮我验证这份笔记。',
        sources=[SourceInput(name='想法.md', content='放量突破以后容易继续上涨。')]))
    service.finish(service.claim('coordinate'), Action(kind='start_work', title='研究',
        objective='模型自拟：使用000001、前20日均量的1.5倍、持有5日并覆盖全市场'))
    claim = service.claim('work')
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir, data_provider='sample')
    request = dict(claim_id='c1', source_id=sent['source_ids'][1], method='event_statistics',
        symbol='000001', start_date='2024-01-01', end_date='2025-01-01',
        condition='volume_above_average', window=20, ratio=1.5, horizon=5)
    return service, bot, claim, config, request


def mock_review(monkeypatch, response, observed=None):
    def stream(messages, **kwargs):
        from trade_compass_agent.bots.definition import DefinitionReview
        from trade_compass_agent.bots.store import encode
        assert encode(DefinitionReview.model_json_schema()) in messages[0].content
        if observed is not None:
            observed.append(json.loads(messages[1].content))
        return SimpleNamespace(content=json.dumps(response, ensure_ascii=False))
    monkeypatch.setattr('trade_compass_agent.llm.providers.create_chat_client',
        lambda config: SimpleNamespace(stream_complete=stream))


def review_proposal(context, request, stack):
    context.execute('bot_run_experiment', request, stack)
    intent, context.pending_experiment = context.pending_experiment, None
    return context.execute_pending_experiment(intent, stack)


def save_proposal(monkeypatch, service, claim, config, request):
    def factory(scoped, **kwargs):
        context = kwargs['bot_context']
        assert scoped.llm.timeout == scoped.llm.agent_timeout == 900
        def run(*args, **kwargs):
            context.guard('bot_run_experiment', request)
            receipt = context.execute('bot_run_experiment', json.dumps(request), None)
            assert json.loads(receipt)['state'] == 'awaiting_definition'
            raise BotCheckpoint([('bot_run_experiment', receipt)])
        return SimpleNamespace(run_turn=run)
    monkeypatch.setattr('trade_compass_agent.bots.runtime.AgentLoop.from_config', factory)
    BotExecutor(config, service).execute(claim)
    reopened = BotService(service.data_dir, service.memory_dir)
    resumed = reopened.claim('work')
    assert resumed and resumed['work']['id'] == claim['work']['id']
    checkpoint = reopened.execution_checkpoint(resumed)
    assert checkpoint['stage'] == 'definition'
    assert checkpoint['experiment']['request']['symbol'] == request['symbol']
    assert resumed['deadline'] > claim['deadline']
    return reopened, resumed


def test_original_request_and_user_steering_survive_restart_without_plan(scene):
    service, bot, claim, config, request = scene
    service.send(bot['id'], MessageInput(request_id=key(), content='另外问一下市盈率是什么意思'))
    service.send(bot['id'], MessageInput(request_id=key(), content='仅600000，前5日最高价，观察2日',
        sources=[SourceInput(name='补充.md', content='历史区间2024-01-01至2025-01-01')],
        work_id=claim['work']['id'], expected_work_revision=1))
    reopened = BotService(service.data_dir, service.memory_dir)
    reopened.fail(claim, '原执行收到要求变更', cancelled=True)
    resumed = reopened.claim('work')
    context = BotRuntimeContext(reopened, resumed)
    requirements = work_requirements(context)
    assert [i['content'] for i in requirements['instructions']] == ['帮我验证这份笔记。', '仅600000，前5日最高价，观察2日']
    assert any(s['content'].startswith('历史区间') for s in requirements['sources'])
    assert '000001' not in json.dumps(requirements, ensure_ascii=False)
    assert '000001' not in build_prompt(context)
    assert reopened.get(bot['id'])['main_session_id'] == bot['main_session_id']
    assert service.snapshot(bot['id'])['work'][0]['objective'].startswith('帮我验证这份笔记。')
    with service.connect() as db:
        plan = json.loads(db.execute("SELECT payload FROM bot_events WHERE kind='work_plan'").fetchone()[0])
    assert plan['plan'].startswith('模型自拟')


def test_coordinator_steering_links_raw_message_and_does_not_apply_twice(scene):
    service, bot, claim, config, request = scene
    service.send(bot['id'], MessageInput(request_id=key(), content='把「研究」那项改为600000，保留其他要求'))
    service.finish(service.claim('coordinate'), Action(kind='revise_work', work_id=claim['work']['id'],
        work_reference={'quote': '研究', 'revision': 1}, objective='模型擅自增加60日窗口', text='已收到'))
    work = service.snapshot(bot['id'])['work'][0]
    assert work['revision'] == 2 and '60日窗口' not in work['objective']
    assert service.work_input(bot['id'], work['id'])['instructions'][-1]['content'] == '把「研究」那项改为600000，保留其他要求'
    service.send(bot['id'], MessageInput(request_id=key(), content='历史区间改为2023至2024年',
        work_id=work['id'], expected_work_revision=2))
    service.finish(service.claim('coordinate'), Action(kind='revise_work', work_id=work['id'], objective='重复补充'))
    assert service.snapshot(bot['id'])['work'][0]['revision'] == 3


def test_missing_definition_stops_before_experiment_and_publishes_durable_question(scene, monkeypatch):
    service, bot, claim, config, request = scene
    observed = []
    question = '请确定股票范围、历史区间，以及放量突破和继续上涨的定义，这些选择会改变验证结果。'
    mock_review(monkeypatch, dict(ready=False, reason='原文未定义条件', question=question), observed)
    monkeypatch.setattr('trade_compass_agent.bots.context.run_experiment', lambda *a: pytest.fail('Unconfirmed experiment reached executor'))
    reopened, resumed = save_proposal(monkeypatch, service, claim, config, request)
    assert not observed and not reopened.snapshot(bot['id'])['attentions']
    monkeypatch.setattr('trade_compass_agent.bots.runtime.AgentLoop.from_config', lambda *a, **kw: pytest.fail('Definition review rebuilt the actor'))
    BotExecutor(config, reopened).execute(resumed)
    view = BotService(service.data_dir, service.memory_dir).snapshot(bot['id'])
    assert view['work'][0]['state'] == 'waiting_input'
    assert view['attentions'][0]['question'] == question and not view['artifacts']
    assert view['messages'][-1]['content'] == question
    assert '模型自拟' not in json.dumps(observed, ensure_ascii=False)
    assert observed[0]['bot_instructions'] == bot['spec']['instructions']
    with service.connect() as db:
        assert db.execute("SELECT count(*) FROM bot_operations WHERE tool='bot_run_experiment'").fetchone()[0] == 0
    answer = ResolveInput(request_id=key(), expected_revision=1, answer='仅600000，2024至2025年，前5日最高价，观察2日')
    service.resolve(bot['id'], view['attentions'][0]['id'], answer)
    service.resolve(bot['id'], view['attentions'][0]['id'], answer)
    resumed = service.claim('work')
    assert resumed['work']['id'] == claim['work']['id'] and resumed['work']['revision'] == 2
    assert service.work_input(bot['id'], resumed['work']['id'])['instructions'][-1]['content'] == answer.answer
    assert any(s['content'] == answer.answer for s in work_requirements(BotRuntimeContext(service, resumed))['sources'])


def test_defined_experiment_reaches_executor_after_review(scene, monkeypatch):
    service, bot, claim, config, request = scene
    service.send(bot['id'], MessageInput(request_id=key(), work_id=claim['work']['id'], expected_work_revision=1,
        content='仅测试000001在2024-01-01至2025-01-01期间，量能超过前20日均量1.5倍后，下一日开盘至其后5日收盘的毛收益。暂不测试价格突破。'))
    service.fail(claim, '用户已明确实验定义', cancelled=True)
    claim = service.claim('work')
    # The reviewer is explicitly simulated; real-model acceptance covers semantics.
    mock_review(monkeypatch, dict(ready=True, reason='实验与明确给出的定义相符'))
    calls = []
    def execute(stack, spec, root):
        calls.append(spec.model_dump(mode='json'))
        return {'is_sample': True, 'claim_id': spec.claim_id, 'source_id': spec.source_id, 'events': {'count': 0}}
    monkeypatch.setattr('trade_compass_agent.bots.context.run_experiment', execute)
    response = json.loads(review_proposal(BotRuntimeContext(service, claim), request, SimpleNamespace(config=config)))
    assert len(calls) == 1 and calls[0]['symbol'] == request['symbol']
    with service.connect() as db:
        row = db.execute('SELECT state,receipt FROM bot_operations WHERE id=?', (response['experiment_id'],)).fetchone()
    assert row['state'] == 'completed' and json.loads(row['receipt'])['is_sample']


def test_saved_proposal_computes_in_own_batch_and_recovers_committed_receipt(scene, monkeypatch):
    from trade_compass_agent.bots.definition import DefinitionReview
    service, bot, claim, config, request = scene
    reviews, computations = [], []
    def review(scoped, *args, **kwargs):
        reviews.append(scoped.llm.agent_timeout)
        return DefinitionReview(ready=True, reason='测试显式模拟定义审阅')
    def compute(stack, spec, root):
        computations.append(spec.symbol)
        return {'parameters': spec.effective_parameters(), 'is_sample': True,
                'claim_id': spec.claim_id, 'source_id': spec.source_id, 'dataset': ['saved']}
    monkeypatch.setattr('trade_compass_agent.bots.definition.review_definition', review)
    monkeypatch.setattr('trade_compass_agent.bots.context.run_experiment', compute)
    reopened, resumed = save_proposal(monkeypatch, service, claim, config, request)
    assert reviews == computations == []
    original = reopened.execution_checkpoint(resumed)
    monkeypatch.setattr('trade_compass_agent.bots.runtime.AgentLoop.from_config', lambda *a, **kw: pytest.fail('Actor reran during definition'))
    # Simulate failure after the durable calculation receipt, before next checkpoint.
    monkeypatch.setattr(reopened, 'checkpoint', lambda *a, **kw: (_ for _ in ()).throw(OSError('ack lost')))
    BotExecutor(config, reopened).execute(resumed)
    assert reviews == [900] and computations == [request['symbol']]
    with service.connect(write=True) as db:
        row = db.execute("SELECT state,receipt FROM bot_operations WHERE tool='bot_run_experiment'").fetchone()
        assert row['state'] == 'completed' and json.loads(row['receipt'])['dataset'] == ['saved']
        # Simulated passage of the normal persisted retry cooldown.
        db.execute("UPDATE bot_runs SET retry_after='2000-01-01T00:00:00+00:00' WHERE run_id=?", (resumed['run_id'],))
    recovered = BotService(service.data_dir, service.memory_dir)
    next_claim = recovered.claim('work')
    assert recovered.execution_checkpoint(next_claim) == original
    BotExecutor(config, recovered).execute(next_claim)
    assert reviews == [900] and computations == [request['symbol']]
    view = recovered.snapshot(bot['id'])
    assert view['work'][0]['state'] == 'queued' and view['work'][0]['continuation_count'] == 2
    assert not view['artifacts'] and all('saved' != m['content'] for m in view['messages'])
    continued = recovered.claim('work')
    checkpoint = recovered.execution_checkpoint(continued)
    assert checkpoint['stage'] == 'tools' and len(checkpoint['evidence']) == 1
    result = json.loads(checkpoint['evidence'][0][1])
    assert result['experiment_id'] and 'dataset' not in result and 'state' not in result
    assert result['intent_id'] == original['experiment']['id']
    with service.connect() as db:
        assert db.execute("SELECT count(*) FROM bot_operations WHERE tool='bot_run_experiment'").fetchone()[0] == 1


def test_pending_proposal_fences_decisions_and_parent_cancellation(scene, monkeypatch):
    import time
    from trade_compass_agent.llm.providers import llm_request_deadline
    service, bot, claim, config, request = scene
    context = BotRuntimeContext(service, claim)
    context.execute('bot_run_experiment', request, None)
    for name in ('bot_run_experiment', 'bot_decide'):
        with pytest.raises(BotError, match='定义正在核对'):
            context.guard(name, {})
        with pytest.raises(BotError, match='定义正在核对'):
            context.execute(name, {}, None)
    context.guard('bot_tool_info', {'name': 'get_bars'})  # Harmless discovery may finish this batch.
    intent = context.pending_experiment
    monkeypatch.setattr('trade_compass_agent.bots.definition.review_definition', lambda *a, **kw: pytest.fail('Parent deadline was lost'))
    with llm_request_deadline(time.monotonic() - 1), pytest.raises(TimeoutError):
        BotRuntimeContext(service, claim).execute_pending_experiment(intent, SimpleNamespace(config=config))
    with service.connect() as db:
        assert db.execute('SELECT count(*) FROM bot_operations').fetchone()[0] == 0


@pytest.mark.parametrize('adapter', ['api', 'native'])
def test_serialized_tool_proposal_reaches_durable_definition_stage(scene, monkeypatch, adapter):
    from trade_compass_agent.llm.native import NativeAgentClient
    from trade_compass_agent.llm.providers import ChatCompletion, ToolCall
    service, bot, claim, config, request = scene
    proposal = ToolCall(id='actual-proposal', name='bot_run_experiment', arguments=json.dumps(request))
    if adapter == 'native':
        # Simulated adapter object: no executable lookup, login or model call.
        client = object.__new__(NativeAgentClient)
        client.config, client.name = config, 'codex'
        def run(messages, *, execute_tool, **kwargs):
            receipt = json.loads(execute_tool(proposal))
            assert receipt['state'] == 'awaiting_definition'
            return ChatCompletion(content='', incomplete_reason='native_tool_budget')
        monkeypatch.setattr(client, 'run_agent', run)
    else:
        client = SimpleNamespace(stream_complete=lambda *a, **kw: ChatCompletion(content='', tool_calls=[proposal]))
    monkeypatch.setattr('trade_compass_agent.runtime.loop.create_chat_client', lambda *a: client)
    monkeypatch.setattr('trade_compass_agent.bots.definition.review_definition', lambda *a, **kw: pytest.fail('Review ran in actor batch'))
    monkeypatch.setattr('trade_compass_agent.bots.context.run_experiment', lambda *a: pytest.fail('Calculation ran in actor batch'))
    BotExecutor(config, service).execute(claim)
    reopened = BotService(service.data_dir, service.memory_dir)
    view = reopened.snapshot(bot['id'])
    assert view['work'][0]['state'] == 'queued' and not view['artifacts']
    resumed = reopened.claim('work')
    checkpoint = reopened.execution_checkpoint(resumed)
    assert checkpoint['stage'] == 'definition'
    transcript = reopened.sessions.load(claim['session_id'])
    assert any(m.role == 'tool' and json.loads(m.content).get('state') == 'awaiting_definition' for m in transcript.messages)
    assert any(m.tool_calls and m.tool_calls[0]['function']['name'] == proposal.name for m in transcript.messages)


@pytest.mark.parametrize('boundary', ['daily', 'continuation'])
def test_definition_batch_keeps_existing_admission_limits(tmp_path, monkeypatch, boundary):
    from trade_compass_agent.bots.models import Budget
    service = BotService(tmp_path / 'data', tmp_path / 'memory')
    budget = Budget(runs_per_day=2 if boundary == 'daily' else 24, continuation_limit=1)
    bot = service.create(CreateBot(request_id=key(), name='研究员', instructions='研究笔记', budget=budget))
    sent = service.send(bot['id'], MessageInput(request_id=key(), content='研究明确给出的量价定义'))
    service.finish(service.claim('coordinate'), Action(kind='start_work', title='研究', objective='研究'))
    claim = service.claim('work')
    config = AppConfig(data_dir=service.data_dir, memory_dir=service.memory_dir, data_provider='sample')
    request = dict(claim_id='c1', source_id=sent['source_ids'][0], method='event_statistics', symbol='600000',
                   start_date='2024-01-01', end_date='2025-01-01')
    if boundary == 'daily':
        context = BotRuntimeContext(service, claim)
        context.execute('bot_run_experiment', request, None)
        service.checkpoint(claim, [], experiment=context.pending_experiment)
        assert BotService(service.data_dir, service.memory_dir).claim('work') is None
        assert service.snapshot(bot['id'])['work'][0]['state'] == 'queued'
        return
    mock_review(monkeypatch, dict(ready=True, reason='测试显式模拟定义审阅'))
    monkeypatch.setattr('trade_compass_agent.bots.context.run_experiment', lambda *a: {'is_sample': True})
    reopened, resumed = save_proposal(monkeypatch, service, claim, config, request)
    BotExecutor(config, reopened).execute(resumed)
    view = reopened.snapshot(bot['id'])
    assert view['work'][0]['state'] == 'paused' and view['work'][0]['continuation_count'] == 2
    assert len(view['runs']) == 3 and reopened.claim('work') is None
    assert '连续执行上限' in view['messages'][-1]['content']


@pytest.mark.parametrize('review', [dict(ready='false', reason='不完整', question='请补充'), dict(ready=False, reason='不完整')])
def test_invalid_review_cannot_reach_experiment(scene, monkeypatch, review):
    service, bot, claim, config, request = scene
    mock_review(monkeypatch, review)
    monkeypatch.setattr('trade_compass_agent.bots.context.run_experiment', lambda *a: pytest.fail('Invalid review passed'))
    with pytest.raises(ValidationError):
        review_proposal(BotRuntimeContext(service, claim), request, SimpleNamespace(config=config))
    with service.connect() as db:
        row = db.execute('SELECT id,state FROM bot_operations').fetchone()
        assert row['state'] == 'failed'
    audit = BotService(service.data_dir, service.memory_dir).read_experiment(bot['id'], row['id'])['receipt']
    assert json.loads(audit['response_content']) == review
    assert audit['diagnostics']['cause'] == 'ValidationError' and audit['diagnostics']['issues']
    assert 'input' not in json.dumps(audit['diagnostics'])


def test_cancellation_during_definition_review_fences_experiment(scene, monkeypatch):
    service, bot, claim, config, request = scene
    def review(*args, **kwargs):
        service.control(bot['id'], ControlInput(request_id=key(), expected_revision=bot['revision'],
            action='stop_work', target_id=claim['work']['id']))
        return SimpleNamespace(ready=True)
    monkeypatch.setattr('trade_compass_agent.bots.definition.review_definition', review)
    with pytest.raises(BotError, match='要求已改变'):
        review_proposal(BotRuntimeContext(service, claim), request, SimpleNamespace(config=config))
    with service.connect() as db:
        rows = db.execute('SELECT tool,state,receipt FROM bot_operations').fetchall()
    assert len(rows) == 1 and rows[0]['tool'] == 'bot_review_experiment' and rows[0]['state'] == 'failed'
    assert json.loads(rows[0]['receipt'])['diagnostics']['cause'] == 'BotError'


@pytest.mark.parametrize('raw,cause', [
    ('private-response-is-not-json', 'JSONDecodeError'),
    ('{"ready":"false","reason":"private-response","question":"请补充"}', 'ValidationError'),
    ('{"ready":true,"reason":"有效","private-response":"secret"}', 'ValidationError'),
])
def test_invalid_saved_review_retains_private_response_and_actual_failure_stage(scene, monkeypatch, raw, cause):
    service, bot, claim, config, request = scene
    monkeypatch.setattr('trade_compass_agent.llm.providers.create_chat_client',
        lambda *a: SimpleNamespace(stream_complete=lambda *a, **kw: SimpleNamespace(content=raw)))
    monkeypatch.setattr('trade_compass_agent.bots.context.run_experiment', lambda *a: pytest.fail('Invalid review reached computation'))
    reopened, resumed = save_proposal(monkeypatch, service, claim, config, request)
    BotExecutor(config, reopened).execute(resumed)
    final = BotService(service.data_dir, service.memory_dir)
    with final.connect() as db:
        row = db.execute("SELECT id,state FROM bot_operations WHERE run_id=?", (resumed['run_id'],)).fetchone()
        checkpoint = json.loads(db.execute('SELECT checkpoint FROM bot_runs WHERE run_id=?', (resumed['run_id'],)).fetchone()[0])
        assert db.execute("SELECT count(*) FROM bot_operations WHERE tool='bot_run_experiment'").fetchone()[0] == 0
    assert row['state'] == 'failed' and checkpoint['stage'] == 'definition' and checkpoint['cause'] == cause
    audit = final.read_experiment(bot['id'], row['id'])['receipt']
    assert audit['response_content'] == raw and audit['diagnostics']['cause'] == cause
    assert 'private-response' not in json.dumps(audit['diagnostics'])
    assert audit['started_at'] <= audit['received_at'] <= audit['finished_at']
    view = final.snapshot(bot['id'])
    assert next(r for r in view['runs'] if r['run_id'] == resumed['run_id'])['status'] == 'failed'
    assert not view['artifacts'] and not view['attentions']
    assert 'private-response' not in json.dumps(view['messages'])
    other = final.create(CreateBot(request_id=key(), name='另一位', instructions='独立研究'))
    with pytest.raises(BotError, match='找不到'):
        final.read_experiment(other['id'], row['id'])


def test_review_response_survives_process_loss_and_restart_marks_audit_interrupted(scene, monkeypatch):
    service, bot, claim, config, request = scene
    raw = '{"ready":true,"reason":"received before process loss"}'
    def crash(*args, **kwargs):
        kwargs['on_response'](raw)
        raise SystemExit('Simulated process loss before validation')
    monkeypatch.setattr('trade_compass_agent.bots.definition.review_definition', crash)
    monkeypatch.setattr('trade_compass_agent.bots.context.run_experiment', lambda *a: pytest.fail('Unvalidated response reached computation'))
    reopened, resumed = save_proposal(monkeypatch, service, claim, config, request)
    with pytest.raises(SystemExit):
        BotExecutor(config, reopened).execute(resumed)
    with reopened.connect(write=True) as db:
        row = db.execute('SELECT id,state,receipt FROM bot_operations WHERE run_id=?', (resumed['run_id'],)).fetchone()
        assert row['state'] == 'running' and json.loads(row['receipt'])['response_content'] == raw
        db.execute("UPDATE bot_runs SET lease_until='2000-01-01T00:00:00+00:00' WHERE run_id=?", (resumed['run_id'],))
    final = BotService(service.data_dir, service.memory_dir)
    final.maintain(automatic=False)
    audit = final.read_experiment(bot['id'], row['id'])
    assert audit['state'] == 'failed' and audit['receipt']['response_content'] == raw
    assert audit['receipt']['diagnostics'] == {'cause': 'ExecutionInterrupted', 'run_status': 'timed_out', 'issues': []}
    assert 'ready' not in audit['receipt']  # Received text is not an approved judgment.
    with final.connect() as db:
        assert db.execute("SELECT count(*) FROM bot_operations WHERE tool='bot_run_experiment'").fetchone()[0] == 0


def test_answer_cannot_create_duplicate_work(scene):
    service, bot, claim, config, request = scene
    service.finish(claim, Action(kind='ask_user', question='确认窗口？', text='确认窗口？'))
    q = service.snapshot(bot['id'])['attentions'][0]
    service.resolve(bot['id'], q['id'], ResolveInput(request_id=key(), expected_revision=1, answer='20日'))
    coordinate = service.claim('coordinate')
    context = BotRuntimeContext(service, coordinate)
    action = Action(kind='start_work', title='重复工作', objective='又一份研究')
    with pytest.raises(BotError, match='已关联工作'):
        context.execute('bot_decide', action.model_dump(mode='json'), None)
    with pytest.raises(BotError, match='已关联工作'):
        service.finish(coordinate, action)
    service.finish(coordinate, Action(kind='reply', work_id=claim['work']['id'], text='已收到，会继续这项研究。'))
    view = service.snapshot(bot['id'])
    assert len(view['work']) == 1 and view['work'][0]['state'] == 'queued'


@pytest.mark.parametrize('method', ['event_statistics', 'trend_breakout'])
def test_review_and_persisted_result_share_only_executed_parameters(scene, monkeypatch, method):
    from dataclasses import replace
    from datetime import datetime, timedelta
    from trade_compass_agent.domain import Bar
    from trade_compass_agent.evaluation.research import ResearchStore
    from trade_compass_agent.runtime.market_stack import MarketStack

    service, bot, claim, config, request = scene
    observed = []
    mock_review(monkeypatch, dict(ready=True, reason='测试显式模拟语义审阅'), observed)
    request = {**request, 'method': method, 'limit': 60, 'window': 5, 'horizon': 2,
               'breakout': {'fast_window': 30, 'slow_window': 60, 'volume_ratio': 5}}
    bars = [Bar(symbol='000001', timestamp=datetime(2024, 1, 1) + timedelta(days=i),
                open=10+i/10, high=10.1+i/10, low=9.9+i/10, close=10.08+i/10, volume=10000+i*100)
            for i in range(60)]
    stack = MarketStack.from_config(replace(config, data_provider='sample'))
    stack = replace(stack, provider=SimpleNamespace(name='sample', get_bars=lambda *a, **kw: bars))
    strategies = []
    def replay(stack, replay_request):
        record = ResearchStore(stack.config.data_dir).get_strategy(replay_request.strategy_id, replay_request.version)
        strategies.append(record['definition']['parameters'])
        return {'metadata': {'is_sample': True}, 'result': {}}
    monkeypatch.setattr('trade_compass_agent.bots.experiments.run_strategy_research', replay)
    receipt = json.loads(review_proposal(BotRuntimeContext(service, claim), request, stack))
    parameters = receipt['parameters']
    assert observed[0]['proposed_experiment'] == parameters
    with service.connect() as db:
        review = json.loads(db.execute("SELECT receipt FROM bot_operations WHERE tool='bot_review_experiment'").fetchone()[0])
        saved = json.loads(db.execute('SELECT receipt FROM bot_operations WHERE id=?', (receipt['experiment_id'],)).fetchone()[0])
    assert review['parameters'] == saved['parameters'] == parameters
    if method == 'event_statistics':
        assert 'breakout' not in parameters and parameters['window'] == 5 and parameters['horizon'] == 2
        assert receipt['baseline']['count'] > 0
    else:
        assert all(key not in parameters for key in ('condition', 'window', 'ratio', 'horizon'))
        assert parameters['breakout'] == strategies[0]
        assert parameters['breakout']['volume_ratio'] == 5
