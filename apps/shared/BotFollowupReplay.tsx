import { useState } from 'react';
import { shanghaiTime, type BotRequest } from './bot-attention';
import { latestTimestampMs, sortByRecency } from './recency';

type Followup = {
  id: string;
  kind: string;
  state: string;
  parent_event_id?: string;
  scheduled_for?: string;
  actual_wake_at?: string;
  executions?: { run_id: string; started_at: string; market_phase: string }[];
  created_at: string;
};

const phases: Record<string, string> = {
  holiday_closed: '休市',
  pre_open: '开盘前',
  trading: '交易时段',
  midday_break: '午间休市',
  post_close: '收盘后',
};

export function BotFollowupReplay({ workId, request }: { workId: string; request: BotRequest }) {
  const [events, setEvents] = useState<Followup[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  async function load() {
    setLoading(true);
    setError('');
    try {
      const result = await request<{ causal_chain: Followup[] }>(`/why?work=${encodeURIComponent(workId)}`);
      setEvents(result.causal_chain);
    } catch (err) {
      setError(err instanceof Error ? err.message : '暂时无法读取跟进记录。');
    } finally {
      setLoading(false);
    }
  }

  const releases = new Map(events?.filter(event => event.kind === 'work_wakeup_released').map(event => [event.parent_event_id, event]));
  const attempts = events
    ? sortByRecency(
        events.filter(event => event.kind === 'work_wakeup' || event.kind === 'cascade_stopped'),
        event =>
          latestTimestampMs(
            releases.get(event.id)?.actual_wake_at,
            event.actual_wake_at,
            event.scheduled_for,
            event.created_at,
          ),
        { tieBreak: 'reverse-index' },
      )
    : undefined;

  return (
    <details
      className="bot-disclosure bot-followup-replay"
      onToggle={event => {
        if (event.currentTarget.open && !loading) void load();
      }}
    >
      <summary>
        <span>自动跟进记录</span>
        <svg className="bot-disclosure-chevron" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
          <path d="m6 9 6 6 6-6" />
        </svg>
      </summary>
      <div className="bot-disclosure-body">
        {loading ? (
          <p role="status">正在读取跟进记录…</p>
        ) : error ? (
          <div className="bot-inline-error-row">
            <p role="alert" className="bot-inline-alert">{error}</p>
            <button type="button" className="bot-btn-ghost" onClick={() => void load()}>重试</button>
          </div>
        ) : attempts?.length ? (
          <ul className="bot-timeline-list">
            {attempts.map(event => {
              const release = releases.get(event.id);
              return (
                <li key={event.id}>
                  {event.kind === 'cascade_stopped' ? (
                    <span className="bot-cascade-stop-line">达到上限，已停止 · {shanghaiTime(event.created_at)}</span>
                  ) : (
                    <>
                      <span>
                        {event.scheduled_for ? `计划唤醒 ${shanghaiTime(event.scheduled_for)}` : '计划时间缺失'}
                        {release?.actual_wake_at
                          ? ` · 进入队列 ${shanghaiTime(release.actual_wake_at)}`
                          : event.state === 'withdrawn'
                            ? ' · 已取消本次唤醒'
                            : ' · 等待唤醒'}
                      </span>
                      {release ? (
                        release.executions?.length ? (
                          <ul className="bot-subtimeline-list">
                            {sortByRecency(
                              release.executions.map((execution, index) => ({ execution, index })),
                              item => item.execution.started_at,
                              { tieBreak: 'reverse-index' },
                            ).map(({ execution, index }) => (
                              <li key={execution.run_id}>
                                {index === 0 ? '开始执行' : '再次执行'} {shanghaiTime(execution.started_at)}
                                {phases[execution.market_phase] ? ` · ${phases[execution.market_phase]}` : ''}
                              </li>
                            ))}
                          </ul>
                        ) : (
                          <p className="bot-disclosure-meta">暂无执行记录</p>
                        )
                      ) : null}
                    </>
                  )}
                </li>
              );
            })}
          </ul>
        ) : events ? (
          <p className="bot-disclosure-meta">暂无自动跟进记录。</p>
        ) : null}
      </div>
    </details>
  );
}
