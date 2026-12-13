import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { expect, it } from 'vitest';
import { ReviewedStudyRecords } from './BotsPage';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
it('shows original sources without rendering unreviewed draft opinions a second time', async () => {
  const view = document.createElement('div');
  document.body.append(view);
  const root = createRoot(view);
  const client = new QueryClient();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ReviewedStudyRecords botId="bot" artifactId="artifact" study={{ claims: [{ id: 'c', source_id: 'source', quote: '原始笔记', statement: '未通过的观点', assessment: 'supported', reason: '未通过的理由', conditions: ['未通过的条件'], risks: ['未通过的风险'], experiment_ids: [] }], limitations: ['未通过的限制'] }} /></QueryClientProvider>));
    expect(view.textContent).toContain('原始笔记');
    expect(view.querySelector('a[href="/api/bots/bot/sources/source/original"]')).not.toBeNull();
    expect(view.querySelector('a[href="/api/bots/bot/artifacts/artifact"]')).not.toBeNull();
    for (const text of ['未通过的观点', '未通过的理由', '未通过的条件', '未通过的风险', '未通过的限制']) expect(view.textContent).not.toContain(text);
  } finally {
    await act(async () => root.unmount());
    view.remove();
    client.clear();
  }
});
