import { clearSentSpecialist, type BotMention, type BotSpecialist } from '../../../../shared/bot-specialist';
import type { TaskContext } from '@/lib/bot-api';
import type { BotAttachment } from '../../../../shared/bot-attachments';
import { transactBotDraft } from '../../../../shared/bot-draft-store';
import type { QuestionReply } from '../../../../shared/bot-attention';

export type BotSubmission = {
  request_id: string;
  content: string;
  sources: BotAttachment[];
  task_context?: TaskContext;
  work_id?: string;
  expected_work_revision?: number;
  reply_to_question?: QuestionReply;
  specialist?: BotSpecialist;
  specialist_mentions?: BotMention[];
  questionAnswer?: boolean;
};

export type StoredSubmission = { request: BotSubmission; rejection?: string };

const submissionKey = (id: string) => ['web-submission', id];
export const botDraftKey = (id: string) => `trade-compass:bot-draft:v1:${id}`;

export function loadSubmission(id: string): Promise<StoredSubmission | null> {
  return transactBotDraft('readonly', (entries, result) => {
    const read = entries.get(submissionKey(id));
    read.onsuccess = () => result(read.result ?? null);
  });
}

export function stageSubmission(id: string, request: BotSubmission, replaceRejected?: string): Promise<StoredSubmission> {
  return transactBotDraft('readwrite', (entries, result) => {
    const key = submissionKey(id);
    const read = entries.get(key);
    read.onsuccess = () => {
      const current = read.result as StoredSubmission | undefined;
      if (current && (!current.rejection || current.request.request_id !== replaceRejected)) {
        result(current);
        return;
      }
      const record = { request };
      entries.put(record, key);
      result(record);
    };
  });
}

export function settleSubmission(id: string, requestId: string, rejection?: string): Promise<boolean> {
  return transactBotDraft('readwrite', (entries, result) => {
    const key = submissionKey(id);
    const read = entries.get(key);
    read.onsuccess = () => {
      const current = read.result as StoredSubmission | undefined;
      if (current?.request.request_id !== requestId) { result(false); return; }
      if (rejection) {
        entries.put({ ...current, rejection }, key);
      } else {
        const textKey = botDraftKey(id);
        try {
          if (!current.request.questionAnswer && localStorage.getItem(textKey) === current.request.content) {
            clearSentSpecialist(textKey, current.request.specialist ?? current.request.specialist_mentions?.[0]);
            localStorage.removeItem(textKey);
          }
        } catch {
          result(false);
          return;
        }
        // If clearing the draft fails, keep the original request available for retry.
        entries.delete(key);
      }
      result(true);
    };
  });
}
