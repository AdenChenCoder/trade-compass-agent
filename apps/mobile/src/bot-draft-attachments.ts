import { clearSentSpecialist, type BotMention, type BotSpecialist } from '../../shared/bot-specialist';
import type { BotAttachment } from '../../shared/bot-attachments';
import { transactBotDraft } from '../../shared/bot-draft-store';
import type { QuestionReply } from '../../shared/bot-attention';

export type AttachmentDraft = {
  sources: BotAttachment[];
  request?: {
    id: string;
    text: string;
    specialistRejected?: boolean;
    questionAnswer?: boolean; reply?: QuestionReply;
    specialist?: BotSpecialist;
    specialist_mentions?: BotMention[];
  };
};

export const botDraftPrefix = (computerId: string) => `compass.bot-draft.v1:${computerId}:`;
export type AttachmentDraftKey = [computerId: string, botId: string];

export async function loadAttachmentDraft(key: AttachmentDraftKey): Promise<AttachmentDraft> {
  if (!globalThis.indexedDB) return { sources: [] };
  return transactBotDraft('readonly', (entries, result) => {
    const request = entries.get(key);
    request.onsuccess = () => result(request.result ?? { sources: [] });
  });
}

export function saveAttachmentDraft(key: AttachmentDraftKey, draft: AttachmentDraft): Promise<void> {
  return transactBotDraft('readwrite', entries => {
    if (draft.sources.length || draft.request) entries.put(draft, key);
    else entries.delete(key);
  });
}

export function acknowledgeAttachmentDraft(key: AttachmentDraftKey, id: string, { onlyCurrentDraft = false } = {}): Promise<boolean> {
  return transactBotDraft('readwrite', (entries, result) => {
    const request = entries.get(key);
    request.onsuccess = () => {
      const sent = (request.result as AttachmentDraft | undefined)?.request;
      if (sent?.id !== id) { result(false); return; }
      if (sent.questionAnswer) {
        if ((request.result as AttachmentDraft).sources.length) entries.put({ sources: (request.result as AttachmentDraft).sources }, key);
        else entries.delete(key);
        result(true);
        return;
      }
      const textKey = botDraftPrefix(key[0]) + key[1];
      try {
        const currentText = localStorage.getItem(textKey);
        if (onlyCurrentDraft && currentText !== null && currentText !== sent.text) { result(false); return; }
        if (currentText === sent.text) {
          clearSentSpecialist(textKey, sent.specialist ?? sent.specialist_mentions?.[0]);
          localStorage.removeItem(textKey);
        }
      } catch {
        result(false);
        return;
      }
      // Keep the request recoverable until the acknowledged text has been cleared.
      entries.delete(key);
      result(true);
    };
  });
}

export async function forgetBotDrafts(computerId: string): Promise<void> {
  for (const key of Object.keys(localStorage)) {
    if (key.startsWith(botDraftPrefix(computerId))) localStorage.removeItem(key);
  }
  if (!globalThis.indexedDB) return;
  await transactBotDraft<void>('readwrite', entries => {
    const keys = entries.getAllKeys();
    keys.onsuccess = () => {
      for (const key of keys.result) {
        if (Array.isArray(key) && key[0] === computerId) entries.delete(key);
      }
    };
  });
}

// A different tab may already have replaced or acknowledged this request.
export function updateRejectedSpecialist(key: AttachmentDraftKey, id: string, action: 'reject' | 'edit'): Promise<AttachmentDraft | null> {
  return transactBotDraft('readwrite', (entries, result) => {
    const read = entries.get(key);
    read.onsuccess = () => {
      const stored: AttachmentDraft | undefined = read.result;
      if (!stored?.request || stored.request.id !== id) return result(null);
      const next = action === 'edit'
        ? { sources: stored.sources }
        : { ...stored, request: { ...stored.request, specialistRejected: true } };
      if (action === 'edit' && !next.sources.length) entries.delete(key);
      else entries.put(next, key);
      result(next);
    };
  });
}
