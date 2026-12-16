import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AgentPage } from "./AgentPage";
import type { TurnActivity } from "@/lib/types";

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
let extraMessages: { role: string; content: string; turn_id?: string; activity?: TurnActivity }[];
let active: boolean;
let pending: string | undefined;
let activeTurnId: string | undefined;
const contents = (size: number) => Array.from({ length: size }, (_, i) => `历史消息 ${i}`);
const rendered = () => [...element.querySelectorAll('[data-testid="agent-message-list"] [data-message-index]')].map(node => node.textContent?.trim());
const sync = async () => { await act(async () => { await vi.advanceTimersByTimeAsync(2000); }); };

beforeEach(async () => {
  pending = undefined;
  vi.useFakeTimers(); count = 50; failBefore = null; cursors = []; extraMessages = []; active = false; activeTurnId = undefined;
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
      return Response.json({ session_id: "original", updated_at: "2026-09-14", has_active_turn: active, active_turn_id: activeTurnId, pending_output_turn_id: pending,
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
    listeners.get('activity')!(new MessageEvent('activity', { data: JSON.stringify({
      turn_id: 'turn-1',
      revision: 1,
      phase: null,
      outcome: 'running',
      entries: [{ id: 'analysis', label: '分析持仓', status: 'running' }],
    }) }));
  });

  expect(element.querySelector('button[title="停止"]')).not.toBeNull();
  expect(element.textContent).toContain('AI 所有自动交易的盈亏情况和胜率');
  expect(blankBubbles()).toEqual([]);
  expect(element.textContent).toContain('分析持仓');
  expect(element.textContent).toContain('进行中');

  await act(async () => {
    listeners.get('delta')!(new MessageEvent('delta', { data: JSON.stringify({ text: '三笔交易均已结算。' }) }));
  });
  expect(blankBubbles()).toEqual([]);
  expect(element.textContent).toContain('三笔交易均已结算。');
  expect(element.textContent).toContain('分析持仓');
  expect(element.querySelectorAll('[aria-label="本轮进展"]')).toHaveLength(1);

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

it("keeps activities visible during text streaming and binds them once to the saved reply", async () => {
  const listeners = new Map<string, (event: MessageEvent) => void>();
  let streamUrl = "";
  vi.stubGlobal("EventSource", class {
    constructor(url: string) { streamUrl = url; }
    addEventListener(name: string, listener: (event: MessageEvent) => void) { listeners.set(name, listener); }
    close() {}
  });
  const existingFetch = fetch;
  let respond!: (response: Response) => void;
  let submittedStream = "";
  vi.stubGlobal("fetch", vi.fn(async (path: string, options?: RequestInit) => {
    if (path.endsWith("/turn") && options?.method === "POST") {
      submittedStream = JSON.parse(String(options.body)).stream_key;
      return new Promise<Response>(resolve => { respond = resolve; });
    }
    return existingFetch(path, options);
  }));
  const emit = async (name: string, data: object) => {
    await act(async () => listeners.get(name)?.(new MessageEvent(name, { data: JSON.stringify(data) })));
  };
  const started: TurnActivity = {
    turn_id: "market-turn", revision: 1, phase: null, outcome: "running",
    entries: [
      { id: "fast", label: "查询历史行情 · 000001", status: "running" },
      { id: "slow", label: "查询历史行情 · 000002", status: "running" },
    ],
  };
  const working: TurnActivity = { ...started, revision: 2,
    entries: [{ ...started.entries[0], status: "ok", result_summary: "000001 日线最新收盘 12.5" }, started.entries[1]] };
  const completed: TurnActivity = { ...working, revision: 3, outcome: "partial",
    entries: [working.entries[0], { ...working.entries[1], status: "error" }] };

  await draft("核对两只股票"); await submit();
  expect(new URL(streamUrl, "http://localhost").searchParams.get("stream_key")).toBe(submittedStream);
  await emit("activity", started);
  await emit("delta", { text: "正在整理" });
  await emit("activity", working);
  await emit("activity", started); // A replay may overlap with existing snapshots.
  const rows = () => [...element.querySelectorAll('[aria-label="本轮进展"] li')].map(node => node.textContent);
  expect(rows()).toEqual(["查询历史行情 · 000001已完成000001 日线最新收盘 12.5", "查询历史行情 · 000002进行中"]);
  expect(element.querySelector('details:not([open])')?.textContent).toContain("最新收盘");
  expect([...element.querySelectorAll('.chat-bubble-assistant')].slice(-1)[0]?.textContent).toBe("正在整理");
  await emit("answer_snapshot", { text: "正在整理，续接正文" });
  expect([...element.querySelectorAll('.chat-bubble-assistant')].slice(-1)[0]?.textContent).toBe("正在整理，续接正文");
  await emit("reply_saved", { turn_id: completed.turn_id, summary: "第二只股票的资料缺失。", activity: completed, sections: [] });
  await emit("activity", { ...working, revision: 4, phase: "正在整理本轮记忆", phase_kind: "learning" });
  expect(element.textContent).not.toContain("正在整理本轮记忆");
  expect(element.textContent).not.toContain("正在撰写回复");
  expect([...element.querySelectorAll('.chat-bubble-assistant')].slice(-1)[0]?.textContent).toBe("第二只股票的资料缺失。");

  extraMessages = [
    { role: "user", content: "核对两只股票" },
    { role: "assistant", turn_id: completed.turn_id, content: "第二只股票的资料缺失。", activity: completed },
  ];
  await emit("activity", completed);
  await emit("done", { turn_id: completed.turn_id, summary: "第二只股票的资料缺失。", ok: true, sections: [] });
  expect(element.querySelector('button[title="停止"]')).toBeNull();
  const priorResponse = respond;
  const priorStream = submittedStream;
  await draft("直接发送下一轮");
  await submit();
  expect(submittedStream).not.toBe(priorStream);

  await act(async () => { priorResponse(Response.json({
    session_id: "original", turn_id: completed.turn_id, summary: "第二只股票的资料缺失。",
    sections: [], degraded: true, activity: completed,
  })); });
  expect(element.querySelector('button[title="停止"]')).not.toBeNull();
  await act(async () => { respond(Response.json({
    session_id: "original", turn_id: "next-market-turn", summary: "下一轮回复", sections: [],
  })); });
  await sync();
  expect(element.querySelectorAll('[aria-label="本轮进展"]')).toHaveLength(1);
  expect(rows()).toEqual(["查询历史行情 · 000001已完成000001 日线最新收盘 12.5", "查询历史行情 · 000002失败"]);
  expect(element.textContent).not.toContain("正在整理本轮记忆");
  expect(element.textContent?.match(/第二只股票的资料缺失。/g)).toHaveLength(1);
});

it("does not duplicate a published reply when re-entering its still-active turn", async () => {
  const listeners = new Map<string, (event: MessageEvent) => void>();
  vi.stubGlobal("EventSource", class {
    addEventListener(name: string, listener: (event: MessageEvent) => void) { listeners.set(name, listener); }
    close() {}
  });
  const activity: TurnActivity = {
    turn_id: "published", revision: 4, phase: null, outcome: "done",
    entries: [{ id: "bars", label: "查询历史行情", status: "ok" }],
  };
  active = true;
  extraMessages = [{ role: "assistant", turn_id: activity.turn_id, content: "已经保存的回复", activity }];
  await sync();
  await act(async () => {
    listeners.get("activity")?.(new MessageEvent("activity", { data: JSON.stringify({
      ...activity, revision: 3, outcome: "running",
    }) }));
    listeners.get("delta")?.(new MessageEvent("delta", { data: JSON.stringify({ text: "已经保存的回复" }) }));
  });
  expect(element.querySelectorAll('[aria-label="本轮进展"]')).toHaveLength(1);
  expect(element.textContent?.match(/已经保存的回复/g)).toHaveLength(1);
  active = false;
  await act(async () => listeners.get("done")?.(new MessageEvent("done", { data: JSON.stringify({
    turn_id: activity.turn_id, summary: "已经保存的回复", ok: true,
  }) })));
  expect(element.textContent?.match(/已经保存的回复/g)).toHaveLength(1);
});

it("targets the active turn, keeps the remote draft editable and acknowledges an accepted stop", async () => {
  const sources: LiveSource[] = [];
  class LiveSource extends EventTarget {
    onerror: (() => void) | null = null;
    onopen: (() => void) | null = null;
    constructor(readonly url: string) { super(); sources.push(this); }
    close() {}
  }
  vi.stubGlobal("EventSource", LiveSource);
  let replyToStop!: (response: Response) => void;
  const stopped: object[] = [];
  const existingFetch = fetch;
  const requests = vi.fn((path: string, options?: RequestInit) => {
    if (path.endsWith("/control")) {
      stopped.push(JSON.parse(String(options?.body)));
      return new Promise<Response>(resolve => { replyToStop = resolve; });
    }
    return existingFetch(path, options);
  });
  vi.stubGlobal("fetch", requests);
  active = true;
  activeTurnId = "remote-current";
  await sync();
  expect(new URL(sources[0].url, "http://localhost").searchParams.get("turn_id")).toBe(activeTurnId);
  expect(element.querySelector("textarea")?.disabled).toBe(false);
  await draft("下一条草稿");
  await submit();
  expect(requests.mock.calls.some(([path]) => path.endsWith("/turn"))).toBe(false);

  await act(async () => sources[0].onerror?.());
  expect(element.textContent).toContain("连接中断，正在重连");
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); sources[1].onopen?.(); });
  expect(element.textContent).not.toContain("连接中断，正在重连");
  const stop = element.querySelector<HTMLButtonElement>('button[aria-label="停止"]')!;
  await act(async () => { stop.click(); stop.click(); });
  expect(stopped).toEqual([{ session_id: "original", action: "interrupt", turn_id: activeTurnId }]);
  expect(stop.getAttribute("aria-disabled")).toBe("true");
  expect(element.textContent).toContain("正在请求停止");
  await act(async () => replyToStop(Response.json({ ok: true })));
  expect(element.textContent).toContain("正在停止");
  await act(async () => sources[1].dispatchEvent(new MessageEvent("interrupted", {
    data: JSON.stringify({ turn_id: activeTurnId, summary: "[已停止]" }),
  })));
  expect(element.textContent).not.toContain("正在停止");
  expect(element.querySelector("textarea")?.value).toBe("下一条草稿");
});

