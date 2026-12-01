import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AgentPage } from "./AgentPage";

// JSDOM has no layout. Render every virtual row so assertions cover the user's history.
vi.mock("@tanstack/react-virtual", () => ({
  useVirtualizer: ({ count }: { count: number }) => ({
    getVirtualItems: () => Array.from({ length: count }, (_, index) => ({ index, key: index, start: index * 100 })),
    getTotalSize: () => count * 100,
    measureElement: () => {}, scrollToIndex: () => {},
  }),
}));

let root: Root; let element: HTMLDivElement; let count: number;
let failBefore: number | null; let cursors: number[];
let extraMessages: { role: string; content: string }[];
const contents = (size: number) => Array.from({ length: size }, (_, i) => `历史消息 ${i}`);
const rendered = () => [...element.querySelectorAll('[data-testid="agent-message-list"] [data-message-index]')].map(node => node.textContent?.trim());
const sync = async () => { await act(async () => { await vi.advanceTimersByTimeAsync(2000); }); };

beforeEach(async () => {
  vi.useFakeTimers(); count = 50; failBefore = null; cursors = []; extraMessages = [];
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  localStorage.clear(); localStorage.setItem("trade-compass-session-id", "original");
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.includes("/messages")) {
      const query = new URL(path, "http://localhost").searchParams;
      const transcript = [...contents(count).map(content => ({ role: "assistant", content })), ...extraMessages];
      const end = query.has("before") ? Number(query.get("before")) : transcript.length;
      if (query.has("before")) cursors.push(end);
      if (query.has("before") && end === failBefore) return new Response("Unavailable", { status: 503 });
      const start = Math.max(0, end - Number(query.get("limit")));
      return Response.json({ session_id: "original", updated_at: "2026-09-14", has_active_turn: false,
        messages: transcript.slice(start, end),
        page: { start_index: start, next_before: start || null, total_messages: transcript.length } });
    }
    return Response.json({ skills: [], sessions: [] });
  }));
  element = document.createElement("div"); document.body.append(element); root = createRoot(element);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => root.render(<QueryClientProvider client={queryClient}><AgentPage /></QueryClientProvider>));
});
afterEach(async () => {
  await act(async () => root.unmount()); element.remove();
  vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); localStorage.clear();
});

it.each([60, 150, 275])("retains a continuous desktop transcript after syncing %s messages", async size => {
  count = size; await sync();
  expect(rendered()).toEqual(contents(size));
});

it("keeps visible history on a gap-fetch failure and fills it on the next sync", async () => {
  count = 250; failBefore = 150; await sync();
  expect(cursors).toContain(150);
  expect(rendered()).toEqual(contents(50));
  failBefore = null; await sync();
  expect(rendered()).toEqual(contents(250));
});

const draft = async (text: string) => {
  const input = element.querySelector('textarea')!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, text);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
};
const submit = async () => {
  await act(async () => { element.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); });
};

function controlledFiles() {
  const readers: { result: string | null; onload?: () => void; onerror?: () => void }[] = [];
  vi.stubGlobal('FileReader', class {
    result: string | null = null;
    onload?: () => void;
    onerror?: () => void;
    readAsDataURL() { readers.push(this); }
    readAsText() { readers.push(this); }
  });
  const select = async (files: File[]) => {
    const input = element.querySelector('input[type="file"]')!;
    Object.defineProperty(input, 'files', { value: files, configurable: true });
    await act(async () => { input.dispatchEvent(new Event('change', { bubbles: true })); });
  };
  const finish = async (index: number, value: string) => {
    await act(async () => { readers[index].result = value; readers[index].onload?.(); });
  };
  return { readers, select, finish };
}

it('keeps selected image order despite reverse completion and blocks incomplete sends', async () => {
  vi.stubGlobal('EventSource', class { addEventListener() {} close() {} });
  const uploads = controlledFiles(); const existingFetch = fetch; const requests: { attachments: { content: string }[] }[] = [];
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (path.endsWith('/turn') && options?.method === 'POST') {
      requests.push(JSON.parse(options.body as string));
      return Response.json({ session_id: 'original', turn_id: 'images', summary: '已读取图片', sections: [] });
    }
    return existingFetch(path, options);
  }));
  await draft('比较两张图');
  await uploads.select([new File(['a'], 'first.png', { type: 'image/png' }), new File(['b'], 'second.png', { type: 'image/png' })]);
  expect(element.textContent).toContain('正在读取附件');
  await submit(); expect(requests).toHaveLength(0);
  await uploads.finish(1, 'data:image/png;base64,SECOND');
  await submit(); expect(requests).toHaveLength(0);
  await uploads.finish(0, 'data:image/png;base64,FIRST');
  expect(element.querySelectorAll('[aria-label^="移除附件 "]')).toHaveLength(2);
  await submit();
  expect(requests[0].attachments.map(item => item.content)).toEqual(['FIRST', 'SECOND']);
});

