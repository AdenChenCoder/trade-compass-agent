import { useEffect, useState } from 'react';

export function BotRetryNotice({ until, className }: { until: string; className: string }) {
  const deadline = Date.parse(until);
  const [expired, setExpired] = useState<number>();
  useEffect(() => {
    const delay = deadline - Date.now();
    if (!(delay > 0)) return;
    const timer = window.setTimeout(() => setExpired(deadline), delay);
    return () => window.clearTimeout(timer);
  }, [deadline]);
  if (!(deadline > Date.now()) || expired === deadline) return null;
  const time = new Date(deadline).toLocaleTimeString('zh-CN', { hour12: false });
  return <div role="status" className={className}>
    <span>部分任务中断，最早可在 <time dateTime={until}>{time}</time> 重试。</span>
  </div>;
}
