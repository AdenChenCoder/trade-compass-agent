import type { ReactNode } from 'react';
import type { ResearchSeries } from './bot-attention';

type Alert = { message_id: string; timestamp: string; metadata?: { research_series?: ResearchSeries } };

export function BotResearchSeries<T extends Alert>({ messages, render }: { messages: T[]; render: (message: T) => ReactNode }) {
  const first = messages[0].metadata!.research_series!;
  return (
    <details className="bot-research-series">
      <summary>
        <strong>{first.hypothesis}</strong> · {messages.length} 条研究提醒
        <span className="bot-series-meta">{first.day} · 未经核验</span>
        <span className="bot-series-preview">
          <b>首条 · {first.subject}</b>　{first.finding}
        </span>
        <span className="bot-series-action">
          <span className="bot-series-closed">展开全部判断</span>
          <span className="bot-series-open">收起判断</span>
        </span>
      </summary>
      {messages.map(message => (
        <div className="bot-series-item" key={message.message_id}>
          <time dateTime={message.timestamp}>
            {new Date(message.timestamp).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}
          </time>
          {render(message)}
        </div>
      ))}
    </details>
  );
}