it("ignores the previous POST response after the next turn starts", async () => {
  const listeners = new Map<string, (event: MessageEvent) => void>();
  vi.stubGlobal("EventSource", class {
    addEventListener(name: string, listener: (event: MessageEvent) => void) { listeners.set(name, listener); }
    close() {}
  });
  const existingFetch = fetch;
  const respond: ((response: Response) => void)[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string, options?: RequestInit) =>
    path.endsWith("/turn") && options?.method === "POST"
      ? new Promise<Response>(resolve => respond.push(resolve))
      : existingFetch(path, options)));
  const reply = (id: string, summary: string) => ({ session_id: "original", turn_id: id, summary, sections: [] });
  const emitDone = async (id: string, summary: string) => {
    await act(async () => listeners.get("done")?.(new MessageEvent("done", { data: JSON.stringify(reply(id, summary)) })));
  };

  await draft("第一问"); await submit();
  await emitDone("turn-first", "第一条答复");
  await draft("第二问"); await submit();
  await act(async () => respond[0](Response.json(reply("turn-first", "第一条答复"))));
  expect(element.querySelector('button[title="停止"]')).not.toBeNull();
  await emitDone("turn-second", "第二条答复");
  await act(async () => respond[1](Response.json(reply("turn-second", "第二条答复"))));
  expect(rendered().slice(-4)).toEqual(["第一问", "第一条答复", "第二问", "第二条答复"]);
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

