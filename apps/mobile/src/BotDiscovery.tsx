import { useCallback, useEffect, useRef, useState } from 'react';
import { BotDiscoveryReport, PendingReviews, deliveryText, focusStudy, type FollowupState, type NativeReview } from '../../shared/BotDiscoveryReport';
import { Icon } from './Icon';
import { Markdown } from './Markdown';
import { RequestError } from './native';
import { studyFound } from '../../shared/research-notice';

type Inbox = {
  active: boolean; status: string; day?: string; native_reviews?: NativeReview[];
  items: { id: string; day: string; name: string; why_now?: string; reason?: string;
    delivery?: { status: string; reason?: string | null }; briefing?: { at: string };
    evidence?: { kind: string; quote?: string; day?: string }[] }[];
  control?: { available: 'pause' | 'resume' | null; busy: boolean; revision: number };
};

export type StudyTarget = { id: string; decision: string };

export function BotDiscovery({ request, target }: {
  request: <T>(path: string, method?: string, body?: unknown) => Promise<T>;
  target?: StudyTarget;
}) {
  const [data, setData] = useState<Inbox>();
  const [error, setError] = useState('');
  const [updating, setUpdating] = useState(false);
  const [pending, setPending] = useState(false);
  const [takeover, setTakeover] = useState<string>();
  const [notice, setNotice] = useState('');
  const seq = useRef(0);
  const opened = useRef<StudyTarget | undefined>(undefined);
  const read = useCallback(async () => {
    const version = ++seq.current;
    setUpdating(true);
    try {
      const result = await request<Inbox>('/discovery');
      if (seq.current === version) {
        setData(result);
        setError('');
      }
    } catch (e) {
      if (seq.current === version) {
        setError(e instanceof RequestError ? e.message : '无法读取研究记录，请刷新重试。');
        if (e instanceof RequestError && [401, 403, 404].includes(e.status)) setData(undefined);
      }
    } finally {
      if (seq.current === version) setUpdating(false);
    }
  }, [request]);
  useEffect(() => {
    void read();
    return () => { seq.current++; };
  }, [read]);
  useEffect(() => {
    if (pending || !data || error) return;
    const t = setTimeout(() => void read(), 30000);
    return () => clearTimeout(t);
  }, [data, pending, error, read]);
  useEffect(() => {
    if (!target || !data || opened.current === target || !studyFound(data, target)) return;
    if (focusStudy(target.id, target.decision)) opened.current = target;
  }, [data, target]);

  async function update(action: string, revision: number, id?: string, feedback = false) {
    setPending(true);
    setNotice('');
    setTakeover(undefined);
    ++seq.current;
    try {
      await request('/discovery/' + (feedback ? 'feedback' : 'control'), 'POST', {
        request_id: crypto.randomUUID(), expected_revision: revision, ...(id ? { study_id: id } : {}),
        ...(feedback ? { reaction: action } : { action }),
      });
      setNotice(feedback ? action === 'clear' ? '反馈已撤回' : '反馈已保存' : '跟踪状态已更新');
      await read();
    } catch (e) {
      setError(e instanceof RequestError ? e.message : '无法确认是否保存，请刷新核对。');
      setUpdating(false);
    } finally {
      setPending(false);
    }
  }
  const disabled = pending || !!error;
  const active = data?.active;
  const control = data?.control;

  function tracking(id: string, c: FollowupState) {
    if (c.state === 'taken_over') return <p>已由你接管，Bot 不再跟踪这项判断。</p>;
    const paused = c.state === 'paused';
    return <>
      {paused && <p>已暂停这项跟踪和提醒。</p>}
      {active && <div className="research-actions">
        {takeover === id ? <>
          <p>接管后将停止这项跟踪和待发提醒，已有记录保留。</p>
          <button className="secondary" disabled={disabled} onClick={() => void update('takeover', c.revision, id)}>确认接管</button>
          <button className="secondary" onClick={() => setTakeover(undefined)}>取消</button>
        </> : <>
          <button className="secondary" disabled={disabled} onClick={() => void update(paused ? 'resume' : 'pause', c.revision, id)}>
            {paused ? '恢复这项跟踪' : '暂停这项跟踪'}
          </button>
          <button className="secondary" disabled={disabled} onClick={() => setTakeover(id)}>接管这项跟踪</button>
        </>}
      </div>}
    </>;
  }

  return <section className="task-card mobile-research" aria-label="主动研究">
    <div className="research-actions">
      <h3>主动研究</h3>
      <button className="secondary" disabled={updating || pending} onClick={() => void read()}>刷新</button>
    </div>
    {error && <p role="alert">{error}{data && ' 以下为上次读取的记录。'}</p>}
    {!data && !error && <p role="status">正在读取研究记录…</p>}
    {data && <>
      <p className="muted">{data.day && '截至 ' + data.day + ' · '}
        {data.status === 'incomplete' ? '研究中断，请在电脑上核对进度' : data.status === 'paused' ? '研究已暂停'
          : !active ? '主动研究未启用' : data.status === 'running' ? '正在研究' : data.status === 'pending' ? '等待继续研究'
          : data.status === 'waiting' ? '等待首个观察日' : '研究记录'}</p>
      {control?.available && <button className="secondary" disabled={disabled} onClick={() => void update(control.available!, control.revision)}>
        {control.available === 'pause' ? '暂停主动研究' : '恢复主动研究'}
      </button>}
      <p role="status">{pending ? '正在保存…' : notice}</p>
      {target && !studyFound(data, target) &&
        <p role="alert">找不到这条研究记录，请刷新核对。</p>}
      <PendingReviews reports={data.native_reviews} chevron={<Icon name="chevron" />} />
      {data.native_reviews?.map(entry =>
        <BotDiscoveryReport key={entry.id} entry={entry} controls={tracking} chevron={<Icon name="chevron" />}
          renderReport={text => <Markdown text={text} interactive={false} />}
          feedback={name => active && <div role="group" aria-label={name + '的研究反馈'} className="research-actions">
            {(['useful', 'not_useful', 'clear'] as const).map(v => v === 'clear' &&
              (entry.feedback.reaction === null || entry.feedback.reaction === 'clear') ? null :
              <button className="secondary" key={v} aria-pressed={v === 'clear' ? undefined : entry.feedback.reaction === v}
                disabled={disabled || entry.feedback.reaction === v}
                onClick={() => void update(v, entry.feedback.revision, entry.id, true)}>
                {v === 'clear' ? '撤回反馈' : v === 'useful' ? '有帮助' : '没帮助'}
              </button>)}
          </div>} />)}
      {data.items.map(row => <details className="bot-research-record" id={'bot-study-' + row.id} key={row.id}>
        <summary>{row.name} · {row.day}</summary>
        <p>{row.why_now || row.reason}</p>
        {row.delivery && <p>{deliveryText(row.delivery.status, row.delivery.reason, row.briefing?.at, true)}</p>}
        {row.evidence?.map((e, i) => <p key={i}>{e.kind} · {e.day} {e.quote}</p>)}
      </details>)}
      {!data.native_reviews?.length && !data.items.length && <p className="muted">暂无已完成的研究。</p>}
    </>}
  </section>;
}
