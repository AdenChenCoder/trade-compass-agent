import { ComposerTextarea, composerShortcut } from "@/components/ui/ComposerTextarea";
import { AgentWelcome } from "@/components/agent/AgentWelcome";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type Dispatch,
  type FormEvent,
  type SetStateAction,
} from "react";
import { ChevronDown, Loader2, Paperclip, Send, Square, X } from "lucide-react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { toast } from "sonner";
import { ActivityTimeline } from "@/components/agent/ActivityTimeline";
import { ChatMessage } from "@/components/agent/ChatMessage";
import { SessionSidebar, SessionSidebarToggle } from "@/components/agent/SessionSidebar";
import { useSkillSlashMenu } from "@/components/agent/SkillSlashMenu";
import { ComposerHighlights } from "@/components/ui/ComposerHighlights";
import { sendSkillMessage } from "../../../shared/skill-message";
import { Button } from "@/components/ui/button";
import {
  agentStreamUrl,
  ApiError,
  createAgentSession,
  deleteAgentSession,
  fetchAgentSessionMessagePage,
  fetchAgentSessions,
  isSessionNotFoundError,
  patchAgentSessionTitle,
  postAgentControl,
  postAgentTurn,
  type AgentSessionMessagePage,
  type AgentSessionSummary,
  type SessionMessage,
  type TurnAttachment,
} from "@/lib/agent-api";
import {
  isNearMessageListBottom,
  prependUniqueMessages,
  shouldFetchStoredSessionOnMount,
} from "@/lib/agent-session-load";
import {
  clearStoredSessionId,
  getStoredSessionId,
  setStoredSessionId,
} from "@/lib/agent-session-storage";
import type {
  ChatMessage as ChatMessageType,
  TurnActivity,
} from "@/lib/types";
import { filterVisibleSections } from "@/lib/sections";
import {
  createTurnOutcomeRefs,
  hasAssistantPayload,
  hasVisibleAnswerText,
  markAssistantDelivered,
  markTurnSucceeded,
  parseDonePayload,
  resetTurnOutcomeRefs,
  shouldShowGlobalFailure,
  stripErrorsAfterLastUser,
  type TurnOutcomeRefs,
} from "@/lib/turn-outcome";
import { useAgentSSE, type SSEStatus } from "@/hooks/useAgentSSE";
import { cn } from "@/lib/utils";
import { fillHistoryGap } from "../../../shared/session-history";

