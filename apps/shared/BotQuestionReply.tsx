import { focusAttention, type Attention, type QuestionReply } from './bot-attention';

function summarizeQuestion(raw: string): string {
  const cleaned = raw
    .replace(/[*_`>#~]/g, '')
    .replace(/^\s*(?:\d+\.|[-+])\s+/gm, '')
    .replace(/\s+/g, ' ')
    .trim();
  return cleaned || raw.trim();
}

export function BotQuestionReply({
  reply,
  attentions,
  onNewTopic,
}: {
  reply: QuestionReply;
  attentions: Attention[];
  onNewTopic?: () => void;
}) {
  const question = attentions.find(card => card.id === reply.attention_id);
  const summary = question ? summarizeQuestion(question.question) : '';
  return (
    <div className="bot-question-reply" role="status">
      <svg className="bot-question-reply-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
        <polyline points="9 14 4 9 9 4" />
        <path d="M20 20v-7a4 4 0 0 0-4-4H4" />
      </svg>
      {question ? (
        <button
          type="button"
          className="bot-question-reply-target"
          onClick={() => focusAttention(question.id)}
          title={summary}
        >
          <span className="bot-question-reply-prefix">正在回复：</span>
          <span className="bot-question-reply-text">{summary}</span>
        </button>
      ) : (
        <span className="bot-question-reply-fallback">正在回复刚才的问题</span>
      )}
      {onNewTopic ? (
        <button
          type="button"
          className="bot-question-reply-clear"
          title="不关联原问题，直接开启新话题"
          onClick={onNewTopic}
        >
          新话题
        </button>
      ) : null}
    </div>
  );
}
