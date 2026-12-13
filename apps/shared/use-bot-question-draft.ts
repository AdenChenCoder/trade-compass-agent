import { useCallback, useState } from 'react';
import { questionReply, type Attention, type QuestionReply } from './bot-attention';

export const botQuestionDraftKey = (textKey: string) => `${textKey}:reply`;

function readReply(key: string, text: string): QuestionReply | null | undefined {
  if (!text) return;
  try {
    const saved = JSON.parse(localStorage.getItem(key) ?? 'null');
    if (saved?.text === text && typeof saved.target?.attention_id === 'string' && Number.isInteger(saved.target.expected_revision)) {
      return saved.target;
    }
  } catch {
    // Older drafts carry just the text and open as new messages.
  }
  return null;
}

export function useBotQuestionDraft(textKey: string, text: string, suggested?: Attention) {
  const key = botQuestionDraftKey(textKey);
  const [selection, setSelection] = useState(() => readReply(key, text));
  const reply = selection === undefined && !text && suggested ? questionReply(suggested) : selection ?? undefined;

  function save(next: string, target = reply ?? null) {
    setSelection(target);
    try {
      if (next && target) localStorage.setItem(key, JSON.stringify({ text: next, target }));
      else localStorage.removeItem(key);
    } catch {
      // A submitted request stores its target in the durable request record.
    }
  }

  const reset = useCallback(() => {
    setSelection(undefined);
    try {
      localStorage.removeItem(key);
    } catch {
      // The stored target is tied to the exact text and is ignored for an empty draft.
    }
  }, [key]);

  return { reply, save, reset };
}
