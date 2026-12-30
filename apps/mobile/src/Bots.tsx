import { BotMentionHighlights, BotSpecialistLabel, useBotSpecialistPicker } from '../../shared/BotSpecialistPicker';
import { botMentionText } from '../../shared/bot-specialist';
import '../../shared/bot-specialist.css';
import { executionLabels } from '../../shared/execution-labels';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { api, browserBotAttachments, RequestError } from './native';
import { Markdown, type ReportRun } from './Markdown';
import { Icon } from './Icon';
import { BotDiscovery, type StudyTarget } from './BotDiscovery';
import { researchTarget as targetFromNotice } from '../../shared/research-notice';
import { BotRunReport } from './BotRunReport';
import { BotAttentionCard, BotConditionalOrders, BotConversationAttention, BotDelegationReceipt, LabSummary } from '../../shared/BotAttentionCard';
import { BotLiveActivity } from '../../shared/BotLiveActivity';
import { BotQuestionReply } from '../../shared/BotQuestionReply';
import { useBotQuestionDraft } from '../../shared/use-bot-question-draft';
import { BotArtifactReference } from '../../shared/BotArtifactReference';
import { BotFollowupReplay } from '../../shared/BotFollowupReplay';
import { BotObservationReplay, isBotObservationTrigger } from '../../shared/BotObservationReplay';
import { BotWhyPanel, type WhySelection } from '../../shared/BotWhyPanel';
import { BotModelCooldown } from '../../shared/BotModelCooldown';
import { BotRetryNotice } from '../../shared/BotRetryNotice';
import { BotDecisions } from '../../shared/BotDecisions';
import { latestTimestampMs, sortByRecency } from '../../shared/recency';
import { botAttachmentAccept, botAttachmentLimit, readBotAttachments } from '../../shared/bot-attachments';
import {
  attentionAnchor,
  conversationWarnings,
  focusAttention,
  isConversationAttention,
  latestQuestion,
  questionReply,
  timeline,
  triggerLabel,
  workOutcomeLabel,
  type Attention,
  type BotNotificationTarget,
  type Lab,
} from '../../shared/bot-attention';
import { BotResearchSeries } from '../../shared/BotResearchSeries';
import '../../shared/bot-attention.css';
import type { Bot, Snapshot } from '../../web/src/lib/bot-api';
import {
  acknowledgeAttachmentDraft,
  updateRejectedSpecialist,
  botDraftPrefix,
  loadAttachmentDraft,
  saveAttachmentDraft,
  type AttachmentDraft,
  type AttachmentDraftKey,
} from './bot-draft-attachments';

const status = (state: string) =>
  (
    {
      ...executionLabels,
      queued: '已收到',
      active: '进行中',
      waiting_input: '等你回复',
      waiting_source: '等待资料',
      waiting_specialist: '等待专员研究',
      paused: '已暂停',
      cancelled: '已停止',
      archived: '已归档',
    } as Record<string, string>
  )[state] ?? state;

const errorText = (error: unknown) => (error instanceof Error ? error.message : '暂时无法连接电脑');

const mobilePrompts = [
  '帮我核对当前模拟持仓与可用现金',
  '帮我盯着持仓股票的重大公告',
  '在独立实验模拟仓里验证一条策略假设',
];

export function Bots({
  computerId,
  target,
  onTargetOpened,
}: {
  computerId: string;
  target?: BotNotificationTarget | null;
  onTargetOpened?: () => void;
}) {
  const [roster, setRoster] = useState<Bot[] | null>(null);
  const [primary, setPrimary] = useState<string | null>(null);
  const [seat, setSeat] = useState<string | null>(() => new URLSearchParams(location.search).get('bot'));
  const [view, setView] = useState<Snapshot | null>(null);
  const [receiptRequest, setReceiptRequest] = useState<{ botId: string; requestId: string } | null>(null);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const refresh = () => setRevision(value => value + 1);
  const selected = target?.bot_id ?? seat ?? primary;
  const activeView = view?.bot.id === selected ? view : null;
  const receiptRequestId = receiptRequest?.botId === selected ? receiptRequest?.requestId : undefined;

  useEffect(() => {
    let active = true;
    api<Bot[]>('bots')
      .then(value => {
        if (!active) return;
        setRoster(value);
        setPrimary(value.find(bot => bot.is_primary)?.id ?? null);
        setError('');
      })
      .catch(err => {
        if (active) setError(errorText(err));
      });
    return () => {
      active = false;
    };
  }, [revision]);

  useEffect(() => {
    if (!selected) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const query = receiptRequestId ? `?message_request_id=${encodeURIComponent(receiptRequestId)}` : '';
        const result = await api<Snapshot>(`bots/${selected}${query}`);
        if (active) {
          setView(result);
          setError('');
        }
      } catch (err) {
        if (active) setError(errorText(err));
      } finally {
        if (active) timer = setTimeout(() => void poll(), 3000);
      }
    }
    void poll();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [selected, revision, receiptRequestId]);

  return (
    <section className="mobile-bots" aria-label="我的 Bot">
      {activeView ? (
        <MobileBot
          key={activeView.bot.id}
          view={activeView}
          roster={roster ?? []}
          readError={error}
          computerId={computerId}
          refresh={refresh}
          targetId={target?.attention_id}
          targetObservation={target?.observation_event_id}
          onReceiptRequest={setReceiptRequest}
          onTargetOpened={() => {
            setSeat(selected);
            onTargetOpened?.();
          }}
          select={id => {
            onTargetOpened?.();
            setSeat(id);
            setError('');
          }}
        />
      ) : error ? (
        <div role="alert" className="notice error mobile-bot-error-card">
          <p>{error}</p>
          <div className="mobile-bot-error-actions">
            <button className="secondary" onClick={refresh}>
              重试
            </button>
            {target ? (
              <button className="secondary" onClick={onTargetOpened}>
                返回我的 Bot
              </button>
            ) : null}
          </div>
        </div>
      ) : selected || roster === null ? (
        <div className="read-state" role="status">
          正在读取对话…
          <div className="read-placeholder" aria-hidden="true">
            <span />
            <span />
          </div>
        </div>
      ) : roster.length ? (
        <div className="session-list">
          {roster.map(bot => (
            <button key={bot.id} onClick={() => setSeat(bot.id)}>
              <span className="session-icon">{bot.spec.name.slice(0, 1)}</span>
              <div>
                <h3>{bot.spec.name}</h3>
                <p>{bot.spec.instructions || '打开对话'}</p>
              </div>
              <Icon name="chevron" />
            </button>
          ))}
        </div>
      ) : (
        <div className="empty">
          <Icon name="bot" />
          <h3>还没有 Bot</h3>
          <p>在电脑工作台打开「我的 Bot」后，即可从这里继续对话和处理待确认事项。</p>
        </div>
      )}
    </section>
  );
}