function nextId(): string {
  return globalThis.crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2, 11)}`;
}

function messageKey(message: ChatMessageType): string {
  return message.turnId ? `${message.role}-${message.turnId}` : message.id;
}

const URL_RE = /https?:\/\/[^\s<>"']+/gi;

function extractUrls(text: string): string[] {
  const matches = text.match(URL_RE);
  if (!matches) return [];
  return [...new Set(matches.map((url) => url.replace(/[.,;:!?)]+$/, "")))];
}

const MESSAGE_PAGE_SIZE = 50;

function messagesFromSession(
  history: SessionMessage[],
  startIndex = 0,
): ChatMessageType[] {
  const result: ChatMessageType[] = [];
  for (let i = 0; i < history.length; i++) {
    const message = history[i];
    const sections = filterVisibleSections(message.sections);
    const toolCalls = message.tool_calls?.length
      ? message.tool_calls.map((tc) => ({ name: tc.name }))
      : undefined;
    if (message.role === "assistant" && !message.content.trim() && sections.length === 0) {
      continue;
    }
    result.push({
      id: `history-${startIndex + i}`,
      role: message.role,
      content: message.content,
      sections: sections.length > 0 ? sections : undefined,
      toolCalls,
      turnId: message.role === "assistant" ? message.turn_id ?? undefined : undefined,
      activity: message.activity ?? undefined,
      timestamp: message.timestamp ? Date.parse(message.timestamp) : Date.now(),
    });
  }
  return result;
}

function readPendingOutput(detail: AgentSessionMessagePage) {
  const turnId = detail.pending_output_turn_id;
  if (!turnId) return null;
  const original = detail.messages.find(
    (message) => message.role === "user" && message.turn_id === turnId,
  );
  return original ? { turnId, message: original.content } : null;
}

function appendTurnError(
  setMessages: Dispatch<SetStateAction<ChatMessageType[]>>,
  message: string,
  activity?: TurnActivity,
) {
  setMessages((prev) => [
    ...prev,
    { id: nextId(), role: "error", content: message, activity, turnId: activity?.turn_id, timestamp: Date.now() },
  ]);
}

type ComposerAttachment = TurnAttachment & { name: string; size: number };

function readFileAttachment(file: File): Promise<ComposerAttachment> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error ?? new Error("读取附件失败"));
    reader.onabort = () => reject(new Error("附件读取已取消"));
    reader.onload = () => {
      if (typeof reader.result !== "string") return reject(new Error("读取附件失败"));
      const binary = file.type.startsWith("image/") || file.type === "application/pdf" || file.name.endsWith(".pdf");
      resolve({ name: file.name, size: file.size, ...(binary
        ? { type: file.type.startsWith("image/") ? "image" : "pdf", content: reader.result.split(",")[1], mime: file.type || "application/pdf" }
        : { type: "text", content: reader.result.slice(0, 50000), mime: file.type || undefined }) });
    };
    if (file.type.startsWith("image/") || file.type === "application/pdf" || file.name.endsWith(".pdf")) reader.readAsDataURL(file);
    else reader.readAsText(file);
  });
}

export function AgentPage() {
  const [messages, setMessages] = useState<ChatMessageType[]>([]);
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  const [input, setInput] = useState("");
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [sessions, setSessions] = useState<AgentSessionSummary[]>([]);
  const [loadingSessions, setLoadingSessions] = useState(true);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const closeSidebar = useCallback(() => setSidebarOpen(false), []);
  const [streaming, setStreaming] = useState(false);
  const [remoteBusy, setRemoteBusy] = useState(false);
  const [pendingOutput, setPendingOutput] = useState<{ turnId: string; message: string } | null>(null);
  const [activity, setActivity] = useState<TurnActivity | null>(null);
  const activityRef = useRef<TurnActivity | null>(null);
  const [attachments, setAttachments] = useState<ComposerAttachment[]>([]);
  const [readingAttachments, setReadingAttachments] = useState(false);
  const attachmentReadRef = useRef(false);
  const attachmentGenerationRef = useRef(0);
  const [nextBefore, setNextBefore] = useState<number | null>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [showNewMessages, setShowNewMessages] = useState(false);
  const [streamStatus, setStreamStatus] = useState<SSEStatus>("disconnected");
  const [stopStatus, setStopStatus] = useState<"requesting" | "stopping" | null>(null);
  const [resumeStream, setResumeStream] = useState<{ sid: string; turnId?: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const skillPicker = useSkillSlashMenu(input, textareaRef, setInput);
  const listRef = useRef<HTMLDivElement>(null);
  const messageContentRef = useRef<HTMLDivElement>(null);
  const sseUrlRef = useRef<string | null>(null);
  const turnOutcomeRef = useRef<TurnOutcomeRefs>(createTurnOutcomeRefs());
  const streamingIdRef = useRef<string | null>(null);
  const streamingContentRef = useRef("");
  const turnIdRef = useRef<string | null>(null);
  const abortTurnRef = useRef<AbortController | null>(null);
  const historyPageAbortRef = useRef<AbortController | null>(null);
  const streamKeyRef = useRef<string | null>(null);
  const stopRequestRef = useRef<symbol | null>(null);
  const followFrameRef = useRef<number | null>(null);
  const resumeWatchdogRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const turnEndedRef = useRef(false);
  const loadingOlderRef = useRef(false);
  const initialScrollPendingRef = useRef(false);
  const prependAnchorRef = useRef<{ scrollHeight: number; scrollTop: number } | null>(null);
  const isNearBottomRef = useRef(true);
  const previousScrollTopRef = useRef(0);
  const [streamingMessage, setStreamingMessage] = useState<ChatMessageType | null>(null);
  const { connect, disconnect, onStatusChange } = useAgentSSE();
  const activeTurnId = activity?.turn_id ?? resumeStream?.turnId ?? (streaming ? turnIdRef.current : null);
  const activeReplySaved = activeTurnId != null && messages.some(message => message.turnId === activeTurnId);
  const stopLabel = stopStatus === "requesting" ? "正在请求停止…" : stopStatus === "stopping" ? "正在停止…" : null;
  const composerStatus = stopLabel ?? (streaming && streamStatus === "reconnecting" ? "连接中断，正在重连…" : null);
  const submitLabel = streaming ? stopLabel ?? "停止" : readingAttachments ? "正在读取附件" : "发送";

  const messageVirtualizer = useVirtualizer({
    count: messages.length,
    getScrollElement: () => listRef.current,
    estimateSize: () => 180,
    overscan: 6,
    getItemKey: (index) => messages[index] ? messageKey(messages[index]) : index,
  });
  const virtualMessages = messageVirtualizer.getVirtualItems();

  const scrollToBottom = useCallback((force = false) => {
    if (force) isNearBottomRef.current = true;
    if (followFrameRef.current !== null) return;
    followFrameRef.current = requestAnimationFrame(() => {
      followFrameRef.current = null;
      if (!isNearBottomRef.current) {
        setShowNewMessages(true);
        return;
      }
      const element = listRef.current;
      if (element) {
        element.scrollTop = element.scrollHeight;
        setShowNewMessages(false);
      }
    });
  }, []);

  const cancelFollowFrame = useCallback(() => {
    if (followFrameRef.current !== null) cancelAnimationFrame(followFrameRef.current);
    followFrameRef.current = null;
  }, []);

  useLayoutEffect(() => {
    const content = messageContentRef.current;
    const scrollport = listRef.current;
    if (!content || !scrollport || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      // Streaming Markdown and virtual rows can grow after the event handler's frame.
      if (isNearBottomRef.current) scrollToBottom();
    });
    observer.observe(content);
    observer.observe(scrollport);
    return () => observer.disconnect();
  }, [scrollToBottom]);

  useLayoutEffect(() => {
    const element = listRef.current;
    if (!element) return;
    if (initialScrollPendingRef.current) {
      initialScrollPendingRef.current = false;
      let frameId = 0;
      let attempts = 0;
      let stableFrames = 0;
      let previousHeight = -1;
      const settleAtBottom = () => {
        element.scrollTop = element.scrollHeight;
        const currentHeight = element.scrollHeight;
        stableFrames = currentHeight === previousHeight ? stableFrames + 1 : 0;
        previousHeight = currentHeight;
        attempts += 1;
        if (stableFrames < 2 && attempts < 20) {
          frameId = requestAnimationFrame(settleAtBottom);
        } else {
          isNearBottomRef.current = true;
          setShowNewMessages(false);
        }
      };
      messageVirtualizer.scrollToIndex(messages.length - 1, { align: "end" });
      frameId = requestAnimationFrame(settleAtBottom);
      return () => cancelAnimationFrame(frameId);
    }
    const anchor = prependAnchorRef.current;
    if (anchor) {
      prependAnchorRef.current = null;
      element.scrollTop = anchor.scrollTop + (element.scrollHeight - anchor.scrollHeight);
    }
  }, [messageVirtualizer, messages.length, sessionId]);

  const refreshSessions = useCallback(async () => {
    try {
      const list = await fetchAgentSessions(30);
      setSessions(list.sessions);
    } catch (err) {
      toast.error(
        err instanceof ApiError ? err.message : "加载对话列表失败",
      );
    } finally {
      setLoadingSessions(false);
    }
  }, []);

  useEffect(() => {
    void refreshSessions();
  }, [refreshSessions]);

  useEffect(() => {
    onStatusChange(setStreamStatus);
    return () => {
      onStatusChange(null);
      disconnect();
      cancelFollowFrame();
    };
  }, [cancelFollowFrame, disconnect, onStatusChange]);

  const clearMissingStoredSession = useCallback(() => {
    clearStoredSessionId();
    setPendingOutput(null);
    setSessionId(null);
    setMessages([]);
    setNextBefore(null);
    setLoadingHistory(false);
  }, []);

  useEffect(() => {
    if (!sessionId || streaming || loadingHistory || loadingOlder) return;
    let cancelled = false;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function sync() {
      try {
        if (document.visibilityState === "visible") {
          const latest = await fetchAgentSessionMessagePage(sessionId!, { limit: MESSAGE_PAGE_SIZE, signal: controller.signal });
          if (cancelled) return;
          const history = messagesRef.current.filter(message => /^history-\d+$/.test(message.id));
          const lastHistory = history[history.length - 1];
          const previousEnd = lastHistory ? Number(lastHistory.id.slice("history-".length)) + 1 : undefined;
          const detail = await fillHistoryGap(latest, previousEnd,
            before => fetchAgentSessionMessagePage(sessionId!, { limit: MESSAGE_PAGE_SIZE, before, signal: controller.signal }),
            controller.signal);
          if (cancelled) return;
          setPendingOutput(readPendingOutput(detail));
          setRemoteBusy(!!detail.has_active_turn);
          if (detail.has_active_turn) {
            turnEndedRef.current = false;
            resetTurnOutcomeRefs(turnOutcomeRef.current);
            setStreaming(true);
            setResumeStream({ sid: detail.session_id, turnId: detail.active_turn_id ?? undefined });
          }
          const prefix = messagesRef.current.filter(message => {
              const index = /^history-(\d+)$/.exec(message.id);
              return index !== null && Number(index[1]) < detail.page.start_index;
          });
          const merged = [...prefix, ...messagesFromSession(detail.messages, detail.page.start_index)];
          setMessages(previous => {
            // Failed submissions are local UI state, not part of the transcript.
            const persistedTurns = new Set(merged.map(message => message.turnId).filter(Boolean));
            const withErrors = [...merged, ...previous.filter(message =>
              message.role === "error" && !persistedTurns.has(message.turnId))];
            return JSON.stringify(previous) === JSON.stringify(withErrors) ? previous : withErrors;
          });
          if (prefix.length === 0) setNextBefore(detail.page.next_before);
        }
      } catch { /* Keep the last visible history while disconnected. */ }
      finally { if (!cancelled) timer = setTimeout(() => void sync(), 2000); }
    }
    timer = setTimeout(() => void sync(), 2000);
    return () => { cancelled = true; controller.abort(); clearTimeout(timer); };
  }, [sessionId, streaming, loadingHistory, loadingOlder]);

  useEffect(() => {
    const timer = setInterval(() => { if (document.visibilityState === "visible") void refreshSessions(); }, 5000);
    return () => clearInterval(timer);
  }, [refreshSessions]);

  useEffect(() => {
    const storedSessionId = getStoredSessionId();
    if (!shouldFetchStoredSessionOnMount(storedSessionId)) {
      return;
    }

    setLoadingHistory(true);
    let cancelled = false;
    const controller = new AbortController();
    historyPageAbortRef.current = controller;
    void (async () => {
      try {
        const detail = await fetchAgentSessionMessagePage(storedSessionId, {
          limit: MESSAGE_PAGE_SIZE,
          signal: controller.signal,
        });
        if (cancelled) return;
        initialScrollPendingRef.current = true;
        setSessionId(detail.session_id);
        setPendingOutput(readPendingOutput(detail));
        setMessages(messagesFromSession(detail.messages, detail.page.start_index));
        setNextBefore(detail.page.next_before);
        if (detail.has_active_turn) {
          setRemoteBusy(true);
          setStreaming(true);
          setResumeStream({ sid: detail.session_id, turnId: detail.active_turn_id ?? undefined });
        }
      } catch (err) {
        if (cancelled) return;
        if (isSessionNotFoundError(err)) {
          clearMissingStoredSession();
          return;
        }
        toast.error(
          err instanceof ApiError ? err.message : "加载对话历史失败",
        );
      } finally {
        if (!cancelled) setLoadingHistory(false);
      }
    })();

    return () => {
      cancelled = true;
      controller.abort();
      if (historyPageAbortRef.current === controller) {
        historyPageAbortRef.current = null;
      }
    };
  }, [clearMissingStoredSession]);

  const addFileAttachments = useCallback(async (files: File[]) => {
    if (attachmentReadRef.current || !files.length) return;
    attachmentReadRef.current = true;
    const generation = ++attachmentGenerationRef.current;
    setReadingAttachments(true);
    try {
      const batch = await Promise.all(files.map(readFileAttachment));
      if (generation === attachmentGenerationRef.current) setAttachments(prev => [...prev, ...batch]);
    } catch {
      if (generation === attachmentGenerationRef.current) toast.error("读取附件失败，请重新选择。");
    } finally {
      if (generation === attachmentGenerationRef.current) {
        attachmentReadRef.current = false;
        setReadingAttachments(false);
      }
    }
  }, []);

  const clearLiveTurn = useCallback(() => {
    activityRef.current = null;
    stopRequestRef.current = null;
    setStopStatus(null);
    streamingIdRef.current = null;
    streamingContentRef.current = "";
    setActivity(null);
    setStreamingMessage(null);
  }, []);

  const settleTurn = useCallback((
    data: Record<string, unknown>,
    interrupted = false,
    receipt?: TurnActivity | null,
  ) => {
    if (turnEndedRef.current) return;
    turnEndedRef.current = true;
    const { ok, summary, sections } = parseDonePayload(data);
    const turnId = typeof data.turn_id === "string" ? data.turn_id : turnIdRef.current ?? undefined;
    const latest = receipt ?? activityRef.current;
    const completedActivity = latest && latest.outcome !== "running" ? latest : undefined;
    const content = summary || streamingContentRef.current;
    const visible = filterVisibleSections(sections);
    if (hasAssistantPayload(content, visible)) {
      markAssistantDelivered(turnOutcomeRef.current);
      if (ok) markTurnSucceeded(turnOutcomeRef.current);
      const message: ChatMessageType = {
        id: streamingIdRef.current ?? nextId(),
        turnId,
        role: "assistant",
        content,
        sections: visible.length ? visible : undefined,
        activity: completedActivity,
        timestamp: Date.now(),
      };
      setMessages(previous => {
        const messages = stripErrorsAfterLastUser(previous);
        return turnId && messages.some(saved => saved.turnId === turnId) ? messages : [...messages, message];
      });
    } else if (shouldShowGlobalFailure(turnOutcomeRef.current, "done", { ok, summary, sections })) {
      appendTurnError(setMessages, "Agent 执行失败", completedActivity);
    }
    if (interrupted) {
      markTurnSucceeded(turnOutcomeRef.current);
      toast.message("已停止");
    }
    sseUrlRef.current = null;
    clearLiveTurn();
    setStreaming(false);
    setRemoteBusy(false);
    setResumeStream(null);
    scrollToBottom();
  }, [clearLiveTurn, scrollToBottom]);

  const setupSSE = useCallback((sid: string, identity: { streamKey?: string; turnId?: string }) => {
    const url = agentStreamUrl(sid, identity);
    if (url === sseUrlRef.current) return;
    sseUrlRef.current = url;

    const showAnswer = (data: Record<string, unknown>, replace: boolean) => {
      const chunk = typeof data.text === "string" ? data.text : "";
      if (!chunk || data.final === true) return;
      streamingContentRef.current = replace ? chunk : streamingContentRef.current + chunk;
      if (!hasVisibleAnswerText(streamingContentRef.current)) return;
      streamingIdRef.current ??= nextId();
      setStreamingMessage({
        id: streamingIdRef.current,
        role: "assistant",
        turnId: turnIdRef.current ?? undefined,
        content: streamingContentRef.current,
        timestamp: Date.now(),
        streaming: true,
      });
      scrollToBottom();
    };
    connect(url, {
      turn_started: (data) => {
        if (typeof data.turn_id === "string") turnIdRef.current = data.turn_id;
      },
      activity: (data) => {
        if (typeof data.turn_id !== "string" || typeof data.revision !== "number" || !Array.isArray(data.entries)) return;
        const snapshot = data as unknown as TurnActivity;
        const previous = activityRef.current;
        if (previous?.turn_id === snapshot.turn_id && previous.revision >= snapshot.revision) return;
        turnIdRef.current = snapshot.turn_id;
        activityRef.current = snapshot;
        setActivity(snapshot);
        scrollToBottom();
      },
      delta: data => showAnswer(data, false),
      answer_snapshot: data => showAnswer(data, true),
      reply_saved: (data) => {
        const { summary, sections } = parseDonePayload(data);
        const turnId = typeof data.turn_id === "string" ? data.turn_id : turnIdRef.current;
        if (!turnId || !hasAssistantPayload(summary, sections)) return;
        turnIdRef.current = turnId;
        const savedActivity = data.activity as TurnActivity | undefined;
        const visible = filterVisibleSections(sections);
        const saved: ChatMessageType = {
          id: streamingIdRef.current ?? nextId(),
          turnId,
          role: "assistant",
          content: summary,
          sections: visible.length ? visible : undefined,
          activity: savedActivity ?? undefined,
          timestamp: Date.now(),
        };
        markAssistantDelivered(turnOutcomeRef.current);
        streamingContentRef.current = summary;
        setStreamingMessage(null);
        setRemoteBusy(true);
        setMessages(previous => previous.some(message => message.turnId === turnId)
          ? previous : [...stripErrorsAfterLastUser(previous), saved]);
        scrollToBottom();
      },
      done: (data) => settleTurn(data),
      interrupted: (data) => settleTurn(data, true),
      error: (data) => {
        if (shouldShowGlobalFailure(turnOutcomeRef.current, "sse_error", data)) {
          appendTurnError(setMessages, String(data.message ?? data.detail ?? "Agent 执行失败"),
            activityRef.current ?? undefined);
        }
        turnEndedRef.current = true;
        sseUrlRef.current = null;
        clearLiveTurn();
        setStreaming(false);
        setRemoteBusy(false);
        setResumeStream(null);
      },
    });
  }, [clearLiveTurn, connect, scrollToBottom, settleTurn]);

  useEffect(() => {
    if (!resumeStream) return;
    const { sid, turnId } = resumeStream;
    turnIdRef.current = turnId ?? null;
    streamKeyRef.current = null;
    setupSSE(sid, { turnId });
    const controller = new AbortController();
    const checkHistory = async () => {
      try {
        const detail = await fetchAgentSessionMessagePage(sid, {
          limit: MESSAGE_PAGE_SIZE,
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        const stillFollowing = detail.has_active_turn && (!turnId || detail.active_turn_id === turnId);
        if (!stillFollowing) {
          setPendingOutput(readPendingOutput(detail));
          setMessages(previous => {
            const earlier = previous.filter(message => {
              const index = /^history-(\d+)$/.exec(message.id);
              return index !== null && Number(index[1]) < detail.page.start_index;
            });
            return [...earlier, ...messagesFromSession(detail.messages, detail.page.start_index)];
          });
          if (detail.has_active_turn && detail.active_turn_id) {
            clearLiveTurn();
            turnEndedRef.current = false;
            resetTurnOutcomeRefs(turnOutcomeRef.current);
            setResumeStream({ sid, turnId: detail.active_turn_id });
            return;
          }
          sseUrlRef.current = null;
          disconnect();
          setStreaming(false);
          setRemoteBusy(false);
          clearLiveTurn();
          setResumeStream(null);
          return;
        }
      } catch { /* The stream can still recover independently of this read. */ }
      if (!controller.signal.aborted) resumeWatchdogRef.current = setTimeout(() => void checkHistory(), 8000);
    };
    resumeWatchdogRef.current = setTimeout(() => void checkHistory(), 8000);

    return () => {
      controller.abort();
      if (resumeWatchdogRef.current) {
        clearTimeout(resumeWatchdogRef.current);
        resumeWatchdogRef.current = null;
      }
    };
  }, [clearLiveTurn, disconnect, resumeStream, setupSSE]);

  const handleStop = useCallback(async () => {
    if (!streaming || !sessionId || stopRequestRef.current) return;
    const turnId = turnIdRef.current;
    const streamKey = streamKeyRef.current;
    if (!turnId && !streamKey) return;
    const request = Symbol();
    stopRequestRef.current = request;
    setStopStatus("requesting");
    try {
      await postAgentControl({
        session_id: sessionId,
        action: "interrupt",
        turn_id: turnId ?? undefined,
        stream_key: streamKey ?? undefined,
      });
      if (stopRequestRef.current === request) setStopStatus("stopping");
    } catch {
      if (stopRequestRef.current === request) {
        stopRequestRef.current = null;
        setStopStatus(null);
        toast.warning("暂未确认停止，仍在接收本轮状态");
      }
    }
  }, [sessionId, streaming]);

  const submitTurn = async (resume?: { turnId: string; message: string }) => {
    const originalInput = resume?.message ?? input.trim();
    if (!originalInput || streaming || remoteBusy || attachmentReadRef.current) return;
    const text = resume ? originalInput : sendSkillMessage(originalInput);

    const urlAttachments = extractUrls(text).map((url) => ({ type: "url" as const, url }));
    const existingUrls = new Set(
      attachments.filter((a) => a.type === "url" && a.url).map((a) => a.url),
    );
    const mergedAttachments = [
      ...attachments.map(({ name: _name, size: _size, ...attachment }) => attachment),
      ...urlAttachments.filter((a) => a.url && !existingUrls.has(a.url)),
    ];
    const turnAttachments = mergedAttachments.length > 0 ? mergedAttachments : undefined;

    if (resume) {
      setMessages(stripErrorsAfterLastUser);
    } else {
      setInput("");
      setAttachments([]);
      setMessages((prev) => [
        ...prev.filter(message => message.role !== "error"),
        { id: nextId(), role: "user", content: text, timestamp: Date.now() },
      ]);
    }
    setStreaming(true);
    clearLiveTurn();
    resetTurnOutcomeRefs(turnOutcomeRef.current);
    turnEndedRef.current = false;
    turnIdRef.current = null;
    const abortController = new AbortController();
    abortTurnRef.current = abortController;
    scrollToBottom(true);

    try {
      let sid = sessionId;
      if (!sid) {
        const created = await createAgentSession();
        if (abortController.signal.aborted || abortTurnRef.current !== abortController) return;
        sid = created.session_id;
        setSessionId(sid);
        setStoredSessionId(sid);
      }
      const streamKey = nextId();
      streamKeyRef.current = streamKey;
      setupSSE(sid, { streamKey });

      const response = await postAgentTurn(
        {
          message: text,
          session_id: sid,
          attachments: resume ? undefined : turnAttachments,
          resume_turn_id: resume?.turnId,
          stream_key: streamKey,
        },
        { signal: abortController.signal },
      );

      if (abortController.signal.aborted || abortTurnRef.current !== abortController) return;

      setSessionId(response.session_id);
      setStoredSessionId(response.session_id);
      if (response.turn_id) {
        turnIdRef.current = response.turn_id;
      }
      void refreshSessions();

      setPendingOutput(null);
      settleTurn({ ...response, ok: true }, response.interrupted, response.activity);
      disconnect();
    } catch (err) {
      if (abortController.signal.aborted || abortTurnRef.current !== abortController) return;
      if (!shouldShowGlobalFailure(turnOutcomeRef.current, "http")) return;
      if (!resume) {
        setInput(current => current.trim() ? current : originalInput);
        setAttachments(current => current.length ? current : attachments);
      }
      setStreaming(false);
      sseUrlRef.current = null;
      disconnect();
      const failedActivity = activityRef.current?.outcome === "failed" ? activityRef.current : undefined;
      clearLiveTurn();
      const msg =
        err instanceof ApiError
          ? err.status === 503
            ? err.message
            : err.status === 502
              ? err.message || "Agent 执行失败，请稍后重试"
              : err.status >= 500
                ? err.message || `服务错误 (${err.status})`
                : err.message
          : err instanceof Error
            ? err.message
            : "发送失败";
      toast.error(msg);
      if (!turnEndedRef.current) appendTurnError(setMessages, msg, failedActivity);
    }
  };

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    void submitTurn();
  };

  const resetChatState = useCallback(() => {
    disconnect();
    cancelFollowFrame();
    sseUrlRef.current = null;
    streamKeyRef.current = null;
    setResumeStream(null);
    setPendingOutput(null);
    setMessages([]);
    setInput("");
    setAttachments([]);
    attachmentGenerationRef.current++;
    attachmentReadRef.current = false;
    setReadingAttachments(false);
    clearLiveTurn();
    setStreaming(false);
    setRemoteBusy(false);
    setNextBefore(null);
    setLoadingOlder(false);
    setShowNewMessages(false);
    loadingOlderRef.current = false;
    historyPageAbortRef.current?.abort();
    historyPageAbortRef.current = null;
    initialScrollPendingRef.current = false;
    prependAnchorRef.current = null;
    isNearBottomRef.current = true;
    previousScrollTopRef.current = 0;
    resetTurnOutcomeRefs(turnOutcomeRef.current);
    turnIdRef.current = null;
    setLoadingHistory(false);
  }, [cancelFollowFrame, clearLiveTurn, disconnect]);

  const handleNewChat = () => {
    abortTurnRef.current?.abort();
    clearStoredSessionId();
    setSessionId(null);
    resetChatState();
    setSidebarOpen(false);
  };

  const handleSelectSession = async (targetId: string) => {
    if (targetId === sessionId) {
      setSidebarOpen(false);
      return;
    }
    abortTurnRef.current?.abort();
    resetChatState();
    setLoadingHistory(true);
    setSidebarOpen(false);
    const controller = new AbortController();
    historyPageAbortRef.current = controller;
    try {
      const detail = await fetchAgentSessionMessagePage(targetId, {
        limit: MESSAGE_PAGE_SIZE,
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      initialScrollPendingRef.current = true;
      setSessionId(detail.session_id);
      setStoredSessionId(detail.session_id);
      setPendingOutput(readPendingOutput(detail));
      setMessages(messagesFromSession(detail.messages, detail.page.start_index));
      setNextBefore(detail.page.next_before);
      if (detail.has_active_turn) {
        setRemoteBusy(true);
        turnEndedRef.current = false;
        setStreaming(true);
        setResumeStream({ sid: detail.session_id, turnId: detail.active_turn_id ?? undefined });
      }
    } catch (err) {
      if (controller.signal.aborted) return;
      if (isSessionNotFoundError(err)) {
        clearMissingStoredSession();
        void refreshSessions();
        toast.error("对话不存在或已删除");
        return;
      }
      toast.error(
        err instanceof ApiError ? err.message : "加载对话历史失败",
      );
    } finally {
      if (historyPageAbortRef.current === controller) {
        historyPageAbortRef.current = null;
        setLoadingHistory(false);
      }
    }
  };

  const loadOlderMessages = useCallback(async () => {
    if (!sessionId || nextBefore == null || loadingOlderRef.current) return;
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    const controller = new AbortController();
    historyPageAbortRef.current = controller;
    try {
      const detail = await fetchAgentSessionMessagePage(sessionId, {
        limit: MESSAGE_PAGE_SIZE,
        before: nextBefore,
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      const element = listRef.current;
      if (element) {
        prependAnchorRef.current = {
          scrollHeight: element.scrollHeight,
          scrollTop: element.scrollTop,
        };
      }
      const older = messagesFromSession(detail.messages, detail.page.start_index);
      setMessages((current) => prependUniqueMessages(current, older));
      setNextBefore(detail.page.next_before);
    } catch (err) {
      if (!controller.signal.aborted) {
        toast.error(err instanceof ApiError ? err.message : "加载更早消息失败");
      }
    } finally {
      if (historyPageAbortRef.current === controller) {
        historyPageAbortRef.current = null;
        loadingOlderRef.current = false;
        setLoadingOlder(false);
      }
    }
  }, [nextBefore, sessionId]);

  const handleMessageScroll = useCallback(
    (event: React.UIEvent<HTMLDivElement>) => {
      const element = event.currentTarget;
      const movedUp = element.scrollTop < previousScrollTopRef.current - 1;
      previousScrollTopRef.current = element.scrollTop;
      const nearBottom = isNearMessageListBottom(
        element.scrollHeight,
        element.scrollTop,
        element.clientHeight,
      );
      if (nearBottom) {
        isNearBottomRef.current = true;
        setShowNewMessages(false);
      } else if (movedUp) {
        // A resize can increase the distance to the bottom without a reader scroll.
        isNearBottomRef.current = false;
      }
      if (element.scrollTop <= 120) {
        void loadOlderMessages();
      }
    },
    [loadOlderMessages],
  );

  const handleDeleteSession = async (targetId: string) => {
    if (streaming) return;
    try {
      await deleteAgentSession(targetId);
      if (targetId === sessionId) {
        clearStoredSessionId();
        resetChatState();
        setSessionId(null);
      }
      void refreshSessions();
    } catch (err) {
      toast.error(
        err instanceof ApiError ? err.message : "删除对话失败",
      );
    }
  };

  const handleRenameSession = useCallback(
    async (targetId: string, title: string) => {
      if (streaming) return;
      try {
        await patchAgentSessionTitle(targetId, title);
        void refreshSessions();
      } catch (err) {
        toast.error(
          err instanceof ApiError ? err.message : "重命名对话失败",
        );
        throw err;
      }
    },
    [refreshSessions, streaming],
  );

  return (
    <div className="agent-workspace flex min-h-0 flex-1 overflow-hidden">
      <SessionSidebar
        sessions={sessions}
        activeSessionId={sessionId}
        loading={loadingSessions}
        streaming={streaming}
        mobileOpen={sidebarOpen}
        onMobileClose={closeSidebar}
        onNewChat={() => void handleNewChat()}
        onSelectSession={(id) => void handleSelectSession(id)}
        onDeleteSession={(id) => void handleDeleteSession(id)}
        onRenameSession={handleRenameSession}
      />

      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
      <div
        ref={listRef}
        data-testid="agent-message-list"
        aria-label="对话消息"
        tabIndex={0}
        onScroll={handleMessageScroll}
        onWheel={event => {
          if (event.deltaY < 0 && event.currentTarget.scrollTop > 0) isNearBottomRef.current = false;
        }}
        className="agent-message-scroll min-h-0 flex-1 overflow-y-auto focus-visible:outline focus-visible:-outline-offset-2 focus-visible:outline-ring"
      >
        <div ref={messageContentRef} className="mx-auto flex max-w-3xl flex-col gap-4">
          <div className="flex justify-end md:hidden">
            <SessionSidebarToggle
              onClick={() => setSidebarOpen(true)}
              disabled={streaming}
            />
          </div>

          {loadingHistory ? (
            <div className="flex items-center justify-center gap-2 py-8 text-sm text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" />
              加载对话历史…
            </div>
          ) : null}

          {messages.length === 0 && !streaming && !loadingHistory ? (
            <AgentWelcome showPrompts={!input && attachments.length === 0 && !readingAttachments} onPrompt={(prompt) => { setInput(prompt); textareaRef.current?.focus(); }} />
          ) : null}

          {loadingOlder ? (
            <div className="sticky top-2 z-10 flex justify-center">
              <span className="flex items-center gap-2 rounded-full border bg-background/95 px-3 py-1 text-xs text-muted-foreground shadow-sm">
                <Loader2 className="h-3 w-3 animate-spin" /> 加载更早消息…
              </span>
            </div>
          ) : null}

          {messages.length > 0 ? (
            <div
              data-testid="agent-message-virtual-space"
              className="relative w-full"
              style={{ height: messageVirtualizer.getTotalSize() }}
            >
              {virtualMessages.map((virtualMessage) => {
                const message = messages[virtualMessage.index];
                if (!message) return null;
                return (
                  <div
                    key={messageKey(message)}
                    ref={messageVirtualizer.measureElement}
                    data-index={virtualMessage.index}
                    data-message-index={virtualMessage.index}
                    className="absolute left-0 top-0 w-full pb-4"
                    style={{ transform: `translateY(${virtualMessage.start}px)` }}
                  >
                    {message.activity ? <ActivityTimeline activity={message.activity} /> : null}
                    <ChatMessage message={message} />
                  </div>
                );
              })}
            </div>
          ) : null}

          {streaming && !activeReplySaved ? (
            <div className="space-y-3">
              <ActivityTimeline activity={activity} running />
              {streamingMessage ? <ChatMessage message={streamingMessage} /> : null}
            </div>
          ) : null}

          {showNewMessages ? (
            <div className="sticky bottom-2 z-20 flex justify-center">
              <Button
                type="button"
                size="sm"
                variant="secondary"
                className="rounded-full shadow-md"
                onClick={() => {
                  listRef.current?.focus({ preventScroll: true });
                  scrollToBottom(true);
                }}
              >
                <ChevronDown aria-hidden="true" className="mr-1 h-4 w-4" /> {streaming ? "查看最新进展" : "查看新消息"}
              </Button>
            </div>
          ) : null}
        </div>
      </div>

      <form
        onSubmit={handleSubmit}
        className="agent-composer shrink-0"
      >
        <div className="mx-auto max-w-3xl">
          <div
            className={cn(
              "composer-surface relative",
            )}
          >
            {skillPicker.menu}
            {readingAttachments ? <p role="status" className="px-3 pt-2 text-xs text-muted-foreground">正在读取附件…</p> : null}
            {attachments.length > 0 ? (
              <ul className="flex flex-wrap gap-2 border-b px-3 py-2">
                {attachments.map((att, i) => (
                  <li
                    key={`${att.type}-${i}`}
                    className="flex items-center gap-1 rounded-md border bg-muted/40 px-2 py-1 text-xs"
                  >
                    <span className="max-w-[200px] truncate">
                      {att.name} · {att.size < 1024 ? `${att.size} B` : att.size < 1024 ** 2 ? `${(att.size / 1024).toFixed(1)} KB` : `${(att.size / 1024 ** 2).toFixed(1)} MB`}
                    </span>
                    <button
                      type="button"
                      className="text-muted-foreground hover:text-foreground"
                      onClick={() => setAttachments((prev) => prev.filter((_, idx) => idx !== i))}
                      aria-label={`移除附件 ${att.name}`}
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </li>
                ))}
              </ul>
            ) : null}

            <div className="composer-fields">
              <input
                ref={fileInputRef}
                type="file"
                accept="image/*,.txt,.md,.csv,.json,.pdf"
                className="hidden"
                multiple
                onChange={(e) => {
                  const files = e.target.files;
                  if (!files) return;
                  void addFileAttachments(Array.from(files));
                  e.target.value = "";
                }}
              />
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="composer-attachment shrink-0 text-muted-foreground hover:text-foreground"
                disabled={streaming || readingAttachments}
                onClick={() => fileInputRef.current?.click()}
                title="添加附件"
              >
                <Paperclip className="h-4 w-4" /><span>附件</span>
              </Button>

              {pendingOutput && !streaming && !remoteBusy ? (
                <Button type="button" variant="ghost" onClick={() => void submitTurn(pendingOutput)}>
                  继续回复
                </Button>
              ) : null}
              <div className="skill-composer-field">
                <ComposerHighlights className="skill-composer-highlights" input={textareaRef} text={input} ranges={skillPicker.ranges} />
                <ComposerTextarea
                  {...skillPicker.inputProps}
                  ref={textareaRef}
                  value={input}
                  onChange={(event) => {
                    setInput(event.currentTarget.value);
                    skillPicker.search(event.currentTarget);
                  }}
                  submitOnEnter={!remoteBusy}
                  onPaste={(e) => {
                    const items = e.clipboardData?.items;
                    if (!items) return;
                    const files = Array.from(items).flatMap(item => item.kind === "file" ? [item.getAsFile()].filter((file): file is File => file !== null) : []);
                    if (files.length) {
                      e.preventDefault();
                      void addFileAttachments(files);
                    }
                  }}
                  aria-label="消息"
                  name="message"
                  autoComplete="off"
                  placeholder={remoteBusy ? "本轮仍在进行，可以先写下一条…" : "输入问题，可粘贴链接或添加附件…"}
                  disabled={streaming && !remoteBusy}
                  className={cn(
                    "max-h-40 min-h-[2.5rem] flex-1 resize-none bg-transparent px-1 py-2 text-sm",
                    "placeholder:text-muted-foreground focus-visible:outline-none",
                    "disabled:cursor-not-allowed disabled:opacity-50",
                  )}
                />
              </div>

              <Button
                type={streaming ? "button" : "submit"}
                size="icon"
                className="composer-submit shrink-0 aria-disabled:cursor-wait"
                disabled={!streaming && (!input.trim() || remoteBusy || readingAttachments)}
                aria-disabled={stopStatus !== null || undefined}
                aria-label={submitLabel}
                title={submitLabel}
                onClick={streaming ? () => void handleStop() : undefined}
              >
                {stopStatus ? (
                  <Loader2 aria-hidden="true" className="h-4 w-4 motion-safe:animate-spin" />
                ) : streaming ? (
                  <Square aria-hidden="true" className="h-4 w-4 fill-current" />
                ) : (
                  <Send className="h-4 w-4" />
                )}
              </Button>
            </div>
          </div>
          <div className="composer-hint">
            <span role="status">{composerStatus}</span>
            {!composerStatus ? (remoteBusy ? "本轮结束后可发送草稿" : attachments.length > 0 && !input.trim()
              ? "请填写你希望如何分析附件" : `${composerShortcut} · / 选择技能`) : null}
          </div>
        </div>
      </form>
      </div>
    </div>
  );
}