it('retains the draft and existing attachment when a new file read fails', async () => {
  const uploads = controlledFiles(); await draft('保留草稿');
  await uploads.select([new File(['a'], 'first.png', { type: 'image/png' })]);
  await uploads.finish(0, 'data:image/png;base64,FIRST');
  await uploads.select([new File(['b'], 'failed.png', { type: 'image/png' })]);
  await act(async () => { uploads.readers[1].onerror?.(); });
  expect(element.querySelector('textarea')!.value).toBe('保留草稿');
  expect(element.querySelectorAll('[aria-label^="移除附件 "]')).toHaveLength(1);
  expect(element.textContent).not.toContain('正在读取附件');
});

it('does not move pending attachments into a newly selected conversation', async () => {
  const uploads = controlledFiles();
  await uploads.select([new File(['a'], 'old.png', { type: 'image/png' })]);
  const newChat = [...element.querySelectorAll('button')].find(button => button.textContent?.includes('新对话'))!;
  await act(async () => { newChat.click(); });
  await uploads.finish(0, 'data:image/png;base64,OLD');
  expect(element.querySelectorAll('[aria-label^="移除附件 "]')).toHaveLength(0);
  expect(element.textContent).not.toContain('正在读取附件');
});

it('preserves plain CSV bytes when reading a text attachment', async () => {
  vi.stubGlobal('EventSource', class { addEventListener() {} close() {} });
  const uploads = controlledFiles(); const existingFetch = fetch; const requests: { attachments: { content: string }[] }[] = [];
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (path.endsWith('/turn') && options?.method === 'POST') {
      requests.push(JSON.parse(options.body as string));
      return Response.json({ session_id: 'original', turn_id: 'csv', summary: '已读取附件', sections: [] });
    }
    return existingFetch(path, options);
  }));
  await draft('读取表格');
  await uploads.select([new File(['a,b'], 'table.csv', { type: 'text/csv' })]);
  await uploads.finish(0, '方案,费用\n甲,174.20'); await submit();
  expect(requests[0].attachments[0].content).toBe('方案,费用\n甲,174.20');
});

it.each([503, 502, 409])("preserves a %s failure as a draft through sync and removes the error after a successful retry", async code => {
  vi.stubGlobal('EventSource', class { addEventListener() {} close() {} });
  const existingFetch = fetch;
  let retry = false; let posts = 0;
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (path.endsWith('/turn') && options?.method === 'POST') {
      posts++;
      if (!retry) return Response.json({ detail: '本次请求未执行' }, { status: code });
      extraMessages = [{ role: 'user', content: '失败后需要保留的消息' }, { role: 'assistant', content: '重试成功的回复' }];
      return Response.json({ session_id: 'original', turn_id: 'retry-turn', summary: '重试成功的回复', sections: [] });
    }
    return existingFetch(path, options);
  }));
  await draft('失败后需要保留的消息'); await submit();
  expect(element.textContent).toContain('本次请求未执行');
  await sync(); await sync();
  expect(element.querySelector('textarea')!.value).toBe('失败后需要保留的消息');
  expect(element.textContent).toContain('本次请求未执行');
  expect(posts).toBe(1);
  expect(rendered()).toEqual([...contents(50), '本次请求未执行']);
  expect(element.textContent).not.toContain('请配置 LLM API key');
  retry = true; await submit(); await sync();
  expect(rendered()).toEqual([...contents(50), ...extraMessages.map(m => m.content)]);
  expect(element.textContent).not.toContain('本次请求未执行');
  expect(element.querySelector('textarea')!.value).toBe('');
  expect(posts).toBe(2);
});

it('keeps the failed draft without duplicating a user message already saved by the computer', async () => {
  vi.stubGlobal('EventSource', class { addEventListener() {} close() {} });
  const existingFetch = fetch;
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (path.endsWith('/turn') && options?.method === 'POST') {
      extraMessages = [{ role: 'user', content: '已保存但执行失败' }];
      return Response.json({ detail: '执行失败' }, { status: 502 });
    }
    return existingFetch(path, options);
  }));
  await draft('已保存但执行失败'); await submit(); await sync();
  expect(rendered()).toEqual([...contents(50), '已保存但执行失败', '执行失败']);
  expect(element.querySelector('textarea')!.value).toBe('已保存但执行失败');
  expect(element.textContent).toContain('执行失败');
});

it('does not restore a sent draft when streaming already confirmed success before an HTTP error', async () => {
  const listeners = new Map<string, (event: MessageEvent) => void>();
  vi.stubGlobal('EventSource', class {
    addEventListener(name: string, listener: (event: MessageEvent) => void) { listeners.set(name, listener); }
    close() {}
  });
  const existingFetch = fetch;
  let respond!: (response: Response) => void;
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (path.endsWith('/turn') && options?.method === 'POST') {
      return await new Promise<Response>(resolve => { respond = resolve; });
    }
    return existingFetch(path, options);
  }));
  await draft('已通过流式回复完成'); await submit();
  extraMessages = [{ role: 'user', content: '已通过流式回复完成' }, { role: 'assistant', content: '已经完成' }];
  await act(async () => {
    listeners.get('done')!(new MessageEvent('done', { data: JSON.stringify({ ok: true, summary: '已经完成', sections: [] }) }));
  });
  await act(async () => { respond(Response.json({ detail: '迟到的网关错误' }, { status: 502 })); });
  await sync();
  expect(element.querySelector('textarea')!.value).toBe('');
  expect(rendered()).toEqual([...contents(50), ...extraMessages.map(m => m.content)]);
  expect(element.textContent).not.toContain('迟到的网关错误');
});