function MobileBot({
  view,
  roster,
  readError,
  computerId,
  refresh,
  select,
  targetId,
  targetObservation,
  onTargetOpened,
  onReceiptRequest,
}: {
  view: Snapshot;
  roster: Bot[];
  readError: string;
  computerId: string;
  refresh: () => void;
  select: (id: string) => void;
  targetId?: string;
  targetObservation?: string;
  onTargetOpened: () => void;
  onReceiptRequest: (request: { botId: string; requestId: string } | null) => void;
}) {
  const [researchTarget, setResearchTarget] = useState<StudyTarget | undefined>(() => {
    const params = new URLSearchParams(location.search);
    return params.get('bot') === view.bot.id && !params.has('observation') ? targetFromNotice(params) : undefined;
  });
  const [observation, setObservation] = useState(() => new URLSearchParams(location.search).get('observation'));
  const [observationDuty, setObservationDuty] = useState<{ id: string; title: string }>();
  const [whySelection, setWhySelection] = useState<WhySelection>();
  const [tab, setTab] = useState(observation ? 'observations' : researchTarget ? 'artifacts' : 'work');
  const [drawer, setDrawer] = useState(Boolean(observation || researchTarget));
  const [approvalTarget, setApprovalTarget] = useState<string | null>(null);
  const returnControl = useRef<string | undefined>(undefined);
  useLayoutEffect(() => {
    if (!drawer || tab !== 'work' || !returnControl.current) return;
    document.getElementById(returnControl.current)?.focus();
    returnControl.current = undefined;
  }, [drawer, tab]);
  const [labId, setLabId] = useState<string | null>(null);
  const [labWork, setLabWork] = useState<{ id: string; title: string }>();
  const [lab, setLab] = useState<Lab | null>(null);
  const [labError, setLabError] = useState('');
  const [archivingLab, setArchivingLab] = useState<string | null>(null);
  const sendLock = useRef(false);
  const answeredQuestions = useRef(new Set<string>());
  const sheet = useRef<HTMLDialogElement>(null);
  const messages = useRef<HTMLDivElement>(null);
  const composerInput = useRef<HTMLTextAreaElement>(null);
  const follow = useRef(true);
  const botId = view.bot.id;
  const key = botDraftPrefix(computerId) + botId;
  const attachmentKey: AttachmentDraftKey = [computerId, botId];
  const [draft, setDraft] = useState(() => {
    try {
      return localStorage.getItem(key) ?? '';
    } catch {
      return '';
    }
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [draftError, setDraftError] = useState(false);
  const [attachmentDraft, setAttachmentDraft] = useState<AttachmentDraft | null>(browserBotAttachments ? null : { sources: [] });
  const [attachmentReadError, setAttachmentReadError] = useState(false);
  const [attachmentSaveError, setAttachmentSaveError] = useState(false);
  const [attachmentAttempt, setAttachmentAttempt] = useState(0);
  const [readingFiles, setReadingFiles] = useState(false);
  const [fileError, setFileError] = useState('');
  const [rejectedReply, setRejectedReply] = useState<string>();
  const draftLifetime = useRef<object | null>(null);
  const [artifactId, setArtifactId] = useState<string | null>(null);
  useEffect(() => {
    if (!drawer || tab !== 'artifacts' || artifactId) setResearchTarget(undefined);
  }, [drawer, tab, artifactId]);
  const [artifactFromWork, setArtifactFromWork] = useState(false);
  const readingWorkArtifact = tab === 'observations' && whySelection?.kind === 'work' && artifactFromWork && Boolean(artifactId);
  const [artifact, setArtifact] = useState<{
    title: string;
    evidence_state?: string;
    can_delegate?: boolean;
    content: string | { report: string };
  } | null>(null);
  const [artifactError, setArtifactError] = useState('');
  const [reportRun, setReportRun] = useState<ReportRun | null>(null);
  const [attempt, setAttempt] = useState(0);
  const latestMessage = view.messages.at(-1)?.message_id;
  const entries = timeline(view.messages, view.attentions);
  function researchLink(message: (typeof view.messages)[number]) {
    const study = message.metadata?.discovery_study;
    if (!view.has_discovery || message.role !== 'assistant' || !study) return null;
    return (
      <button type="button" className="mobile-bot-artifact-card" onClick={() => {
        setResearchTarget({ id: study, decision: message.message_id.replace(/^research-/, '') });
        setArtifactId(null);
        setTab('artifacts');
        setDrawer(true);
      }}>
        查看研究依据与跟踪<Icon name="chevron" />
      </button>
    );
  }
  const { reply, save: saveReply, reset: resetReply } = useBotQuestionDraft(
    key, draft, attachmentDraft?.sources.length ? undefined : latestQuestion(entries, view.attentions),
  );
  const submission = useRef<AttachmentDraft['request']>(undefined);
  const previous = browserBotAttachments ? attachmentDraft?.request : submission.current;
  const pendingRequest = previous?.questionAnswer || previous?.text === draft ? previous : undefined;
  const specialistRejected = pendingRequest?.specialistRejected;
  const answerId = pendingRequest?.questionAnswer ? pendingRequest.reply?.attention_id : undefined;
  const inlineAnswer = !!answerId && view.attentions.some(card => card.id === answerId && card.choices.length > 0);
  const displayedReply = pendingRequest && !pendingRequest.questionAnswer ? pendingRequest.reply : reply;
  const mentionEnabled = browserBotAttachments && !!view.bot.is_primary && view.bot.lifecycle === 'active' && !displayedReply;
  const onMentionSaveError = useCallback(() => setAttachmentSaveError(true), []);
  const mention = useBotSpecialistPicker({
    input: composerInput, textKey: key, text: draft, editText: editDraft, seats: roster,
    enabled: mentionEnabled && !!attachmentDraft && !pendingRequest && !busy && !readingFiles,
    onSaveError: onMentionSaveError,
  });
  const setSpecialist = mention.setSpecialist;

  useEffect(() => {
    if (follow.current && messages.current) messages.current.scrollTop = messages.current.scrollHeight;
  }, [latestMessage]);

  useEffect(() => {
    if (!targetId || !view.attentions.some(card => card.id === targetId)) return;
    if (drawer || reportRun) {
      setDrawer(false);
      setReportRun(null);
      return;
    }
    // A modal can make the card inert even though it is present in the DOM.
    if (focusAttention(targetId) && document.activeElement?.id === attentionAnchor(targetId)) onTargetOpened();
  }, [targetId, view.attentions, onTargetOpened, drawer, reportRun]);

  useEffect(() => {
    if (!targetObservation) return;
    setReportRun(null);
    setObservation(targetObservation);
    setObservationDuty(undefined);
    setTab('observations');
    setDrawer(true);
    onTargetOpened();
  }, [targetObservation, onTargetOpened]);

  useEffect(() => {
    if (approvalTarget && focusAttention(approvalTarget)) setApprovalTarget(null);
  }, [approvalTarget, view.attentions]);

  useEffect(() => {
    if (drawer && sheet.current && !sheet.current.open) sheet.current.showModal?.();
  }, [drawer]);

  useEffect(() => {
    if (!drawer || !labId) return;
    let current = true;
    setLab(null);
    setLabError('');
    api<Lab>(`bots/${botId}/labs/${labId}`)
      .then(value => {
        if (current) setLab(value);
      })
      .catch(err => {
        if (current) setLabError(errorText(err));
      });
    return () => {
      current = false;
    };
  }, [botId, drawer, labId, attempt]);

  useEffect(() => {
    if (!artifactId) return;
    let current = true;
    setArtifact(null);
    setArtifactError('');
    void api<NonNullable<typeof artifact>>(`bots/${botId}/artifacts/${artifactId}`)
      .then(result => {
        if (current) setArtifact(result);
      })
      .catch(reason => {
        if (current) setArtifactError(errorText(reason));
      });
    return () => {
      current = false;
    };
  }, [artifactId, attempt, botId]);

  const updateWouldLoseDraft =
    readingFiles || Boolean(draft && draftError) || Boolean(attachmentDraft?.sources.length && (busy || attachmentSaveError));
  useEffect(() => {
    if (!updateWouldLoseDraft) return;
    const keepCurrentDraft = (event: Event) => event.preventDefault();
    window.addEventListener('compass-before-update', keepCurrentDraft);
    return () => window.removeEventListener('compass-before-update', keepCurrentDraft);
  }, [updateWouldLoseDraft]);

  function editDraft(text: string) {
    saveReply(text, displayedReply ?? null);
    setDraft(text);
    try {
      localStorage.setItem(key, text);
      setDraftError(false);
    } catch {
      setDraftError(true);
    }
  }

  useEffect(() => {
    const lifetime = {};
    draftLifetime.current = lifetime;
    if (browserBotAttachments) {
      loadAttachmentDraft([computerId, botId])
        .then(stored => {
          if (draftLifetime.current !== lifetime) return;
          setAttachmentDraft(stored);
          if (stored.request && !stored.request.questionAnswer && localStorage.getItem(key) === null) {
            const text = stored.request.text;
            setDraft(current => current || text);
          }
        })
        .catch(() => {
          if (draftLifetime.current === lifetime) setAttachmentReadError(true);
        });
    }
    return () => {
      draftLifetime.current = null;
    };
  }, [computerId, botId, key, attachmentAttempt]);

  const awaitingReceipt = !specialistRejected && !busy && !readingFiles && attachmentDraft?.request?.id === pendingRequest?.id ? attachmentDraft?.request : undefined;
  const awaitedId = awaitingReceipt?.id;
  useEffect(() => {
    onReceiptRequest(awaitedId ? { botId, requestId: awaitedId } : null);
  }, [awaitedId, botId, onReceiptRequest]);

  const confirmedId = view.message_receipt?.request_id;
  useEffect(() => {
    if (!awaitingReceipt || awaitingReceipt.id !== confirmedId) return;
    let active = true;
    void acknowledgeAttachmentDraft([computerId, botId], awaitingReceipt.id, { onlyCurrentDraft: true })
      .then(cleared => {
        if (!cleared || !active) return;
        if (awaitingReceipt.questionAnswer && awaitingReceipt.reply) {
          answeredQuestions.current.add(awaitingReceipt.reply.attention_id);
        } else {
          setDraft(current => (current === awaitingReceipt.text ? '' : current));
          resetReply();
        }
        setAttachmentDraft(current => (current?.request?.id === awaitingReceipt.id ? { sources: awaitingReceipt.questionAnswer ? current.sources : [] } : current));
        setError('');
        setAttachmentSaveError(false);
      })
      .catch(() => {
        /* Keep the original request available if local cleanup fails. */
      });
    return () => {
      active = false;
    };
  }, [awaitingReceipt, confirmedId, computerId, botId, resetReply]);

  async function keepAttachments(next: AttachmentDraft, lifetime: object | null) {
    setAttachmentDraft(next);
    try {
      await saveAttachmentDraft(attachmentKey, next);
      if (draftLifetime.current === lifetime) setAttachmentSaveError(false);
    } catch {
      if (draftLifetime.current === lifetime) setAttachmentSaveError(true);
    }
  }

  async function selectFiles(files: File[]) {
    if (!files.length || !attachmentDraft || busy || readingFiles) return;
    if (files.length + attachmentDraft.sources.length > botAttachmentLimit) {
      setFileError(`一条消息最多添加 ${botAttachmentLimit} 个附件。`);
      return;
    }
    const lifetime = draftLifetime.current;
    saveReply(draft, displayedReply ?? null);
    setReadingFiles(true);
    setFileError('');
    try {
      const sources = await readBotAttachments(files);
      if (draftLifetime.current === lifetime) await keepAttachments({ sources: [...attachmentDraft.sources, ...sources] }, lifetime);
    } catch (err) {
      if (draftLifetime.current === lifetime) setFileError(errorText(err));
    } finally {
      if (draftLifetime.current === lifetime) setReadingFiles(false);
    }
  }

  async function removeFile(index: number) {
    if (!attachmentDraft || busy || readingFiles) return;
    const lifetime = draftLifetime.current;
    setFileError('');
    setReadingFiles(true);
    await keepAttachments({ sources: attachmentDraft.sources.filter((_, position) => position !== index) }, lifetime);
    if (draftLifetime.current === lifetime) setReadingFiles(false);
  }

  async function send(answer?: NonNullable<AttachmentDraft['request']>) {
    if (view.conversation_issue || sendLock.current || busy || readingFiles || !attachmentDraft || view.bot.lifecycle === 'archived') return;
    if (answer ? pendingRequest : !pendingRequest && !draft.trim()) return;
    if (specialistRejected || (pendingRequest && pendingRequest.id === rejectedReply)) return;
    const lifetime = draftLifetime.current;
    const request = answer ?? pendingRequest ?? {
      text: draft, id: crypto.randomUUID(), reply,
      specialist_mentions: mentionEnabled ? mention.submittedMentions : undefined,
    };
    const sources = request.questionAnswer ? [] : attachmentDraft.sources;
    sendLock.current = true;
    setBusy(true);
    setError('');
    setFileError('');
    setRejectedReply(undefined);
    try {
      if (browserBotAttachments) {
        const staged = { sources: attachmentDraft.sources, request };
        try {
          await saveAttachmentDraft(attachmentKey, staged);
        } catch {
          throw new Error('暂时无法保存发送记录，请重试。');
        }
        if (draftLifetime.current !== lifetime) return;
        setAttachmentDraft(staged);
        setAttachmentSaveError(false);
      } else submission.current = request;
      await api(`bots/${botId}/messages`, 'POST', {
        request_id: request.id,
        content: request.text,
        ...(sources.length ? { sources } : {}),
        ...(request.reply ? { reply_to_question: request.reply } : {}),
        ...(request.specialist ? { specialist_id: request.specialist.id } : {}),
        ...(request.specialist_mentions ? { specialist_mentions: request.specialist_mentions } : {}),
      });
      if (browserBotAttachments) {
        let cleared = false;
        try {
          cleared = await acknowledgeAttachmentDraft(attachmentKey, request.id);
        } catch {
          /* The saved request can be retried if it could not be cleared. */
        }
        if (!cleared) {
          if (draftLifetime.current === lifetime) {
            setAttachmentSaveError(true);
            refresh();
          }
          return;
        }
      } else {
        try {
          if (!request.questionAnswer && localStorage.getItem(key) === request.text) localStorage.removeItem(key);
        } catch {
          if (draftLifetime.current === lifetime) setDraftError(true);
        }
      }
      if (draftLifetime.current === lifetime) {
        if (request.questionAnswer && request.reply) {
          answeredQuestions.current.add(request.reply.attention_id);
        } else {
          setDraft('');
          resetReply(); setSpecialist(undefined);
        }
        setAttachmentDraft({ sources: request.questionAnswer ? attachmentDraft.sources : [] });
        submission.current = undefined;
        refresh();
      }
    } catch (e) {
      if (draftLifetime.current === lifetime) {
        if ((request.specialist || request.specialist_mentions?.length) && e instanceof RequestError &&
            [400, 403, 404, 409, 422].includes(e.status)) {
          setAttachmentDraft(current => current?.request?.id === request.id
            ? { ...current, request: { ...request, specialistRejected: true } } : current);
          try {
            if (!await updateRejectedSpecialist(attachmentKey, request.id, 'reject')) throw new Error();
          } catch {
            if (draftLifetime.current === lifetime) setAttachmentSaveError(true);
          }
          if (draftLifetime.current !== lifetime) return;
        }
        if (request.reply && e instanceof RequestError && [400, 403, 404, 409, 413, 422].includes(e.status)) setRejectedReply(request.id);
        setError(
          sources.length && e instanceof RequestError && e.status === 413
            ? '附件总大小超出电脑接收上限，请移除部分附件后重试。'
            : errorText(e),
        );
      }
    } finally {
      sendLock.current = false;
      if (draftLifetime.current === lifetime) setBusy(false);
    }
  }

  async function editRejectedSpecialist() {
    if (!pendingRequest?.specialistRejected || sendLock.current || busy || readingFiles) return;
    const lifetime = draftLifetime.current;
    sendLock.current = true;
    setBusy(true);
    try {
      const next = await updateRejectedSpecialist(attachmentKey, pendingRequest.id, 'edit');
      if (draftLifetime.current !== lifetime) return;
      if (!next) {
        setAttachmentAttempt(value => value + 1);
        return;
      }
      setAttachmentDraft(next);
      setAttachmentSaveError(false);
      setError('');
      const target = mention.ranges.find(({ mention }) => !roster.some(seat =>
        seat.id === mention.id && seat.lifecycle === 'active' && seat.spec.name === mention.name
      )) ?? mention.ranges[0];
      requestAnimationFrame(() => {
        const input = composerInput.current;
        if (!input || draftLifetime.current !== lifetime) return;
        input.focus();
        if (target && input.value === pendingRequest.text) input.setSelectionRange(target.start, target.end);
      });
    } catch {
      if (draftLifetime.current === lifetime) setAttachmentSaveError(true);
    } finally {
      sendLock.current = false;
      if (draftLifetime.current === lifetime) setBusy(false);
    }
  }

  async function chooseReply(card: Attention | null, suggestedChoice?: string) {
    if (sendLock.current || busy || readingFiles || !attachmentDraft || view.bot.lifecycle === 'archived') return;
    const target = card ? questionReply(card) : null;
    if (target && suggestedChoice) {
      if (!pendingRequest && !answeredQuestions.current.has(target.attention_id)) {
        await send({ text: suggestedChoice, id: crypto.randomUUID(), reply: target, questionAnswer: true });
      }
      return;
    }
    if (pendingRequest) {
      if (pendingRequest.id !== rejectedReply) return;
      try {
        const next = { sources: attachmentDraft.sources };
        if (browserBotAttachments) await saveAttachmentDraft(attachmentKey, next);
        setAttachmentDraft(next);
        submission.current = undefined;
      } catch {
        setAttachmentSaveError(true);
        return;
      }
      setRejectedReply(undefined);
      setError('');
    }
    if (inlineAnswer) return;
    saveReply(draft, target);
    requestAnimationFrame(() => composerInput.current?.focus());
  }

  async function control(action: string, target_id?: string) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await api(`bots/${botId}/control`, 'POST', {
        action,
        target_id,
        request_id: crypto.randomUUID(),
        expected_revision: view.bot.revision,
      });
      refresh();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  const request = useCallback(<T,>(path: string, method?: string, body?: unknown) => api<T>(`bots/${botId}${path}`, method, body), [botId]);
  function openApproval(id: string) {
    setApprovalTarget(id);
    setDrawer(false);
    refresh();
  }

  const historyWork = whySelection?.kind === 'work' ? view.work.find(work => work.id === whySelection.value) : undefined;
  const pending = view.attentions.filter(card => card.state === 'open' && !card.deadline_reached && !isConversationAttention(card.kind));
  function openObservationDuty(duty: { id: string; spec: { objective: string } }) {
    setObservationDuty({ id: duty.id, title: duty.spec.objective });
    setWhySelection(undefined);
    setObservation(null);
    setTab('observations');
  }

  function showObservation(eventId: string) {
    setObservationDuty(undefined);
    setWhySelection(undefined);
    setObservation(eventId);
    setTab('observations');
    setDrawer(true);
  }
  const submittedSources = new Map(
    (view.sources ?? []).filter(source => source.collection !== 'conversation').map(source => [source.id, source.name]),
  );
  const waiting = view.attentions.filter(card => card.state === 'waiting_price' && !card.deadline_reached);
  const responsibilities = (view.responsibilities ?? []).filter(item => item.state === 'active' || isBotObservationTrigger(item.spec.trigger.kind));
  const archived = view.bot.lifecycle === 'archived';
  const availableLabs = view.labs ?? [];
  const unavailableLabs = view.unavailable_labs ?? [];
  const hasOwningWork = (workId?: string | null) => !!workId && view.work.some(work => work.id === workId);
  const matchesLabWork = (workId?: string | null) => labWork ? workId === labWork.id : !hasOwningWork(workId);
  const relatedLabs = availableLabs.filter(item => matchesLabWork(item.work_id));
  const relatedUnavailableLabs = unavailableLabs.filter(item => matchesLabWork(item.work_id));
  const hasUnlinkedLabs = [...availableLabs, ...unavailableLabs].some(item => !hasOwningWork(item.work_id));

  function openWorkLabs(work?: { id: string; title: string }) {
    setLabWork(work);
    const available = availableLabs.filter(item => work ? item.work_id === work.id : !hasOwningWork(item.work_id));
    setLabId(available.length === 1 ? available[0].lab_id : null);
    setTab('labs');
  }

  const paused = view.bot.lifecycle === 'paused';
  const autonomy = view.bot.spec.autonomy_enabled;
  const running = (view.runs ?? []).some(run => run.status === 'running');
  const openWork = view.work.filter(work => ['queued', 'active'].includes(work.state)).length;
  const lastTurn = view.messages.at(-1);
  const lastTurnTime = lastTurn?.role === 'user' ? Date.parse(lastTurn.timestamp) : NaN;
  const awaitingTurnPickup =
    !running &&
    !archived &&
    !paused &&
    !view.execution?.limited_until &&
    !view.execution?.retry_after &&
    Number.isFinite(lastTurnTime) &&
    Date.now() - lastTurnTime < 45_000 &&
    !(view.runs ?? []).some(run => run.created_at && Date.parse(run.created_at) >= lastTurnTime && run.status !== 'running');
  const state = [
    view.bot.lifecycle !== 'active' ? status(view.bot.lifecycle) : '',
    openWork ? `${openWork} 项进行中` : running || busy || awaitingTurnPickup ? '思考中…' : '',
    waiting.length ? `${waiting.length} 张订单等待入区间` : '',
  ]
    .filter(Boolean)
    .join(' · ');

  return (
    <>
      <header className="mobile-bot-header">
        <div className="mobile-bot-identity">
          <span className="mobile-bot-monogram" aria-hidden="true">
            {view.bot.spec.name.trim().slice(0, 1)}
          </span>
          <div className="mobile-bot-titles">
            <div className="mobile-bot-title-row">
              <h2>{view.bot.spec.name}</h2>
              {view.bot.is_primary ? <span className="mobile-bot-role-tag">主幕僚</span> : null}
            </div>
            {state ? <span className="mobile-bot-live-state">{state}</span> : null}
          </div>
        </div>
        <button
          type="button"
          className="mobile-bot-drawer-btn"
          onClick={() => {
            setTab('work');
            setDrawer(true);
          }}
        >
          工作与设置
          <Icon name="chevron" />
        </button>
      </header>

      {pending.length ? (
        <button type="button" className="mobile-bot-pending" onClick={() => focusAttention(pending[0].id)}>
          <i aria-hidden="true" />
          <span>{pending.length} 项待你决定</span>
          <Icon name="chevron" />
        </button>
      ) : null}

      {targetId && !view.attentions.some(card => card.id === targetId) ? (
        <p role="status" className="notice mobile-bot-banner">
          暂时无法定位这张卡片。
          <button className="text-button" onClick={onTargetOpened}>
            关闭
          </button>
        </p>
      ) : null}

      {readError || (error && !inlineAnswer) ? (
        <p className="notice error mobile-bot-banner" role="alert">
          {(!inlineAnswer ? error : '') || readError}
          {draft.trim() && !draftError && !attachmentSaveError ? ' · 草稿已保留' : ''}
        </p>
      ) : null}

      {draftError && draft.trim() ? (
        <p className="notice error mobile-bot-banner" role="alert">
          草稿尚未保存，离开前请复制。
        </p>
      ) : null}

      {!readError && view.bot.lifecycle === 'active' && view.execution?.retry_after && !view.execution.limited_until ? (
        <BotRetryNotice until={view.execution.retry_after} className="notice mobile-bot-banner" />
      ) : null}
      {view.execution?.limited_until ? (
        <BotModelCooldown
          until={view.execution.limited_until}
          probe={view.execution.model_probe}
          active={view.bot.lifecycle === 'active'}
          revision={view.bot.revision}
          request={request}
          refresh={refresh}
          className="notice mobile-bot-banner"
          buttonClass="secondary"
        />
      ) : null}

      {view.conversation_issue && (
        <p role="alert" className="notice error mobile-bot-banner">{conversationWarnings[view.conversation_issue]}</p>
      )}
      <div
        className="mobile-bot-messages"
        aria-label="对话记录"
        ref={messages}
        onScroll={event => {
          const { scrollTop, scrollHeight, clientHeight } = event.currentTarget;
          follow.current = scrollHeight - scrollTop - clientHeight < 80;
        }}
      >
        {!view.conversation_issue && !view.messages.length && !view.attentions.length ? (
          <div className="empty conversation-welcome mobile-bot-welcome">
            <span className="brand-mark" aria-hidden="true" />
            <h3>今天想研究什么？</h3>
            <p>核对持仓、盯紧重大公告，或在实验沙盒验证新想法。</p>
            {!draft && !busy && !archived ? (
              <div className="conversation-prompts" aria-label="交办建议">
                {mobilePrompts.map(prompt => (
                  <button
                    type="button"
                    key={prompt}
                    onClick={() => {
                      editDraft(prompt);
                      composerInput.current?.focus();
                    }}
                  >
                    <span>{prompt}</span>
                    <Icon name="arrow" />
                  </button>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}

        {entries.map(({ key: itemKey, message, card, series }) => {
          const notice = card && isConversationAttention(card.kind) ? (
            <BotConversationAttention
              card={card}
              request={request}
              refresh={refresh}
              renderText={text => <Markdown text={text} />}
              messageText={message?.content}
              workTitle={view.work.find(work => work.id === card.work_id)?.title}
              onOpenObservation={showObservation}
              choicesDisabled={!!view.conversation_issue || busy || readingFiles || !attachmentDraft || !!pendingRequest || archived}
              onReply={choice => void chooseReply(card, choice)}
              answerDelivery={inlineAnswer && answerId === card.id ? {
                attentionId: card.id, busy, error, rejected: pendingRequest?.id === rejectedReply,
              } : undefined}
              onRecoverAnswer={rejected => void (rejected ? chooseReply(null) : send())}
            />
          ) : null;
          const sourceIds =
            message?.role === 'user' ? (message.metadata?.source_ids ?? []).filter(id => submittedSources.has(id)) : [];
          const metadata = message?.role === 'assistant' ? message.metadata : undefined;
          const linkedRun: ReportRun | undefined = metadata?.premarket_run_id
            ? { kind: 'premarket', id: metadata.premarket_run_id }
            : metadata?.weekly_run_id
              ? { kind: 'weekly', id: metadata.weekly_run_id }
              : undefined;
          return (
            <div className="mobile-bot-turn" key={itemKey}>
              {message ? (
                <article className={`mobile-bot-message ${message.role}`}>
                  <div className="mobile-bot-byline">
                    <strong>{message.role === 'user' ? '你' : view.bot.spec.name}</strong>
                  </div>
                  <div className="mobile-bot-bubble">
                    {message.role === 'user' && message.metadata?.specialist && !message.content.includes(botMentionText(message.metadata.specialist)) ? (
                      <BotSpecialistLabel specialist={message.metadata.specialist} />
                    ) : null}
                    {notice ?? (series ? (
                      <BotResearchSeries messages={series} render={row => <>
                        <Markdown text={row.content} />
                        {researchLink(row)}
                      </>} />
                    ) : <Markdown
                      text={message.content}
                      reportRun={linkedRun}
                      onOpenReport={setReportRun}
                      issuerLinks={
                        message.role === 'assistant' && message.metadata?.premarket_run_id
                          ? message.metadata.premarket_issuer_links
                          : undefined
                      }
                      openArtifact={
                        message.role === 'assistant' &&
                        (message.metadata?.premarket_run_id ||
                          message.metadata?.close_review_day ||
                          message.metadata?.weekly_run_id)
                          ? id => {
                              setArtifactId(id);
                              setTab('artifacts');
                              setDrawer(true);
                            }
                          : undefined
                      }
                    />)}
                    {sourceIds.length ? (
                      <ul className="mobile-bot-attachments" aria-label="已发送附件">
                        {sourceIds.map(id => (
                          <li key={id}>
                            <Icon name="attachment" />
                            <span>{submittedSources.get(id)}</span>
                          </li>
                        ))}
                      </ul>
                    ) : null}
                  </div>
                  {(message.metadata?.announcement_review_id ||
                    message.metadata?.risk_alert_event ||
                    message.metadata?.suspension_alert_event) &&
                  message.metadata.observation_event_id ? (
                    <button
                      className="mobile-bot-chip-link"
                      onClick={() => showObservation(message.metadata!.observation_event_id!)}
                    >
                      {message.metadata.suspension_alert_event
                        ? '查看停牌依据'
                        : message.metadata.risk_alert_event
                          ? '查看风控记录'
                          : '查看公告依据'}
                      <Icon name="chevron" />
                    </button>
                  ) : null}
                  {!series && researchLink(message)}
                  {message.metadata?.delegation_receipt ? (
                    <BotDelegationReceipt
                      receipt={message.metadata.delegation_receipt}
                      onOpen={id => {
                        setArtifactId(id);
                        setTab('artifacts');
                        setDrawer(true);
                      }}
                    />
                  ) : null}
                  {message.metadata?.artifact_id && !message.metadata.delegation_receipt ? (
                    <button
                      className="mobile-bot-artifact-card"
                      onClick={() => {
                        setArtifactId(message.metadata!.artifact_id!);
                        setTab('artifacts');
                        setDrawer(true);
                      }}
                    >
                      <Icon name="chat" />
                      <span>查看研究成果</span>
                      <Icon name="chevron" />
                    </button>
                  ) : null}
                </article>
              ) : notice ? (
                <article className="mobile-bot-message assistant">
                  <div className="mobile-bot-byline"><strong>{view.bot.spec.name}</strong></div>
                  <div className="mobile-bot-bubble">{notice}</div>
                </article>
              ) : null}
              {card && !notice ? (
                <BotAttentionCard
                  card={card}
                  request={request}
                  refresh={refresh}
                  renderText={text => <Markdown text={text} />}
                />
              ) : null}
            </div>
          );
        })}
        <BotLiveActivity
          botName={view.bot.spec.name}
          runs={view.runs}
          work={view.work}
          sending={busy}
          queuedReply={awaitingTurnPickup}
          onOpenWork={() => {
            setTab('work');
            setDrawer(true);
          }}
        />
      </div>

      <form
        className="mobile-bot-composer"
        onSubmit={event => {
          event.preventDefault();
          if (!inlineAnswer) void send();
        }}
      >
        {displayedReply ? (
          <BotQuestionReply
            reply={displayedReply}
            attentions={view.attentions}
            onNewTopic={!pendingRequest || pendingRequest.id === rejectedReply ? () => void chooseReply(null) : undefined}
          />
        ) : null}
        {!busy && !specialistRejected && !error && !attachmentSaveError && pendingRequest && !inlineAnswer ? (
          <p className="notice" role="status">
            发送状态待确认，可直接重试。
          </p>
        ) : null}
        <div ref={mention.anchor} className="bot-specialist-field">
          {mention.menu}
          <div className="bot-mention-editor">
            <BotMentionHighlights input={composerInput} text={draft} ranges={mention.ranges} />
            <textarea
              {...mention.inputProps}
              ref={composerInput}
              aria-label="给 Bot 发消息"
              value={draft}
              onChange={event => {
                mention.change(event.currentTarget);
                if (!(event.nativeEvent as InputEvent).isComposing) mention.search(event.currentTarget);
              }}
              placeholder={archived ? '恢复 Bot 后继续交流' : '输入研究问题、盯盘条件或交易想法…'}
              rows={2}
              maxLength={50000}
              disabled={busy || view.bot.lifecycle === 'archived'}
            />
          </div>
        </div>
        {attachmentDraft?.sources.length ? (
          <ul className="mobile-bot-attachments mobile-bot-attachment-draft" aria-label="待发送附件">
            {attachmentDraft.sources.map((file, index) => (
              <li key={`${index}:${file.name}`}>
                <Icon name="attachment" />
                <span>{file.name}</span>
                <button
                  type="button"
                  aria-label={`移除 ${file.name}`}
                  disabled={busy || readingFiles || view.bot.lifecycle === 'archived'}
                  onClick={() => void removeFile(index)}
                >
                  <Icon name="close" />
                </button>
              </li>
            ))}
          </ul>
        ) : null}
        {fileError ? (
          <p className="notice error" role="alert">
            {fileError}
          </p>
        ) : null}
        {attachmentReadError ? (
          <p className="notice error" role="alert">
            暂时无法读取手机上的草稿附件或发送记录。
            <button
              type="button"
              className="text-button"
              onClick={() => {
                setAttachmentReadError(false);
                setAttachmentAttempt(value => value + 1);
              }}
            >
              重试
            </button>
          </p>
        ) : null}
        {attachmentSaveError ? (
          <p className="notice error" role="alert">
            手机上的草稿未能更新。
          </p>
        ) : null}
        <div className="mobile-bot-composer-actions">
          {browserBotAttachments ? (
            <label className="mobile-bot-upload">
              <Icon name="attachment" />
              <span>{readingFiles ? '正在读取…' : '添加附件'}</span>
              <input
                type="file"
                aria-label="添加附件"
                multiple
                accept={botAttachmentAccept}
                disabled={busy || readingFiles || !attachmentDraft || view.bot.lifecycle === 'archived'}
                onChange={event => {
                  const files = Array.from(event.currentTarget.files ?? []);
                  event.currentTarget.value = '';
                  void selectFiles(files);
                }}
              />
            </label>
          ) : null}
          {mention.trigger}
          {specialistRejected ? (
            <button type="button" className="secondary" disabled={busy || readingFiles || archived}
              onClick={() => void editRejectedSpecialist()}>重新选择专员</button>
          ) : <button
            className="primary mobile-bot-send"
            disabled={!!view.conversation_issue || busy || readingFiles || !attachmentDraft || (!pendingRequest && !draft.trim()) || archived || inlineAnswer}
          >
            {busy ? '正在保存' : '发送'}
          </button>}
        </div>
      </form>

      {reportRun ? (
        <BotRunReport key={`${reportRun.kind}/${reportRun.id}`} botId={botId} run={reportRun} onClose={() => setReportRun(null)} />
      ) : drawer ? (
        <dialog
          ref={sheet}
          open={typeof HTMLDialogElement.prototype.showModal !== 'function' || undefined}
          className="mobile-bot-sheet"
          aria-label="工作与设置"
          onCancel={() => setDrawer(false)}
          onClose={() => setDrawer(false)}
          onClick={event => {
            if (event.target === event.currentTarget) setDrawer(false);
          }}
        >
          <div className="mobile-bot-sheet-surface">
            <div className="sheet-grip" aria-hidden="true">
              <span />
            </div>
            <header className="mobile-bot-sheet-header">
              <h3>工作与设置</h3>
              <button type="button" className="mobile-sheet-close" onClick={() => setDrawer(false)}>
                关闭
              </button>
            </header>

            <div className="mobile-bot-tabs" role="navigation" aria-label="工作台分区">
              {(
                [
                  ['work', '工作'],
                  ['artifacts', '成果'],
                  ['seats', '设置'],
                ] as const
              ).map(([value, label]) => (
                <button key={value} type="button" aria-current={(tab === 'decisions' ? 'seats' : tab === 'labs' || tab === 'observations' ? 'work' : tab) === value ? 'page' : undefined} onClick={() => setTab(value)}>
                  {label}
                </button>
              ))}
            </div>

            <div className="mobile-bot-sheet-body">
              {error ? (
                <p role="alert" className="notice error">
                  {error}
                </p>
              ) : null}

              {tab === 'observations' || tab === 'labs' || tab === 'decisions' ? (
                <button type="button" className="mobile-bot-back-link" onClick={() => setTab(tab === 'decisions' ? 'seats' : 'work')}>
                  <Icon name="back" />{tab === 'decisions' ? '返回设置' : '返回工作'}
                </button>
              ) : null}

              {tab === 'work' ? (
                <>
                  <BotConditionalOrders
                    cards={view.attentions}
                    request={request}
                    refresh={refresh}
                    onOpen={cardId => {
                      setDrawer(false);
                      requestAnimationFrame(() => focusAttention(cardId));
                    }}
                  />

                  {view.work.length ? (
                    sortByRecency(view.work, work => latestTimestampMs(work.updated_at, work.created_at)).map(work => {
                      const artifact = sortByRecency(view.artifacts, item => item.created_at).find(item => item.work_id === work.id);
                      const labs = [...availableLabs, ...unavailableLabs].filter(item => item.work_id === work.id);
                      const duty = responsibilities.find(item => item.id === work.responsibility_id && isBotObservationTrigger(item.spec.trigger.kind));
                      return (
                      <article className="task-card mobile-bot-work-card" key={work.id}>
                        <div className="section-heading">
                          <h3>{work.title}</h3>
                          <span className="mobile-work-badge" data-state={work.state}>
                            {workOutcomeLabel(work) ?? status(work.state)}
                          </span>
                        </div>
                        <Markdown text={work.outcome || work.objective} />
                        {work.discovery_links?.map(link => <button key={link.study_id + '/' + link.revision}
                          type="button" className="mobile-bot-artifact-card" onClick={() => {
                            setResearchTarget({ id: link.report_id, decision: link.study_id });
                            setArtifactId(null);
                            setTab('artifacts');
                          }}>
                          {link.day} · {link.revision !== work.revision ? '原版本判断' : link.pending ? '待附入的判断' : '查看原判断'}
                          <Icon name="chevron" />
                        </button>)}
                        {work.has_followup_history ? <BotFollowupReplay workId={work.id} request={request} /> : null}
                        <div className="mobile-bot-card-actions">
                          {artifact ? (
                            <button type="button" className="secondary" onClick={() => { setArtifactId(artifact.id); setTab('artifacts'); }}>查看成果</button>
                          ) : null}
                          {labs.length ? (
                            <button type="button" className="secondary" id={`bot-work-labs-${work.id}`} onClick={event => { returnControl.current = event.currentTarget.id; openWorkLabs(work); }}>查看实验仓{labs.length > 1 ? `（${labs.length}）` : ''}</button>
                          ) : null}
                          {duty ? (
                            <button type="button" className="secondary" id={`bot-work-observation-${work.id}`} onClick={event => { returnControl.current = event.currentTarget.id; openObservationDuty(duty); }}>查看观察记录</button>
                          ) : null}
                          {['queued', 'active', 'waiting_input', 'waiting_source', 'waiting_specialist'].includes(work.state) ? (
                            <button className="secondary" disabled={busy} onClick={() => void control('stop_work', work.id)}>
                              停止工作
                            </button>
                          ) : null}
                          <button
                            className="secondary"
                            id={`bot-work-history-${work.id}`}
                            onClick={event => {
                              returnControl.current = event.currentTarget.id;
                              setObservation(null);
                              setObservationDuty(undefined);
                              setArtifactFromWork(false);
                              setWhySelection({ kind: 'work', value: work.id });
                              setTab('observations');
                            }}
                          >
                            查看工作记录
                          </button>
                          {view.bot.lifecycle === 'active' &&
                          !work.cascade_stopped &&
                          !work.delegation_state &&
                          (!work.close_review || work.close_review.state === 'queued') &&
                          (['failed', 'paused'].includes(work.state) || (work.state === 'waiting_source' && !work.intraday_watch_status)) ? (
                            <button className="secondary" disabled={busy} onClick={() => void control('resume_work', work.id)}>
                              继续工作
                            </button>
                          ) : null}
                        </div>
                      </article>
                    );
                    })
                  ) : !waiting.length && !responsibilities.length ? (
                    <p className="empty">还没有工作</p>
                  ) : null}

                  {responsibilities.length ? (
                    <section className="mobile-bot-responsibilities" aria-label="长期职责">
                      <h3>长期职责</h3>
                      {responsibilities.map(item => {
                        const trigger = item.spec.trigger;
                        const scheduled = 'collection' in trigger || trigger.kind === 'close_review';
                        return (
                          <article className="task-card mobile-bot-work-card" key={item.id}>
                            <div className="section-heading">
                              <h4>{item.spec.objective}</h4>
                              {item.state === 'ended' ? <span className="mobile-work-badge" data-state="ended">已结束</span> : null}
                            </div>
                            <p className="mobile-bot-trigger">{triggerLabel(trigger)}</p>
                            {item.subscription_problem ? (
                              <p className="notice">实验仓持仓暂时无法读取，事件已保留待核对。</p>
                            ) : null}
                            <div className="mobile-bot-card-actions">
                              {isBotObservationTrigger(trigger.kind) ? (
                                <button type="button" className="secondary" id={`bot-duty-observation-${item.id}`} onClick={event => { returnControl.current = event.currentTarget.id; openObservationDuty(item); }}>查看观察记录</button>
                              ) : null}
                              {item.state === 'active' ? (
                              <button
                                type="button"
                                className="secondary"
                                disabled={busy}
                                onClick={() => void control('end_responsibility', item.id)}
                              >
                                {trigger.kind === 'work_events' ? '结束订阅' : scheduled ? '结束职责' : '结束观察'}
                              </button>
                              ) : null}
                            </div>
                          </article>
                        );
                      })}
                    </section>
                  ) : null}

                  {hasUnlinkedLabs ? (
                    <button type="button" className="secondary" onClick={() => openWorkLabs()}>查看未关联工作的历史实验仓</button>
                  ) : null}
                  <div className="mobile-bot-work-controls">
                    {archived ? (
                      <button type="button" className="secondary" disabled={busy} onClick={() => void control('restore')}>
                        恢复 Bot
                      </button>
                    ) : (
                      <>
                        {waiting.length ? <p>你已同意的条件单仍按原条件执行，可分别撤单。</p> : null}
                        <button
                          type="button"
                          className="secondary"
                          disabled={busy}
                          onClick={() => void control(paused ? 'resume_all' : 'pause_all')}
                        >
                          {paused ? '恢复全部工作' : '暂停全部工作'}
                        </button>
                        {!paused ? (
                          <button
                            type="button"
                            className="secondary"
                            disabled={busy}
                            onClick={() => void control(autonomy ? 'pause_autonomy' : 'resume_autonomy')}
                          >
                            {autonomy ? '暂停主动跟进' : '开启主动跟进'}
                          </button>
                        ) : null}
                      </>
                    )}
                  </div>
                </>
              ) : null}

              {tab === 'observations' && whySelection && !readingWorkArtifact ? (
                <BotWhyPanel key={whySelection.value} request={request} buttonClass="secondary"
                  initial={whySelection} work={historyWork ? { ...historyWork, stateLabel: workOutcomeLabel(historyWork) ?? status(historyWork.state) } : undefined}
                  openApproval={openApproval} openArtifact={id => { setArtifactId(id); setArtifactFromWork(true); }} />
              ) : null}
              {tab === 'observations' && !whySelection && (observation || observationDuty) ? (
                <BotObservationReplay
                  key={observation ?? observationDuty?.id ?? 'all'}
                  request={request}
                  buttonClass="secondary"
                  rowClass="task-card"
                  eventId={observation}
                  duty={observationDuty}
                  openDuty={id => {
                    const duty = responsibilities.find(item => item.id === id);
                    if (duty) openObservationDuty(duty);
                  }}
                  canOpenDuty={id => view.responsibilities.some(item => item.id === id)}
                  openApproval={openApproval}
                />
              ) : null}

              {tab === 'artifacts' && !artifactId && view.has_discovery && <BotDiscovery request={request} target={researchTarget} />}
              {tab === 'artifacts' || readingWorkArtifact ? (
                artifactId ? (
                  <article className="task-card mobile-bot-artifact-reader">
                    <button
                      className="mobile-bot-back-link"
                      onClick={() => {
                        setArtifactId(null);
                        setArtifactFromWork(false);
                        setArtifact(null);
                        setArtifactError('');
                      }}
                    >
                      <Icon name="back" />
                      {readingWorkArtifact ? '返回工作记录' : '返回成果'}
                    </button>
                    {artifact ? (
                      <>
                        <h3>{artifact.title}</h3>
                        {artifact.can_delegate ? (
                          <BotArtifactReference key={artifactId} artifactId={artifactId} buttonClass="secondary" />
                        ) : null}
                        {artifact.evidence_state === 'partial' ? (
                          <p className="notice">部分资料待核实，请结合报告中的证据缺口阅读。</p>
                        ) : null}
                        <Markdown text={typeof artifact.content === 'string' ? artifact.content : artifact.content.report} />
                      </>
                    ) : artifactError ? (
                      <div role="alert" className="mobile-bot-inline-error">
                        <p>{artifactError}</p>
                        <button className="secondary" onClick={() => setAttempt(value => value + 1)}>
                          重试
                        </button>
                      </div>
                    ) : (
                      <p role="status" className="muted">
                        正在读取成果…
                      </p>
                    )}
                  </article>
                ) : view.artifacts.length ? (
                  <div className="mobile-bot-file-list">
                    {sortByRecency(view.artifacts, item => item.created_at).map(item => (
                      <button className="mobile-bot-file" key={item.id} onClick={() => setArtifactId(item.id)}>
                        <span className="session-icon" aria-hidden="true">
                          <Icon name="chat" />
                        </span>
                        <span>
                          {item.title} · 第 {item.revision} 版{item.evidence_state === 'partial' ? ' · 部分完成' : ''}
                        </span>
                        <Icon name="chevron" />
                      </button>
                    ))}
                  </div>
                ) : view.has_discovery ? null : (
                  <p className="empty">研究成果会保存在这里</p>
                )
              ) : null}

              {tab === 'labs' ? (
                <>
                  <h3>{labWork ? `${labWork.title} · 实验仓` : '历史实验仓'}</h3>
                  {relatedUnavailableLabs.map(item => (
                    <p className="notice" key={item.id}>
                      「{item.name}」暂时无法读取。
                    </p>
                  ))}
                  {relatedLabs.length ? (
                    relatedLabs.map(item => (
                      <article className="task-card mobile-bot-lab-card" key={item.lab_id}>
                        <button
                          className="mobile-bot-file mobile-lab-toggle"
                          aria-expanded={labId === item.lab_id}
                          onClick={() => setLabId(labId === item.lab_id ? null : item.lab_id)}
                        >
                          {item.name}
                          {item.state === 'archived' ? ' · 已归档' : ''}
                          <Icon name="chevron" />
                        </button>
                        {labId === item.lab_id ? (
                          <div className="mobile-lab-body">
                            <LabSummary lab={lab ?? item} />
                            {labError ? (
                              <p role="alert" className="mobile-bot-inline-error">
                                {labError}
                                <button className="secondary" onClick={() => setAttempt(value => value + 1)}>
                                  重试
                                </button>
                              </p>
                            ) : !lab ? (
                              <p role="status" className="muted">
                                正在更新行情…
                              </p>
                            ) : null}
                            {item.state !== 'archived' ? (
                              archivingLab === item.lab_id ? (
                                <div className="mobile-lab-confirm">
                                  <p>归档「{item.name}」后停止交易，已有持仓与成交明细仍可随时查阅。</p>
                                  <div className="mobile-bot-card-actions">
                                    <button
                                      type="button"
                                      className="primary"
                                      disabled={busy}
                                      onClick={() => {
                                        setArchivingLab(null);
                                        void control('archive_lab', item.lab_id);
                                      }}
                                    >
                                      确认归档
                                    </button>
                                    <button type="button" className="secondary" disabled={busy} onClick={() => setArchivingLab(null)}>
                                      取消
                                    </button>
                                  </div>
                                </div>
                              ) : (
                                <div className="mobile-bot-card-actions">
                                  <button
                                    type="button"
                                    className="secondary"
                                    disabled={busy}
                                    onClick={() => setArchivingLab(item.lab_id)}
                                  >
                                    归档实验仓
                                  </button>
                                </div>
                              )
                            ) : null}
                          </div>
                        ) : null}
                      </article>
                    ))
                  ) : !relatedUnavailableLabs.length ? (
                    <p className="empty">还没有实验仓</p>
                  ) : null}
                </>
              ) : null}

              {tab === 'decisions' ? (
                <BotDecisions
                  records={view.decisions}
                  attentions={view.attentions}
                  responsibilities={view.responsibilities}
                  request={(path, method, body) => api(`bots${path}`, method, body)}
                  refresh={refresh}
                  openAttention={openApproval}
                  buttonClass="secondary"
                />
              ) : null}

              {tab === 'seats' ? (
                <div className="mobile-bot-file-list">
                  <button type="button" className="mobile-bot-file" onClick={() => setTab('decisions')}>
                    <span>我的决定</span><Icon name="chevron" />
                  </button>
                  {roster.map(bot => (
                    <button
                      className="mobile-bot-file"
                      key={bot.id}
                      aria-current={bot.id === botId ? 'page' : undefined}
                      onClick={() => {
                        setDrawer(false);
                        select(bot.id);
                      }}
                    >
                      <span className="session-icon" aria-hidden="true">
                        {bot.spec.name.slice(0, 1)}
                      </span>
                      <span>
                        {bot.spec.name}
                        {bot.is_primary ? ' · 主幕僚' : ''}
                      </span>
                      <Icon name="chevron" />
                    </button>
                  ))}
                </div>
              ) : null}
            </div>
          </div>
        </dialog>
      ) : null}
    </>
  );
}
