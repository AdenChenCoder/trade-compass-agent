import { useEffect, useState } from 'react';

export function BotArtifactReference({ artifactId, buttonClass }: { artifactId: string; buttonClass: string }) {
  const [status, setStatus] = useState<'copied' | 'manual' | null>(null);
  const reference = `#bot-artifact-${artifactId}`;

  useEffect(() => {
    if (status !== 'copied') return;
    const timer = window.setTimeout(() => setStatus(null), 2400);
    return () => window.clearTimeout(timer);
  }, [status]);

  async function copy() {
    try {
      await navigator.clipboard.writeText(reference);
      setStatus('copied');
    } catch {
      setStatus('manual');
    }
  }

  return (
    <div className="bot-artifact-ref">
      <div className="bot-artifact-ref-bar">
        <code className="bot-artifact-ref-code">{reference}</code>
        <button type="button" className={buttonClass} data-copied={status === 'copied' || undefined} onClick={() => void copy()}>
          {status === 'copied' ? '已复制引用' : '复制成果引用'}
        </button>
      </div>
      {status === 'copied' ? (
        <p role="status" className="bot-artifact-ref-hint">
          引用标记已复制，粘贴到对话框即可关联这份研究报告。
        </p>
      ) : null}
      {status === 'manual' ? (
        <p role="status" className="bot-artifact-ref-hint">
          请手动复制以下标记并粘贴到对话框：<br />
          <code>{reference}</code>
        </p>
      ) : null}
    </div>
  );
}
