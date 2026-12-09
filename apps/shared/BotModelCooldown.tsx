import { useRef, useState } from 'react';
import { shanghaiTime, type BotRequest } from './bot-attention';

export type ModelProbe = 'queued' | 'running' | 'limited' | 'failed' | 'interrupted' | 'recovered';

const probeLabels: Record<ModelProbe, string> = {
  queued: '已提交检查，等候响应。',
  running: '正在检查连接…',
  limited: '仍受限，待办已保留。',
  failed: '暂未恢复，待办已保留。',
  interrupted: '检查中断，待办已保留。',
  recovered: '',
};

export function BotModelCooldown({
  until,
  probe,
  active,
  revision,
  request,
  refresh,
  className,
  buttonClass,
}: {
  until: string;
  probe?: ModelProbe | null;
  active: boolean;
  revision: number;
  request: BotRequest;
  refresh: () => void;
  className: string;
  buttonClass: string;
}) {
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const current = useRef<{ id: string; revision: number } | null>(null);
  const waiting = probe === 'queued' || probe === 'running';

  async function retry() {
    if (!active || waiting || submitting) return;
    if (current.current?.revision !== revision) current.current = { id: crypto.randomUUID(), revision };
    setSubmitting(true);
    setError('');
    try {
      await request('/control', 'POST', {
        action: 'retry_model',
        expected_revision: revision,
        request_id: current.current.id,
      });
      current.current = null;
      refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '暂时无法发起检查，请稍后重试。');
      refresh();
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className={`${className} bot-cooldown-banner`} aria-label="模型额度">
      <div className="bot-cooldown-row">
        <p role="status">
          模型调用额度暂时受限，预计 {shanghaiTime(until)}（上海时间）后自动继续。
          {probe ? ' ' + probeLabels[probe] : ''}
        </p>
        {active ? (
          <button type="button" className={buttonClass} disabled={submitting || waiting} onClick={() => void retry()}>
            {submitting ? '正在检查…' : waiting ? '检查中…' : '立即检查连接'}
          </button>
        ) : null}
      </div>
      {error ? <p role="alert" className="bot-inline-alert">{error}</p> : null}
    </section>
  );
}