it("sends every inline skill in context and restores the highlighted draft after a failed request", async () => {
  vi.stubGlobal('EventSource', class { addEventListener() {} close() {} });
  const existingFetch = fetch;
  const requests: { message: string }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string, options?: RequestInit) => {
    if (path.endsWith("/turn") && options?.method === "POST") {
      requests.push(JSON.parse(options.body as string));
      return new Response("Unavailable", { status: 503 });
    }
    return existingFetch(path, options);
  }));
  const input = "先用 /skill strategy-research 梳理问题，再用 /skill intraday-tech 核对，最后用 /skill strategy-research 汇总。";
  await draft(input);
  expect([...element.querySelectorAll(".skill-composer-highlights mark")].map(item => item.textContent))
    .toEqual(["/skill strategy-research", "/skill intraday-tech", "/skill strategy-research"]);
  await submit();
  expect(requests[0].message).toBe("先用 [请使用 strategy-research 技能] 梳理问题，再用 [请使用 intraday-tech 技能] 核对，最后用 [请使用 strategy-research 技能] 汇总。");
  expect(element.querySelector("textarea")?.value).toBe(input);
  expect(element.querySelectorAll(".skill-composer-highlights mark")).toHaveLength(3);
});

it.each([
  ["learned.review-v2", "/skill learned.review-v2"],
  ["learned.review.", '/skill "learned.review."'],
])("refreshes the slash menu and sends the full learned skill name %s", async (name, token) => {
  vi.stubGlobal("EventSource", class { addEventListener() {} close() {} });
  const existingFetch = fetch;
  const requests: { message: string }[] = [];
  let learned = false;
  const fetchSpy = vi.fn(async (path: string, options?: RequestInit) => {
    if (path === "/api/agent/skills?purpose=reference") {
      return Response.json({ skills: learned ? [{ name, source: "memory_vault", description: "复盘检查" }] : [] });
    }
    if (path.endsWith("/turn") && options?.method === "POST") {
      requests.push(JSON.parse(options.body as string));
      return new Response("Unavailable", { status: 503 });
    }
    return existingFetch(path, options);
  });
  vi.stubGlobal("fetch", fetchSpy);
  await draft("请用 /skill ");
  expect(element.querySelector('[role="option"]')).toBeNull();
  await draft("请用 ");
  learned = true;
  await draft("请用 /skill ");
  const choice = [...element.querySelectorAll('[role="option"]')].find(option => option.textContent?.startsWith(name));
  expect(choice?.textContent).toContain("复盘检查");
  await act(async () => (choice as HTMLButtonElement).click());
  expect(element.querySelector(".skill-composer-highlights mark")?.textContent).toBe(token);
  await draft(`请用 ${token}检查今天的记录。`);
  await submit();
  expect(requests[0].message).toBe(`请用 [请使用 ${name} 技能]检查今天的记录。`);
});

it("offers continuation only for the pending question and preserves an unrelated draft", async () => {
  await draft("稍后再问");
  extraMessages = [{ role: "user", content: "原问题", turn_id: "original-turn" }];
  pending = "original-turn";
  await sync();
  expect(element.textContent).toContain("继续回复");
  pending = undefined;
  extraMessages.push({ role: "assistant", content: "完整答复", turn_id: "original-turn" });
  await sync();
  expect(element.textContent).not.toContain("继续回复");
  expect(rendered().slice(-2)).toEqual(["原问题", "完整答复"]);
  expect(element.querySelector("textarea")?.value).toBe("稍后再问");
});
