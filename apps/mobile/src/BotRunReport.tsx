import { useEffect, useRef, useState } from 'react';
import { executionLabels } from '../../shared/execution-labels';
import { Markdown, type ReportRun } from './Markdown';
import { api } from './native';

type Report = {
  status: 'completed' | 'degraded' | 'failed' | 'timed_out';
  report: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  issuer_links?: string[];
};
const formatTime = (value: string) => value.slice(0, 19).replace('T', ' ');

export function BotRunReport({ botId, run, onClose }: { botId: string; run: ReportRun; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [review, setReview] = useState<Report | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const premarket = run.kind === 'premarket';
  const title = premarket ? '本次盘前任务' : '周度策略回顾';
  const detail = premarket ? '本次盘前任务' : '本次周度策略正文';

  useEffect(() => {
    dialog.current?.showModal?.();
  }, []);

  useEffect(() => {
    let active = true;
    const resource = premarket ? 'premarket-briefings' : 'weekly-reviews';
    void api<Report>(`bots/${encodeURIComponent(botId)}/${resource}/${encodeURIComponent(run.id)}`)
      .then(result => {
        if (active) setReview(result);
      })
      .catch(() => {
        if (active) setFailed(true);
      });
    return () => {
      active = false;
    };
  }, [botId, run.id, premarket, attempt]);

  return (
    <dialog
      ref={dialog}
      open={typeof HTMLDialogElement.prototype.showModal !== 'function' || undefined}
      className="mobile-bot-sheet"
      aria-labelledby="bot-run-report-title"
      onCancel={onClose}
      onClose={onClose}
      onClick={event => {
        if (event.target === event.currentTarget) {
          dialog.current?.close?.();
          onClose();
        }
      }}
    >
      <div className="mobile-bot-sheet-surface">
        <div className="sheet-grip" aria-hidden="true">
          <span />
        </div>
        <header className="mobile-bot-sheet-header">
          <h3 id="bot-run-report-title">{title}</h3>
          <button
            type="button"
            className="mobile-sheet-close"
            onClick={() => {
              dialog.current?.close?.();
              onClose();
            }}
          >
            关闭
          </button>
        </header>

        <div className="mobile-bot-sheet-body">
          <article className="task-card">
            {review ? (
              <>
                <p className="result-badge" role="status">
                  {executionLabels[review.status]}
                </p>
                {premarket && (review.started_at || review.finished_at) ? (
                  <dl className="bot-order-facts">
                    {review.started_at ? (
                      <div>
                        <dt>开始（电脑时间）</dt>
                        <dd>
                          <time dateTime={review.started_at}>{formatTime(review.started_at)}</time>
                        </dd>
                      </div>
                    ) : null}
                    {review.finished_at ? (
                      <div>
                        <dt>结束（电脑时间）</dt>
                        <dd>
                          <time dateTime={review.finished_at}>{formatTime(review.finished_at)}</time>
                        </dd>
                      </div>
                    ) : null}
                  </dl>
                ) : null}
                {review.report ? (
                  <Markdown text={review.report} issuerLinks={review.issuer_links} />
                ) : (
                  <p>{premarket ? '本次任务没有可查看的简报正文。' : '本次运行没有可查看的策略正文。'}</p>
                )}
              </>
            ) : failed ? (
              <div role="alert" className="mobile-bot-inline-error">
                <p>暂时无法读取{detail}。</p>
                <button
                  type="button"
                  className="secondary"
                  onClick={() => {
                    setFailed(false);
                    setAttempt(value => value + 1);
                  }}
                >
                  重试
                </button>
              </div>
            ) : (
              <p role="status" className="muted">
                {premarket ? '正在读取本次盘前任务…' : '正在读取周度策略正文…'}
              </p>
            )}
          </article>
        </div>
      </div>
    </dialog>
  );
}
