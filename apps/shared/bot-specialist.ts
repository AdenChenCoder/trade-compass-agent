export type BotSpecialist = { id: string; name: string };

export type BotMention = { id: string; start: number };

export const botMentionText = (bot: BotSpecialist) => `@${bot.name}`;

export const specialistDraftKey = (textKey: string) => `${textKey}:specialist`;

export function clearSentSpecialist(textKey: string, specialist: Pick<BotSpecialist, "id"> | undefined) {
  if (!specialist) return;
  const key = specialistDraftKey(textKey);
  const stored = localStorage.getItem(key);
  if (!stored) return;
  let id: string | undefined;
  try {
    const record = JSON.parse(stored);
    id = Array.isArray(record) ? record.find(item => item?.id === specialist.id)?.id : record?.id;
  } catch {
    return;
  }
  if (id === specialist.id) localStorage.removeItem(key);
}
