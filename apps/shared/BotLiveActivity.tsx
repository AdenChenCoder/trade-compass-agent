import { useEffect, useState } from 'react';

export type ActiveBotRun = {
  run_id: string;
  work_id: string | null;
  purpose: string;
  status: string;
  created_at: string;
};

export type ActiveBotWork = {
  id: string;
  title: string;
  objective?: string;
  state: string;
};

function formatElapsed(seconds: number): string {
  if (seconds < 1) return '刚刚';
  if (seconds < 60) return `${seconds}s`;
  const mins = Math.floor(seconds / 60);
  const secs = String(seconds % 60).padStart(2, '0');
  return `${mins}m ${secs}s`;
}

export function BotLiveActivity({
  botName,
  runs,
  work,
  sending = false,
  queuedReply = false,
  onOpenWork,
}: {
  botName: string;
  runs?: ActiveBotRun[];
  work?: ActiveBotWork[];
  sending?: boolean;
  queuedReply?: boolean;
  onOpenWork?: () => void;
}) {
  const runningRun = runs?.find(run => run.status === 'running') ?? null;
  const activeWork = runningRun?.work_id
    ? work?.find(item => item.id === runningRun.work_id)
    : work?.find(item => item.state === 'active' || item.state === 'waiting_specialist') ?? null;
  const queuedWork = !runningRun ? work?.find(item => item.state === 'queued') ?? null : null;

  const visible = Boolean(sending || runningRun || activeWork || queuedWork || queuedReply);
  const startedAt = runningRun?.created_at ?? null;

  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    if (!visible || !startedAt) return;
    setNowMs(Date.now());
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [visible, startedAt]);

  if (!visible) return null;

  const parsedStart = startedAt ? Date.parse(startedAt) : NaN;
  const elapsedSeconds = Number.isFinite(parsedStart) ? Math.max(0, Math.floor((nowMs - parsedStart) / 1000)) : null;

  let headline = '正在思考';
  let detail = '';

  if (sending) {
    headline = '正在发送';
  } else if (runningRun) {
    if (runningRun.purpose === 'work' || activeWork) {
      headline = activeWork?.title ? `正在研究 · ${activeWork.title}` : '正在推进研究';
      detail = activeWork?.objective ?? '';
    } else if (runningRun.purpose === 'assessment') {
      headline = '正在核对市场异动';
    } else {
      headline = '正在思考回复';
    }
  } else if (activeWork) {
    headline = activeWork.state === 'waiting_specialist' ? `专员核验中 · ${activeWork.title}` : `正在推进 · ${activeWork.title}`;
    detail = activeWork.objective ?? '';
  } else if (queuedWork) {
    headline = `准备开始 · ${queuedWork.title}`;
  } else {
    headline = '已收到，正在准备';
  }

  return (
    <div className="bot-live-activity" role="status" aria-live="polite">
      <div className="bot-live-activity-main">
        <span className="bot-live-orbit" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none">
            <circle className="bot-live-orbit-track" cx="12" cy="12" r="9" strokeWidth="2" />
            <path className="bot-live-orbit-arc" d="M12 3a9 9 0 0 1 9 9" strokeWidth="2.2" strokeLinecap="round" />
          </svg>
          <i className="bot-live-orbit-core" />
        </span>

        <div className="bot-live-copy">
          <div className="bot-live-headline-row">
            <span className="bot-live-monogram" aria-hidden="true">
              {botName.trim().slice(0, 1)}
            </span>
            <strong className="bot-live-headline">{headline}</strong>
            <span className="bot-live-wave" aria-hidden="true">
              <i />
              <i />
              <i />
            </span>
          </div>
          {detail ? <p className="bot-live-detail">{detail}</p> : null}
        </div>

        <div className="bot-live-meta">
          {elapsedSeconds !== null ? <span className="bot-live-elapsed">{formatElapsed(elapsedSeconds)}</span> : null}
          {onOpenWork && (activeWork || queuedWork) ? (
            <button type="button" className="bot-live-link" onClick={onOpenWork}>
              查看进展
            </button>
          ) : null}
        </div>
      </div>
      <span className="bot-live-progress" aria-hidden="true">
        <i />
      </span>
    </div>
  );
}