it('does not open a blank assistant bubble when a turn starts with empty deltas', async () => {
  const listeners = new Map<string, (event: MessageEvent) => void>();
  vi.stubGlobal('EventSource', class {
    addEventListener(name: string, listener: (event: MessageEvent) => void) { listeners.set(name, listener); }
    close() {}
  });
  const existingFetch = fetch;
  let respond!: (response: Response) => void;
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (String(path).endsWith('/turn') && options?.method === 'POST') {
      return await new Promise<Response>(resolve => { respond = resolve; });
    }
    return existingFetch(path, options);
  }));
  const blankBubbles = () => [...element.querySelectorAll('.chat-bubble-assistant')].filter(node => !node.textContent?.trim());

  await draft('AI 所有自动交易的盈亏情况和胜率');
  await submit();
  await act(async () => {
    listeners.get('delta')!(new MessageEvent('delta', { data: JSON.stringify({ text: '\n\n' }) }));
    listeners.get('delta')!(new MessageEvent('delta', { data: JSON.stringify({ text: ' \u200b' }) }));
    for (const tool of ['analyze_portfolio', 'list_trades', 'account_summary']) {
      listeners.get('tool_start')!(new MessageEvent('tool_start', { data: JSON.stringify({ tool, label: tool }) }));
    }
  });

  expect(element.querySelector('button[title="停止"]')).not.toBeNull();
  expect(element.textContent).toContain('AI 所有自动交易的盈亏情况和胜率');
  expect(blankBubbles()).toEqual([]);
  expect(element.textContent).toContain('analyze_portfolio');
  expect(element.textContent).toContain('执行中');
  expect(element.textContent).not.toContain('工具调用');

  await act(async () => {
    listeners.get('delta')!(new MessageEvent('delta', { data: JSON.stringify({ text: '三笔交易均已结算。' }) }));
  });
  expect(blankBubbles()).toEqual([]);
  expect(element.textContent).toContain('三笔交易均已结算。');
  expect(element.textContent).toContain('工具调用');
  expect(element.textContent).toContain('(3)');

  await act(async () => {
    respond(Response.json({
      session_id: 'original',
      turn_id: 'turn-1',
      summary: '三笔交易均已结算。',
      sections: [],
    }));
  });
});

it('fills a welcome question without sending and never replaces an existing draft', async () => {
  await act(async () => [...element.querySelectorAll('button')].find(button => button.textContent?.trim() === '新对话')!.click());
  const prompt = element.querySelector<HTMLButtonElement>('.welcome-prompts button')!;
  expect(prompt).not.toBeNull();
  await act(async () => prompt.click());
  expect(element.querySelector('textarea')?.value).toBe('今天大盘资金情况');
  expect(document.activeElement).toBe(element.querySelector('textarea'));
  expect(element.querySelector('.welcome-prompts')).toBeNull();
  expect(vi.mocked(fetch).mock.calls.some(([path, init]) => String(path).endsWith('/turn') && init?.method === 'POST')).toBe(false);
  await draft('保留我的研究草稿');
  await sync();
  expect(element.querySelector('textarea')?.value).toBe('保留我的研究草稿');
  expect(element.querySelector('.welcome-prompts')).toBeNull();
  await draft('');
  expect(element.querySelector('.welcome-prompts button')).not.toBeNull();
  const uploads = controlledFiles();
  await uploads.select([new File(['a'], 'draft.png', { type: 'image/png' })]);
  expect(element.querySelector('.welcome-prompts')).toBeNull();
  await uploads.finish(0, 'data:image/png;base64,FIRST');
  expect(element.querySelector('.welcome-prompts')).toBeNull();
});

it("sends only a committed Enter and leaves composition and Shift + Enter to the input", async () => {
  vi.stubGlobal('EventSource', class { addEventListener() {} close() {} });
  const existingFetch = fetch;
  const sent: string[] = [];
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    if (path.endsWith('/turn') && options?.method === 'POST') {
      sent.push(JSON.parse(options.body as string).message);
      return Response.json({ session_id: 'original', turn_id: 'ime', summary: '收到', sections: [] });
    }
    return existingFetch(path, options);
  }));
  await draft('分析一下贵州茅台');
  const press = async (options: KeyboardEventInit) => {
    const event = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, ...options });
    await act(async () => { element.querySelector('textarea')!.dispatchEvent(event); });
    return event;
  };
  expect((await press({ isComposing: true })).defaultPrevented).toBe(false);
  expect((await press({ keyCode: 229 })).defaultPrevented).toBe(false);
  expect((await press({ shiftKey: true })).defaultPrevented).toBe(false);
  expect(sent).toEqual([]);
  expect((await press({})).defaultPrevented).toBe(true);
  expect(sent).toEqual(['分析一下贵州茅台']);
});
