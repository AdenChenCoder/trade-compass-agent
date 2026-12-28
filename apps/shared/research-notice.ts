export type ResearchNotice = {
  bot_id?: string | null;
  bot_research?: {
    id: string;
    report_id: string;
    subject?: string | null;
    hypothesis?: string | null;
  }[] | null;
};

const reference = /^[a-f0-9]{64}$/;

export function researchLinks(notice: ResearchNotice) {
  if (!notice.bot_id || !/^[a-f0-9]{32}$/.test(notice.bot_id)) return [];
  return (notice.bot_research ?? []).flatMap((entry, i) => {
    if (!reference.test(entry.id) || !reference.test(entry.report_id)) return [];
    const params = new URLSearchParams({ study: entry.report_id, decision: entry.id });
    const name = [entry.subject, entry.hypothesis].filter(Boolean).join(' · ') || '第 ' + (i + 1) + ' 条';
    return [{ key: entry.id, query: params.toString(), name }];
  });
}

export function researchTarget(params: URLSearchParams) {
  const id = params.get('study');
  const decision = params.get('decision');
  if (id && decision && reference.test(id) && reference.test(decision)) return { id, decision };
}

export function studyFound(
  data: { items: { id: string }[]; native_reviews?: { id: string; decisions?: { id: string }[] }[] },
  target: { id: string; decision?: string },
) {
  return data.items.some(item => item.id === target.id && (!target.decision || target.decision === target.id)) ||
    data.native_reviews?.some(r => r.id === target.id && (!target.decision || r.decisions?.some(n => n.id === target.decision)));
}
