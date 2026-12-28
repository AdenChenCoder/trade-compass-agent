import { DailyResearch } from './DailyResearch';
import { HoldingComparisons } from './HoldingComparisons';
import { DiscoveryInbox } from './DiscoveryInbox';
import { researchTarget } from '../../../../shared/research-notice';
import { BotMentionHighlights, BotSpecialistLabel, useBotSpecialistPicker } from '../../../../shared/BotSpecialistPicker';
import { botMentionText } from '../../../../shared/bot-specialist';
import '../../../../shared/bot-specialist.css';
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { useBreadcrumb } from "@/components/layout/useBreadcrumb";
import { PageHeading } from "@/components/layout/PageHeading";
import { EmptyState, QueryNotice } from "@/components/layout/WorkspaceState";
import { ConfirmButton } from "@/components/ui/ConfirmButton";
import { ComposerTextarea, composerShortcut } from "@/components/ui/ComposerTextarea";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties, type RefObject } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import {
  ArrowLeft,
  ArrowUp,
  BellRing,
  Bot as BotIcon,
  Brain,
  Check,
  ChevronDown,
  ChevronRight,
  FileSpreadsheet,
  FileText,
  FlaskConical,
  Layers,
  Minus,
  PanelRightClose,
  PanelRightOpen,
  Paperclip,
  Plus,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Wallet,
  X,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  botApi,
  BotApiError,
  defaultSpec,
  stateName,
  type Artifact,
  type Bot,
  type BotList,
  type BotSpec,
  type Memory,
  type MessageReceipt,
  type Runtime,
  type Snapshot,
  type Source,
  type TaskContext,
} from '@/lib/bot-api';
import {
  botDraftKey,
  loadSubmission,
  settleSubmission,
  stageSubmission,
  type BotSubmission,
  type StoredSubmission,
} from './bot-submission-store';
import { BotAttentionCard, BotConditionalOrders, BotConversationAttention, BotDelegationReceipt, LabSummary, type QuestionAnswerDelivery } from '../../../../shared/BotAttentionCard';
import { ActivityTimeline } from "@/components/agent/ActivityTimeline";
import { BotLiveActivity } from '../../../../shared/BotLiveActivity';
import { BotQuestionReply } from '../../../../shared/BotQuestionReply';
import { useBotQuestionDraft } from '../../../../shared/use-bot-question-draft';
import { BotArtifactReference } from '../../../../shared/BotArtifactReference';
import { BotFollowupReplay } from '../../../../shared/BotFollowupReplay';
import { BotObservationReplay, isBotObservationTrigger } from '../../../../shared/BotObservationReplay';
import { BotWhyPanel, type WhySelection } from '../../../../shared/BotWhyPanel';
import { BotModelCooldown } from '../../../../shared/BotModelCooldown';
import { BotRetryNotice } from '../../../../shared/BotRetryNotice';
import { BotDecisions } from '../../../../shared/BotDecisions';
import { latestTimestampMs, sortByRecency } from '../../../../shared/recency';
import { botAttachmentAccept, botAttachmentLimit, readBotAttachments, type BotAttachment } from '../../../../shared/bot-attachments';
import {
  conversationWarnings,
  focusAttention,
  isConversationAttention,
  latestQuestion,
  openBotRecordLink,
  questionReply,
  timeline,
  triggerLabel,
  workOutcomeLabel,
  type Attention,
  type Lab,
  type ResponsibilityTrigger,
} from '../../../../shared/bot-attention';
import { BotResearchSeries } from '../../../../shared/BotResearchSeries';
import '../../../../shared/bot-attention.css';
import './bots.css';

const Markdown = lazy(async () => ({ default: (await import('@/components/ui/MarkdownRenderer')).MarkdownRenderer }));
const responsibilityLabels: Partial<Record<ResponsibilityTrigger['kind'], string>> = {
  price_condition: '价格观察',
  announcement: '公告观察',
  work_events: '事件订阅',
};
const overviewWorkLimit = 4;
const defaultVisibleSources = 6;
const requestId = () => crypto.randomUUID();
const date = (value: string) =>
  new Date(value).toLocaleString('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });

function recentOverviewWork(view: Snapshot) {
  const responsibilities = view.responsibilities.map(item => ({
    id: `responsibility:${item.id}`,
    title: item.spec.objective,
    state: item.state,
    status: item.subscription_problem ? '待核对' : item.state === 'active' ? '已启用' : stateName(item.state),
    createdAt: item.created_at ?? '',
  }));
  const responsibilityIds = new Set(view.responsibilities.map(item => item.id));
  const work = view.work
    .filter(item => !item.responsibility_id || !responsibilityIds.has(item.responsibility_id))
    .map(item => ({
      id: `work:${item.id}`,
      title: item.title,
      state: item.state,
      status: workOutcomeLabel(item) ?? stateName(item.state),
      createdAt: item.created_at ?? item.updated_at,
    }));
  return [...work, ...responsibilities]
    .sort((first, second) => second.createdAt.localeCompare(first.createdAt))
    .slice(0, overviewWorkLimit);
}

function Prose({ text, openArtifact }: { text: string; openArtifact?: (id: string) => void }) {
  return (
    <div className="bot-prose" onClick={openArtifact && (event => openBotRecordLink(event, openArtifact))}>
      <Suspense fallback={<p>{text}</p>}>
        <Markdown>{text}</Markdown>
      </Suspense>
    </div>
  );
}

function ErrorMessage({ error }: { error: unknown }) {
  return error ? (
    <p role="alert" className="bot-error">
      {error instanceof Error ? error.message : '读取失败，请重试。'}
    </p>
  ) : null;
}

function Avatar({ name, active = false }: { name: string; active?: boolean }) {
  return (
    <span className="bot-avatar" data-active={active || undefined} aria-hidden="true">
      {name.trim().slice(0, 1)}
      {active ? <i className="bot-avatar-pulse" /> : null}
    </span>
  );
}

function useRefresh() {
  const client = useQueryClient();
  return () => {
    void client.invalidateQueries({ queryKey: ['bots'] });
  };
}

function BotLoadingSkeleton({ label }: { label: string }) {
  return (
    <div className="bot-skeleton-shell" role="status">
      <span className="sr-only">{label}</span>
      <div className="bot-skeleton-header" aria-hidden="true">
        <span className="bot-skeleton-circle" />
        <div className="bot-skeleton-lines">
          <span style={{ width: '140px', height: '16px' }} />
          <span style={{ width: '96px', height: '11px' }} />
        </div>
      </div>
      <div className="bot-skeleton-stream" aria-hidden="true">
        <div className="bot-skeleton-card" />
        <div className="bot-skeleton-card is-short" />
      </div>
      <p className="bot-skeleton-caption">{label}</p>
    </div>
  );
}

const welcomeStarters = [
  {
    label: '核对持仓与资金',
    prompt: '帮我核对当前模拟持仓结构、集中度与可用现金。',
    icon: Wallet,
    angle: -34,
  },
  {
    label: '盯着持仓重大公告',
    prompt: '帮我盯着当前持仓股票的重大公告，先建立观察基线。',
    icon: BellRing,
    angle: 26,
  },
  {
    label: '验证策略想法',
    prompt: '我想在一个独立实验模拟仓里验证一条交易假设，先帮我梳理验证口径。',
    icon: FlaskConical,
    angle: 82,
  },
] as const;

function BotWelcome({ bot, onSelectPrompt }: { bot: Bot; onSelectPrompt: (prompt: string) => void }) {
  const caps = bot.spec.capabilities;
  const capabilities = [
    caps.portfolio_readonly && '只读持仓',
    caps.web_research && '网页研究',
    caps.quantitative_research && '量化分析',
    caps.experimental_lab && '模拟实验',
  ].filter(label => typeof label === 'string');
  const [angle, setAngle] = useState(-34);
  const reduceMotion = useReducedMotion();
  return (
    <section className="bot-welcome" aria-label="开始交办">
      <div className="bot-welcome-hero">
        <div className="bot-welcome-copy">
          <div className="bot-welcome-identity">
            <span className="brand-mark" aria-hidden="true" />
            <span className="bot-welcome-role">{bot.is_primary ? '首席投资幕僚' : '专项研究席位'}</span>
          </div>
          <h2>今天想研究什么？</h2>
          <p>{bot.spec.instructions}</p>
          {capabilities.length > 0 && (
            <ul className="bot-welcome-caps" aria-label="已启用能力">
              {capabilities.map(label => <li key={label}>{label}</li>)}
            </ul>
          )}
        </div>
        <div className="bot-welcome-compass" aria-hidden="true">
          <svg viewBox="0 0 240 240" fill="none">
            <circle cx="120" cy="120" r="106" strokeWidth="1.2" />
            <circle cx="120" cy="120" r="84" strokeDasharray="1 10" strokeWidth="5" />
            <path d="M120 8v20M120 212v20M8 120h20M212 120h20" strokeWidth="1.5" />
            <circle cx="120" cy="120" r="46" strokeWidth="1.2" />
          </svg>
          <motion.span
            className="bot-compass-needle"
            animate={{ rotate: angle }}
            transition={{ duration: reduceMotion ? 0 : 0.42, ease: [0.22, 1, 0.36, 1] }}
          >
            <svg viewBox="0 0 120 160" fill="none">
              <path d="M60 12L88 90L60 78L32 90Z" fill="currentColor" />
              <path d="M60 148L32 70L60 82L88 70Z" fill="currentColor" opacity=".24" />
              <circle cx="60" cy="80" r="5" fill="currentColor" />
            </svg>
          </motion.span>
        </div>
      </div>
      <div className="bot-welcome-starters" role="group" aria-label="交办建议">
        {welcomeStarters.map(({ label, prompt, icon: StarterIcon, angle: nextAngle }) => (
          <button
            type="button"
            key={label}
            onPointerEnter={() => setAngle(nextAngle)}
            onFocus={() => setAngle(nextAngle)}
            onClick={() => onSelectPrompt(prompt)}
          >
            <span className="bot-starter-icon">
              <StarterIcon size={20} strokeWidth={1.65} aria-hidden="true" />
            </span>
            <span className="bot-starter-copy">
              <strong>{label}</strong>
              <small>{prompt}</small>
            </span>
            <ChevronRight size={16} className="bot-starter-arrow" aria-hidden="true" />
          </button>
        ))}
      </div>
    </section>
  );
}

export function BotsPage() {
  const { botId } = useParams();
  const [creating, setCreating] = useState(false);
  const [initialSkill, setInitialSkill] = useState<{ botId: string; instructions: string }>();
  const bots = useQuery({
    queryKey: ['bots', 'list'],
    queryFn: ({ signal }) => botApi<BotList>('', 'GET', undefined, signal),
    refetchInterval: 5000,
  });
  const navigate = useNavigate();
  useBreadcrumb(bots.data?.bots.find(bot => bot.id === botId)?.spec.name);
  const selected = botId ?? bots.data?.primary_bot_id;

  return (
    <div className={selected ? 'bots-page bots-detail' : 'workspace-page bots-page'}>
      {!bots.data ? (
        bots.isError ? (
          <div className="page-container">
            <QueryNotice title="无法读取 Bot 列表" error={bots.error} retry={() => void bots.refetch()} />
          </div>
        ) : (
          <BotLoadingSkeleton label="正在读取你的 Bot…" />
        )
      ) : (
        <>
          {selected ? (
            <BotStation
              key={selected}
              id={selected}
              runtime={bots.data.runtime}
              roster={bots.data.bots}
              onCreate={() => setCreating(true)}
              initialSkill={initialSkill?.botId === selected ? initialSkill.instructions : undefined}
              clearInitialSkill={() => setInitialSkill(undefined)}
            />
          ) : (
            <div className="page-container">
              <PageHeading
                icon={BotIcon}
                title="我的 Bot"
                actions={
                  <Button onClick={() => setCreating(true)}>
                    <Plus size={16} />
                    新建 Bot
                  </Button>
                }
              />
              {bots.data.bots.length ? (
                <div className="bot-roster">
                  {bots.data.bots.map(bot => (
                    <Link key={bot.id} to={`/bots/${bot.id}`} className="bot-person">
                      <Avatar name={bot.spec.name} />
                      <div>
                        <h2>{bot.spec.name}</h2>
                        <p>{bot.spec.instructions}</p>
                      </div>
                      <ChevronRight size={18} />
                    </Link>
                  ))}
                </div>
              ) : (
                <EmptyState icon={BotIcon} title="还没有 Bot" description="创建 Bot 后，可通过对话交办研究与跟进。" />
              )}
            </div>
          )}
          {creating ? (
            <BotEditor
              onClose={() => setCreating(false)}
              onSaved={(bot, skill) => {
                if (skill) setInitialSkill({ botId: bot.id, instructions: skill });
                setCreating(false);
                navigate(`/bots/${bot.id}`);
              }}
            />
          ) : null}
        </>
      )}
    </div>
  );
}

function RuntimeNotice({ runtime }: { runtime: Runtime }) {
  const text = !runtime.running
    ? '后台服务暂未运行，已发消息会在恢复后继续。'
    : !runtime.model_configured
      ? '尚未配置模型，完成配置后即可开始对话。'
      : runtime.error ?? (runtime.automatic ? '' : runtime.research_automatic
        ? '常规任务的后台跟进未开启。' : '后台自动跟进未开启。');
  return text ? (
    <p className="bot-notice" role="status">
      <span>{text}</span>
      {!runtime.model_configured ? <Link to="/settings">打开设置</Link> : null}
    </p>
  ) : null;
}

function TaskOrigin({ context }: { context: TaskContext }) {
  const query = new URLSearchParams({ run: context.run_id, step: context.step_id });
  return (
    <Link className="bot-text-link" to={`/jobs/${encodeURIComponent(context.job_id)}/workspace?${query}`}>
      查看关联任务
      <ChevronRight size={14} />
    </Link>
  );
}

function jobRunLink(jobId: string, runId: string) {
  return (
    <Link className="bot-text-link" to={`/jobs/${encodeURIComponent(jobId)}/workspace?run=${encodeURIComponent(runId)}`}>
      查看本次流程
      <ChevronRight size={14} />
    </Link>
  );
}

const MIN_BOT_PANEL_SIZE = 36;
const MAX_BOT_PANEL_SIZE = 58;

function BotPanelDivider({ size, onResize }: { size: number; onResize: (size: number) => void }) {
  const drag = useRef<{ pointer: number; x: number; size: number; width: number } | null>(null);
  function resize(value: number) {
    onResize(Math.max(MIN_BOT_PANEL_SIZE, Math.min(MAX_BOT_PANEL_SIZE, Math.round(value))));
  }

  return (
    <div
      className="bot-panel-divider"
      role="separator"
      tabIndex={0}
      aria-label="调整工作与设置面板宽度"
      aria-orientation="vertical"
      aria-controls="bot-work-panel"
      aria-valuemin={MIN_BOT_PANEL_SIZE}
      aria-valuemax={MAX_BOT_PANEL_SIZE}
      aria-valuenow={size}
      aria-valuetext={`工作与设置占 ${size}%`}
      onPointerDown={event => {
        if (event.button !== 0 || !event.isPrimary) return;
        const width = event.currentTarget.parentElement?.getBoundingClientRect().width;
        if (!width) return;
        drag.current = { pointer: event.pointerId, x: event.clientX, size, width };
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={event => {
        const start = drag.current;
        if (start?.pointer === event.pointerId) resize(start.size + (start.x - event.clientX) * 100 / start.width);
      }}
      onLostPointerCapture={() => { drag.current = null; }}
      onKeyDown={event => {
        const values: Record<string, number> = {
          ArrowLeft: size + 2,
          ArrowRight: size - 2,
          Home: MIN_BOT_PANEL_SIZE,
          End: MAX_BOT_PANEL_SIZE,
        };
        if (!Object.prototype.hasOwnProperty.call(values, event.key)) return;
        event.preventDefault();
        resize(values[event.key]);
      }}
    />
  );
}

function BotStation({
  id,
  runtime,
  roster,
  onCreate,
  initialSkill,
  clearInitialSkill,
}: {
  id: string;
  runtime: Runtime;
  roster: Bot[];
  onCreate: () => void;
  initialSkill?: string;
  clearInitialSkill: () => void;
}) {
  const [params] = useSearchParams();
  const reduceMotion = useReducedMotion();
  const [receiptRequest, setReceiptRequest] = useState<string | null>(null);
  const request = useCallback(<T,>(path: string, method?: string, body?: unknown) => botApi<T>(`/${id}${path}`, method, body), [id]);
  const snapshotPath = receiptRequest ? `/${id}?message_request_id=${encodeURIComponent(receiptRequest)}` : `/${id}`;
  const query = useQuery({
    queryKey: ['bots', id],
    queryFn: ({ signal }) => botApi<Snapshot>(snapshotPath, 'GET', undefined, signal),
    refetchInterval: 2000,
  });
  const requestedObservation = params.get('observation');
  const [observation, setObservation] = useState(requestedObservation);
  const [observationDuty, setObservationDuty] = useState<{ id: string; title: string }>();
  const [whySelection, setWhySelection] = useState<WhySelection>();
  const [drawer, setDrawer] = useState(params.has('work') || Boolean(requestedObservation));
  const [hudFolded, setHudFolded] = useState(false);
  const [showAllSources, setShowAllSources] = useState(false);
  const [tab, setTab] = useState(requestedObservation ? 'observations' : 'work');
  const returnControl = useRef<string | undefined>(undefined);
  useLayoutEffect(() => {
    if (!drawer || tab !== 'work' || !returnControl.current) return;
    document.getElementById(returnControl.current)?.focus();
    returnControl.current = undefined;
  }, [drawer, tab]);
  const [labId, setLabId] = useState<string | null>(null);
  const [labWork, setLabWork] = useState<{ id: string; title: string }>();
  const labQuery = useQuery({
    queryKey: ['bots', id, 'lab', labId],
    queryFn: ({ signal }) => botApi<Lab>(`/${id}/labs/${labId}`, 'GET', undefined, signal),
    enabled: drawer && tab === 'labs' && !!labId,
  });

  const [approvalTarget, setApprovalTarget] = useState<string | null>(null);
  const attentionTarget = approvalTarget ?? params.get('attention');
  const focusedAttention = useRef<string | null>(null);
  useEffect(() => {
    if (attentionTarget && focusedAttention.current !== attentionTarget && focusAttention(attentionTarget)) {
      focusedAttention.current = attentionTarget;
    }
  }, [attentionTarget, query.data]);

  const [editing, setEditing] = useState(false);
  const [studyTarget, setStudyTarget] = useState<{ id: string; decision?: string }>();
  const [viewing, setViewing] = useState<{ kind: 'artifacts' | 'sources'; id: string } | null>(null);
  const showObservation = useCallback((eventId: string) => {
    setViewing(null);
    setObservationDuty(undefined);
    setWhySelection(undefined);
    setObservation(eventId);
    setTab('observations');
    setDrawer(true);
  }, []);
  useEffect(() => {
    if (requestedObservation) showObservation(requestedObservation);
  }, [requestedObservation, showObservation]);
  useEffect(() => {
    const target = researchTarget(params);
    if (!target || requestedObservation) return;
    setStudyTarget(target);
    setViewing(null);
    setTab('artifacts');
    setDrawer(true);
  }, [params, requestedObservation]);

  const [resizedPanel, setResizedPanel] = useState<number>();
  const panelSize = resizedPanel ?? (viewing ? 48 : 42);
  const [steer, setSteer] = useState<{ id: string; revision?: number } | null>(null);
  const [atBottom, setAtBottom] = useState(true);
  const [sendingMessage, setSendingMessage] = useState(false);
  const seedDraft = useRef<(prompt: string) => void>(() => {});
  const [choicesReady, setChoicesReady] = useState(false);
  const [answerDelivery, setAnswerDelivery] = useState<QuestionAnswerDelivery>();
  const recoverAnswer = useRef<(rejected: boolean) => void>(() => {});
  const chooseQuestion = useRef<(card: Attention | null, suggestedChoice?: string) => void>(() => {});
  const finishSteering = useCallback((workId?: string) => setSteer(current => (current?.id === workId ? null : current)), []);
  const composer = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (!query.data || !initialSkill) return;
    seedDraft.current(`请为你自己拟一份专属 Skill，供我确认。要求如下：\n\n${initialSkill}`);
    clearInitialSkill();
    composer.current?.focus();
  }, [clearInitialSkill, initialSkill, query.data]);

  function openSplitPane(nextTab: string) {
    setViewing(null);
    setTab(nextTab);
    setDrawer(true);
  }

  function openReader(item: { kind: 'artifacts' | 'sources'; id: string }) {
    setViewing(item);
    setTab('artifacts');
    setDrawer(true);
  }

  function focusWorkComposer(workId: string) {
    chooseQuestion.current(null);
    setSteer({ id: workId });
    requestAnimationFrame(() => composer.current?.focus());
  }

  const refresh = useRefresh();
  function openApproval(attentionId: string) {
    focusedAttention.current = null;
    setApprovalTarget(attentionId);
    refresh();
  }

  const control = useMutation({
    mutationFn: ({ action, target_id }: { action: string; target_id?: string }) =>
      botApi(`/${id}/control`, 'POST', {
        request_id: requestId(),
        expected_revision: query.data!.bot.revision,
        action,
        target_id,
      }),
    onSuccess: refresh,
  });

  const messages = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const latest = query.data?.messages;
  const lastMessage = latest?.[latest.length - 1];
  const lastMessageId = lastMessage?.message_id;
  const lastMessageRole = lastMessage?.role;
  useLayoutEffect(() => {
    if (messages.current && (follow.current || lastMessageRole === 'user')) {
      messages.current.scrollTop = messages.current.scrollHeight;
    }
  }, [lastMessageId, lastMessageRole]);

  if (query.isPending) return <BotLoadingSkeleton label="正在读取对话…" />;
  if (!query.data) {
    return (
      <div className="page-container">
        <QueryNotice title="无法读取 Bot 对话" error={query.error} retry={() => void query.refetch()} />
      </div>
    );
  }

  const view = query.data;
  const overviewWork = !drawer && !hudFolded ? recentOverviewWork(view) : [];
  const historyWork = whySelection?.kind === 'work' ? view.work.find(work => work.id === whySelection.value) : undefined;
  const bot = view.bot;
  const orderedWork = sortByRecency(view.work, work => latestTimestampMs(work.updated_at, work.created_at));
  const orderedArtifacts = sortByRecency(view.artifacts, artifact => artifact.created_at);
  const sources = sortByRecency(
    view.sources.filter(source => source.collection !== 'conversation'),
    source => source.created_at,
  );
  const pending = view.attentions.filter(card => card.state === 'open' && !card.deadline_reached && !isConversationAttention(card.kind));
  const entries = timeline(view.messages, view.attentions);
  function researchLink(message: (typeof view.messages)[number]) {
    const study = message.metadata?.discovery_study;
    if (!view.has_discovery || message.role !== 'assistant' || !study) return null;
    return (
      <Button size="sm" variant="ghost" onClick={() => {
        setStudyTarget({ id: study, decision: message.message_id.replace(/^research-/, '') });
        openSplitPane('artifacts');
      }}>查看研究依据与跟踪</Button>
    );
  }
  function openObservationDuty(duty: { id: string; spec: { objective: string } }) {
    setObservationDuty({ id: duty.id, title: duty.spec.objective });
    setWhySelection(undefined);
    setObservation(null);
    setTab('observations');
  }

  const waiting = view.attentions.filter(card => card.state === 'waiting_price' && !card.deadline_reached);
  const live = view.runs.find(run => run.status === 'running' && run.activity);
  const running = view.runs.some(run => run.status === 'running');
  const inProgress = view.work.filter(work => ['queued', 'active', 'waiting_specialist'].includes(work.state)).length;
  const activeResponsibilities = view.responsibilities.filter(item => item.state === 'active').length;
  const unavailableLabs = view.unavailable_labs ?? [];
  const hasOwningWork = (workId?: string | null) => !!workId && view.work.some(work => work.id === workId);
  const matchesLabWork = (workId?: string | null) => labWork ? workId === labWork.id : !hasOwningWork(workId);
  const relatedLabs = view.labs.filter(item => matchesLabWork(item.work_id));
  const relatedUnavailableLabs = unavailableLabs.filter(item => matchesLabWork(item.work_id));
  const hasUnlinkedLabs = [...view.labs, ...unavailableLabs].some(item => !hasOwningWork(item.work_id));

  function openWorkLabs(work?: { id: string; title: string }) {
    setLabWork(work);
    const available = view.labs.filter(item => work ? item.work_id === work.id : !hasOwningWork(item.work_id));
    setLabId(available.length === 1 ? available[0].lab_id : null);
    setTab('labs');
  }

  const enabledDecisions = view.decisions.filter(item => item.enabled !== false).length;
  const activeMemoriesCount = view.memory.filter(item => item.state === 'active').length;
  const headerSeats = roster.filter(seat => seat.lifecycle !== 'archived' || seat.id === id);
  const allSeatsInHeader = headerSeats.length > 1 && headerSeats.length <= 4 && headerSeats.length === roster.length;
  const hasManageableWork =
    view.work.some(work => !['completed', 'cancelled'].includes(work.state)) ||
    activeResponsibilities > 0 ||
    waiting.length > 0;
  const lastTurnTime = lastMessage?.role === 'user' ? Date.parse(lastMessage.timestamp) : NaN;
  const awaitingTurnPickup =
    !running &&
    bot.lifecycle === 'active' &&
    runtime.running &&
    runtime.model_configured &&
    !view.execution?.limited_until &&
    !view.execution?.retry_after &&
    Number.isFinite(lastTurnTime) &&
    Date.now() - lastTurnTime < 45_000 &&
    !view.runs.some(run => run.created_at && Date.parse(run.created_at) >= lastTurnTime && run.status !== 'running');
  const isBusy = sendingMessage || running || inProgress > 0 || awaitingTurnPickup;
  const state = [
    bot.lifecycle !== 'active' ? stateName(bot.lifecycle) : '',
    inProgress ? `${inProgress} 项进行中` : running || sendingMessage || awaitingTurnPickup ? '思考中…' : '',
    waiting.length ? `${waiting.length} 张订单等待入区间` : '',
  ]
    .filter(Boolean)
    .join(' · ');

  return (
    <section className="bot-station bot-station-content" aria-label={bot.spec.name}>
      <header className="bot-station-header">
        <div className="bot-header-identity">
          <Avatar name={bot.spec.name} active={isBusy} />
          <div className="bot-header-titles">
            <div className="bot-header-title-row">
              <h1>{bot.spec.name}</h1>
              {bot.is_primary ? <span className="bot-seat-tag">主幕僚</span> : null}
            </div>
            {state ? (
              <button
                type="button"
                className="bot-status"
                data-active={isBusy || waiting.length > 0 || undefined}
                onClick={() => openSplitPane('work')}
              >
                <i aria-hidden="true" />
                {state}
              </button>
            ) : null}
          </div>
        </div>

        <div className="bot-header-actions">
          {headerSeats.length > 1 ? (
            <div className="bot-seat-pills" role="navigation" aria-label="切换席位">
              {headerSeats.slice(0, 4).map(seat => (
                <Link
                  key={seat.id}
                  to={seat.is_primary ? '/bots' : `/bots/${seat.id}`}
                  className="bot-seat-pill"
                  aria-current={seat.id === id ? 'page' : undefined}
                >
                  {seat.spec.name}
                </Link>
              ))}
            </div>
          ) : null}
        </div>
      </header>

      <div
        className="bot-workspace-split"
        data-split-open={drawer || undefined}
        style={drawer ? { '--bot-panel-size': `${panelSize}%` } as CSSProperties : undefined}
      >
        <div className="bot-main-column" data-hud-open={!drawer && !hudFolded ? 'true' : undefined}>
          {!drawer ? (
            <aside className="bot-hud-floating" aria-label="运行概览">
              {hudFolded ? (
                <div className="bot-hud-pill">
                  <button type="button" className="bot-hud-pill-expand" onClick={() => setHudFolded(false)} title="展开概览小卡片">
                    <span>概览</span>
                  </button>
                  <span className="bot-hud-pill-sep" aria-hidden="true" />
                  <button
                    type="button"
                    className="bot-hud-icon-btn"
                    aria-label="Bot 工作与设置"
                    title="展开右侧分屏详情"
                    onClick={() => openSplitPane('work')}
                  >
                    <PanelRightOpen size={14} />
                  </button>
                </div>
              ) : (
                <div className="bot-hud-card">
                  <div className="bot-hud-head">
                    <div className="bot-hud-title">
                      <strong>运行概览</strong>
                    </div>
                    <div className="bot-hud-head-actions">
                      <button
                        type="button"
                        className="bot-hud-icon-btn"
                        aria-label="收起概览小窗"
                        title="折叠为角标"
                        onClick={() => setHudFolded(true)}
                      >
                        <Minus size={13} />
                      </button>
                      <button
                        type="button"
                        className="bot-hud-icon-btn"
                        aria-label="Bot 工作与设置"
                        title="在右侧分屏展开详情与操作"
                        onClick={() => openSplitPane('work')}
                      >
                        <PanelRightOpen size={14} />
                      </button>
                    </div>
                  </div>

                  {overviewWork.length ? (
                    <ul className="bot-hud-work-list">
                      {overviewWork.map(item => (
                        <li className="bot-hud-work-row" key={item.id}>
                          <span className="bot-hud-work-name" title={item.title}>{item.title}</span>
                          <span className="bot-state-chip" data-state={item.state}>{item.status}</span>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="bot-hud-empty">暂无工作</p>
                  )}
                </div>
              )}
            </aside>
          ) : null}

      <AnimatePresence initial={false}>
        {pending.length ? (
          <motion.div
            className="bot-pending-bar"
            initial={reduceMotion ? false : { opacity: 0, y: -8 }}
            animate={{ opacity: 1, y: 0 }}
            exit={reduceMotion ? undefined : { opacity: 0, y: -8 }}
            transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
          >
            <button type="button" className="bot-pending-pill" onClick={() => focusAttention(pending[0].id)}>
              <span className="bot-pending-dot" aria-hidden="true" />
              <span>{pending.length} 项待你决定</span>
              <ChevronRight size={14} />
            </button>
          </motion.div>
        ) : null}
      </AnimatePresence>

      <div className="bot-banners">
        <RuntimeNotice runtime={runtime} />
        {view.conversation_issue && <p role="alert" className="bot-error">{conversationWarnings[view.conversation_issue]}</p>}
        <ErrorMessage error={control.error} />
        {query.isError ? (
          <div className="bot-notice">
            <span>同步中断，当前显示最近一次记录。</span>
          </div>
        ) : null}
        {bot.lifecycle === 'active' && !query.isError && view.execution?.retry_after && !view.execution.limited_until ? (
          <BotRetryNotice until={view.execution.retry_after} className="bot-notice" />
        ) : null}
        {view.execution?.limited_until ? (
          <BotModelCooldown
            until={view.execution.limited_until}
            probe={view.execution.model_probe}
            active={bot.lifecycle === 'active'}
            revision={bot.revision}
            request={request}
            refresh={refresh}
            className="bot-notice"
            buttonClass="bot-text-link"
          />
        ) : null}
        {bot.lifecycle === 'archived' ? (
          <div className="bot-notice">
            <span>已归档，历史与成果仍可查看。</span>
            <Button size="sm" onClick={() => control.mutate({ action: 'restore' })}>
              恢复 Bot
            </Button>
          </div>
        ) : null}
      </div>

      <div className="bot-chat">
        <div
          className="bot-messages"
          role="region"
          tabIndex={0}
          aria-label="对话记录"
          ref={messages}
          onScroll={event => {
            const { scrollTop, scrollHeight, clientHeight } = event.currentTarget;
            const nearBottom = scrollHeight - scrollTop - clientHeight < 80;
            follow.current = nearBottom;
            setAtBottom(nearBottom);
          }}
        >
          <div className="bot-messages-inner">
            {!view.conversation_issue && !view.messages.length && !view.attentions.length ? (
              <BotWelcome
                bot={bot}
                onSelectPrompt={prompt => {
                  seedDraft.current(prompt);
                  requestAnimationFrame(() => composer.current?.focus());
                }}
              />
            ) : (
              entries.map(({ key, message, card, series }) => {
                const notice = card && isConversationAttention(card.kind) ? (
                  <BotConversationAttention
                    card={card}
                    request={request}
                    refresh={refresh}
                    renderText={text => <Prose text={text} />}
                    messageText={message?.content}
                    workTitle={view.work.find(work => work.id === card.work_id)?.title}
                    onOpenObservation={showObservation}
                    choicesDisabled={!choicesReady}
                    onReply={choice => chooseQuestion.current(card, choice)}
                    answerDelivery={answerDelivery?.attentionId === card.id ? answerDelivery : undefined}
                    onRecoverAnswer={rejected => recoverAnswer.current(rejected)}
                  />
                ) : null;
                return (
                <div className="bot-timeline-node" key={key}>
                  {message ? (
                    <article className={`bot-message ${message.role}`}>
                      <div className="bot-message-byline">
                        {message.role !== 'user' ? <span className="bot-mini-monogram" aria-hidden="true">{bot.spec.name.trim().slice(0, 1)}</span> : null}
                        <strong>{message.role === 'user' ? '你' : bot.spec.name}</strong>
                        <time dateTime={message.timestamp}>{date(message.timestamp)}</time>
                      </div>
                      <div className="bot-message-surface">
                        {message.role === 'user' && message.metadata?.specialist && !message.content.includes(botMentionText(message.metadata.specialist)) ? (
                          <BotSpecialistLabel specialist={message.metadata.specialist} />
                        ) : null}
                        {notice ?? (series ? (
                          <BotResearchSeries messages={series} render={row => <>
                            <Prose text={row.content} />
                            {researchLink(row)}
                          </>} />
                        ) : <Prose
                          text={message.content}
                          openArtifact={
                            message.role === 'assistant' &&
                            (message.metadata?.premarket_run_id || message.metadata?.close_review_day || message.metadata?.weekly_run_id)
                              ? artifactId => openReader({ kind: 'artifacts', id: artifactId })
                              : undefined
                          }
                        />)}
                        {!series && researchLink(message)}
                        {message.metadata?.source_ids?.filter(sourceId => view.sources.find(s => s.id === sourceId)?.collection !== 'conversation')
                          .length ||
                        message.metadata?.task_context ||
                        ((message.metadata?.announcement_review_id ||
                          message.metadata?.risk_alert_event ||
                          message.metadata?.suspension_alert_event) &&
                          message.metadata.observation_event_id) ? (
                          <div className="bot-message-links">
                            {message.metadata?.source_ids
                              ?.filter(sourceId => view.sources.find(s => s.id === sourceId)?.collection !== 'conversation')
                              .map(sourceId => (
                                <button
                                  className="bot-text-link bot-source-chip"
                                  key={sourceId}
                                  onClick={() => openReader({ kind: 'sources', id: sourceId })}
                                >
                                  <FileText size={13} />
                                  {view.sources.find(s => s.id === sourceId)?.name ?? '查看资料'}
                                </button>
                              ))}
                            {message.metadata?.task_context ? <TaskOrigin context={message.metadata.task_context} /> : null}
                            {(message.metadata?.announcement_review_id ||
                              message.metadata?.risk_alert_event ||
                              message.metadata?.suspension_alert_event) &&
                            message.metadata.observation_event_id ? (
                              <button
                                className="bot-text-link bot-source-chip"
                                onClick={() => showObservation(message.metadata!.observation_event_id!)}
                              >
                                <ShieldCheck size={13} />
                                {message.metadata.suspension_alert_event
                                  ? '查看停牌依据'
                                  : message.metadata.risk_alert_event
                                    ? '查看风控记录'
                                    : '查看公告依据'}
                              </button>
                            ) : null}
                          </div>
                        ) : null}
                        {message.metadata?.delegation_receipt ? (
                          <BotDelegationReceipt
                            receipt={message.metadata.delegation_receipt}
                            onOpen={artifactId => openReader({ kind: 'artifacts', id: artifactId })}
                          />
                        ) : null}
                        {message.metadata?.artifact_id && !message.metadata.delegation_receipt ? (
                          <button
                            className="bot-artifact-link"
                            onClick={() => openReader({ kind: 'artifacts', id: message.metadata!.artifact_id! })}
                          >
                            <span className="bot-artifact-icon" aria-hidden="true">
                              <FileSpreadsheet size={18} />
                            </span>
                            <span className="bot-artifact-copy">
                              <strong>查看研究成果</strong>
                              <small>打开已核验原件与引证依据</small>
                            </span>
                            <ChevronRight size={16} />
                          </button>
                        ) : null}
                      </div>
                    </article>
                  ) : notice ? (
                    <article className="bot-message assistant">
                      <div className="bot-message-byline"><strong>{bot.spec.name}</strong></div>
                      <div className="bot-message-surface">{notice}</div>
                    </article>
                  ) : null}
                  {card && !notice ? (
                    <BotAttentionCard
                      card={card}
                      request={request}
                      refresh={refresh}
                      renderText={text => <Prose text={text} />}
                    />
                  ) : null}
                </div>
                );
              })
            )}
            {live?.activity ? <ActivityTimeline activity={live.activity} running /> : null}
            <BotLiveActivity
              botName={bot.spec.name}
              runs={view.runs}
              work={view.work}
              sending={sendingMessage}
              queuedReply={awaitingTurnPickup}
              onOpenWork={() => {
                setTab('work');
                setDrawer(true);
              }}
            />
          </div>
        </div>

        <AnimatePresence initial={false}>
          {!atBottom && view.messages.length > 0 ? (
            <motion.div
              className="bot-jump-bottom-bar"
              initial={reduceMotion ? false : { opacity: 0, y: 6 }}
              animate={{ opacity: 1, y: 0 }}
              exit={reduceMotion ? undefined : { opacity: 0, y: 6 }}
              transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
            >
              <button
                type="button"
                className="bot-jump-bottom"
                onClick={() => {
                  follow.current = true;
                  setAtBottom(true);
                  messages.current?.scrollTo({ top: messages.current.scrollHeight, behavior: reduceMotion ? 'auto' : 'smooth' });
                }}
              >
                <ChevronDown size={14} />
                <span>回到最新</span>
              </button>
            </motion.div>
          ) : null}
        </AnimatePresence>
      </div>
      </div>

      {drawer ? <BotPanelDivider size={panelSize} onResize={setResizedPanel} /> : null}

      {drawer ? (
        <aside
          id="bot-work-panel"
          role="dialog"
          aria-modal="false"
          className="bot-split-pane bot-drawer"
          aria-label="Bot 工作与设置"
        >
          <div className="bot-drawer-surface">
            <div className="bot-drawer-header bot-row-spread">
              <div className="bot-drawer-heading">
                <Layers size={17} className="bot-drawer-icon" aria-hidden="true" />
                <h2>工作与设置</h2>
              </div>
              <Button
                variant="ghost"
                size="icon"
                aria-label="关闭"
                title="收起右侧分屏"
                onClick={() => {
                  setViewing(null);
                  setDrawer(false);
                }}
              >
                <PanelRightClose size={17} />
              </Button>
            </div>

            {viewing ? (
              <ArtifactView botId={id} item={viewing} onBack={() => setViewing(null)}
                backLabel={tab === 'observations' && whySelection?.kind === 'work' ? '返回工作记录' : undefined} />
            ) : (
            <Tabs defaultValue="work" value={tab === 'decisions' || tab === 'memory' ? 'seats' : tab === 'labs' || tab === 'observations' ? 'work' : tab} onValueChange={setTab} className="bot-drawer-tabs">
              <div className="bot-drawer-tablist-wrap">
                <TabsList>
                  {(
                    [
                      ['work', '工作'],
                      ['artifacts', '成果'],
                      ['seats', '设置'],
                    ] as const
                  ).map(([key, title]) => (
                    <TabsTrigger value={key} key={key}>
                      {title}
                    </TabsTrigger>
                  ))}
                </TabsList>
              </div>

              <TabsContent value="work" className="bot-section">
                {tab !== 'work' ? (
                  <div className="bot-subview-bar">
                    <button type="button" className="bot-panel-back" onClick={() => setTab('work')}>
                      <ArrowLeft size={14} aria-hidden="true" />
                      <span>返回工作</span>
                    </button>
                  </div>
                ) : null}
                {tab === 'work' ? (<>
                <div className="bot-section-title">
                  <div>
                    <h2>正在负责</h2>
                  </div>
                  {view.work.length ? (
                    <span className="bot-section-count">{view.work.length} 项</span>
                  ) : null}
                </div>

                <BotConditionalOrders
                  cards={view.attentions}
                  request={request}
                  refresh={refresh}
                  onOpen={cardId => {
                    requestAnimationFrame(() => focusAttention(cardId));
                  }}
                />

                {!view.work.length && !view.responsibilities.length && !waiting.length ? (
                  <div className="bot-panel-empty">
                    <Sparkles size={20} aria-hidden="true" />
                    <p className="bot-muted">暂无进行中的事项</p>
                  </div>
                ) : (
                  <div className="bot-card-stack">
                    {orderedWork.map(work => {
                      const run = view.runs.find(item => item.work_id === work.id && item.activity);
                      const artifact = orderedArtifacts.find(item => item.work_id === work.id);
                      const labs = [...view.labs, ...unavailableLabs].filter(item => item.work_id === work.id);
                      const duty = view.responsibilities.find(item => item.id === work.responsibility_id && isBotObservationTrigger(item.spec.trigger.kind));
                      const canStopOrSteer = !['completed', 'cancelled'].includes(work.state) && (!work.delegation_state || work.delegation_state === 'pending');
                      const canResume =
                        bot.lifecycle === 'active' &&
                        !work.cascade_stopped &&
                        !work.delegation_state &&
                        (!work.close_review || work.close_review.state === 'queued') &&
                        (['failed', 'paused'].includes(work.state) || (work.state === 'waiting_source' && !work.intraday_watch_status));
                      return (
                      <article className="bot-work-card" key={work.id} data-state={work.state}>
                        <div className="bot-work-card-head">
                          <h3>{work.title}</h3>
                          <span className="bot-state-chip" data-state={work.state}>
                            {workOutcomeLabel(work) ?? stateName(work.state)}
                          </span>
                        </div>
                        <WorkObjective text={work.objective} />
                        {work.task_context ? <TaskOrigin context={work.task_context} /> : null}
                        {work.discovery_links?.map(link => <Button key={link.study_id + '/' + link.revision} size="sm" variant="ghost"
                          onClick={() => {
                            setStudyTarget({ id: link.report_id, decision: link.study_id });
                            openSplitPane('artifacts');
                          }}>
                          {link.day} · {link.revision !== work.revision ? '原版本判断' : link.pending ? '待附入的判断' : '查看原判断'}
                        </Button>)}
                        {work.outcome ? <WorkOutcome text={work.outcome} /> : null}
                        {run?.activity ? (
                          <details className="bot-work-telemetry">
                            <summary>执行记录</summary>
                            <ActivityTimeline activity={run.activity} running={run.status === 'running'} />
                          </details>
                        ) : null}
                        {work.has_followup_history ? (
                          <div className="bot-work-telemetry">
                            <BotFollowupReplay workId={work.id} request={request} />
                          </div>
                        ) : null}
                        <div className="bot-actions bot-work-card-actions">
                          {artifact ? (
                            <Button size="sm" variant="outline" data-tone="primary" onClick={() => openReader({ kind: 'artifacts', id: artifact.id })}>查看成果</Button>
                          ) : null}
                          {canResume ? (
                            <Button
                              variant="outline"
                              size="sm"
                              data-tone="primary"
                              onClick={() => control.mutate({ action: 'resume_work', target_id: work.id })}
                            >
                              继续工作
                            </Button>
                          ) : null}
                          {labs.length ? (
                            <Button size="sm" variant="outline" id={`bot-work-labs-${work.id}`} onClick={event => { returnControl.current = event.currentTarget.id; openWorkLabs(work); }}>查看实验仓{labs.length > 1 ? `（${labs.length}）` : ''}</Button>
                          ) : null}
                          {duty ? (
                            <Button size="sm" variant="outline" id={`bot-work-observation-${work.id}`} onClick={event => { returnControl.current = event.currentTarget.id; openObservationDuty(duty); }}>查看观察记录</Button>
                          ) : null}
                          <Button
                            variant="outline"
                            size="sm"
                            id={`bot-work-history-${work.id}`}
                            onClick={event => {
                              returnControl.current = event.currentTarget.id;
                              setObservation(null);
                              setObservationDuty(undefined);
                              setWhySelection({ kind: 'work', value: work.id });
                              setTab('observations');
                            }}
                          >
                            查看工作记录
                          </Button>
                          {canStopOrSteer ? (
                            <>
                              {!work.cascade_stopped && !work.close_review && !work.delegation_state ? (
                                <Button variant="outline" size="sm" onClick={() => focusWorkComposer(work.id)}>
                                  补充要求
                                </Button>
                              ) : null}
                              <Button
                                variant="outline"
                                size="sm"
                                data-tone="danger"
                                className="bot-action-end"
                                disabled={control.isPending}
                                onClick={() => control.mutate({ action: 'stop_work', target_id: work.id })}
                              >
                                停止这项工作
                              </Button>
                            </>
                          ) : null}
                        </div>
                      </article>
                    );
                    })}
                  </div>
                )}

                {view.responsibilities.length ? (
                  <>
                    <div className="bot-section-title bot-subsection-heading">
                      <h2>长期职责</h2>
                      <span className="bot-section-count">{view.responsibilities.length} 项</span>
                    </div>
                    <div className="bot-card-stack">
                      {view.responsibilities.map(r => {
                        const kind = r.spec.trigger.kind;
                        const hasObservation = isBotObservationTrigger(kind);
                        return (
                          <article className="bot-work-card" key={r.id} data-state={r.state}>
                            <div className="bot-work-card-head">
                              <h3>{r.spec.objective}</h3>
                              <span className="bot-state-chip" data-state={r.state}>
                                {r.state === 'active' ? responsibilityLabels[kind] ?? '持续跟进' : stateName(r.state)}
                              </span>
                            </div>
                            <p className="bot-work-objective">{triggerLabel(r.spec.trigger)}</p>
                            {r.subscription_problem ? (
                              <p className="bot-notice bot-inline-notice">实验仓持仓暂时无法读取，事件已保留待核对。</p>
                            ) : null}
                            {hasObservation || r.state === 'active' ? (
                              <div className="bot-actions bot-work-card-actions">
                                {hasObservation ? (
                                  <Button size="sm" variant="outline" id={`bot-duty-observation-${r.id}`} onClick={event => { returnControl.current = event.currentTarget.id; openObservationDuty(r); }}>查看观察记录</Button>
                                ) : null}
                                {r.state === 'active' ? (
                                  <Button
                                    size="sm"
                                    variant="outline"
                                    data-tone="danger"
                                    className="bot-action-end"
                                    onClick={() => control.mutate({ action: 'end_responsibility', target_id: r.id })}
                                  >
                                    {kind === 'work_events' ? '结束订阅' : '结束职责'}
                                  </Button>
                                ) : null}
                              </div>
                            ) : null}
                          </article>
                        );
                      })}
                    </div>
                  </>
                ) : null}

                {(bot.lifecycle !== 'archived' && (bot.lifecycle === 'paused' || hasManageableWork)) || hasUnlinkedLabs ? (
                  <div className="bot-work-footer">
                    {bot.lifecycle !== 'archived' && (bot.lifecycle === 'paused' || hasManageableWork) && waiting.length ? (
                      <p className="bot-muted">暂停后，已挂出的当日条件单仍继续有效。</p>
                    ) : null}
                    <div className="bot-actions bot-work-footer-actions">
                      {bot.lifecycle !== 'archived' && (bot.lifecycle === 'paused' || hasManageableWork) ? (
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={control.isPending}
                          onClick={() => control.mutate({ action: bot.lifecycle === 'paused' ? 'resume_all' : 'pause_all' })}
                        >
                          {bot.lifecycle === 'paused' ? '恢复全部工作' : '暂停全部工作'}
                        </Button>
                      ) : null}
                      {hasUnlinkedLabs ? (
                        <Button variant="outline" size="sm" onClick={() => openWorkLabs()}>查看未关联工作的历史实验仓</Button>
                      ) : null}
                    </div>
                  </div>
                ) : null}
                </>) : null}
                {tab === 'observations' && whySelection ? (
                  <BotWhyPanel key={whySelection.value} request={request} buttonClass="bot-text-link"
                    initial={whySelection} work={historyWork ? { ...historyWork, stateLabel: workOutcomeLabel(historyWork) ?? stateName(historyWork.state) } : undefined}
                    openApproval={openApproval} openArtifact={id => setViewing({ kind: 'artifacts', id })} jobRunLink={jobRunLink}
                    renderMarkdown={text => <Prose text={text} />} />
                ) : null}
                {tab === 'observations' && !whySelection && (observation || observationDuty) ? (
                <BotObservationReplay
                  key={observation ?? observationDuty?.id ?? 'all'}
                  request={request}
                  buttonClass="bot-text-link"
                  rowClass="bot-work-card"
                  openApproval={openApproval}
                  eventId={observation}
                  duty={observationDuty}
                  openDuty={id => {
                    const duty = view.responsibilities.find(item => item.id === id);
                    if (duty) openObservationDuty(duty);
                  }}
                  canOpenDuty={id => view.responsibilities.some(item => item.id === id)}
                  jobRunLink={jobRunLink}
                />
                ) : null}
                {tab === 'labs' ? (<>
                <div className="bot-section-title">
                  <div>
                    <h2>{labWork ? `${labWork.title} · 实验仓` : '历史实验仓'}</h2>
                    <p className="bot-section-subtitle">与主账户完全隔离的策略验证沙盒。</p>
                  </div>
                </div>
                {relatedUnavailableLabs.map(lab => (
                  <p className="bot-notice bot-inline-notice" key={lab.id}>
                    「{lab.name}」暂时无法读取。
                  </p>
                ))}
                {!relatedLabs.length && !relatedUnavailableLabs.length ? (
                  <p className="bot-muted">这里暂无可查看的实验仓。</p>
                ) : (
                  <div className="bot-card-stack">
                    {relatedLabs.map(lab => {
                      const expanded = labId === lab.lab_id;
                      return (
                        <article className="bot-work-card" key={lab.lab_id}>
                          <button
                            className="bot-lab-toggle"
                            onClick={() => setLabId(expanded ? null : lab.lab_id)}
                            aria-expanded={expanded}
                          >
                            <span className="bot-file-icon" aria-hidden="true">
                              <FlaskConical size={17} />
                            </span>
                            <span className="bot-lab-toggle-title">
                              {lab.name}
                              {lab.state === 'archived' ? ' · 已归档' : ''}
                            </span>
                            <ChevronDown
                              size={16}
                              className="bot-lab-chevron"
                              data-open={expanded || undefined}
                            />
                          </button>
                          {expanded ? (
                            <div className="bot-lab-detail">
                              <LabSummary lab={labQuery.data ?? lab} />
                              {labQuery.isFetching ? <p role="status" className="bot-muted">正在更新行情…</p> : null}
                              {labQuery.isError ? (
                                <QueryNotice title="无法更新实验仓" error={labQuery.error} retry={() => void labQuery.refetch()} />
                              ) : null}
                              {lab.state !== 'archived' ? (
                                <div className="bot-actions">
                                  <ConfirmButton
                                    variant="outline"
                                    size="sm"
                                    title="归档实验仓？"
                                    description="归档后实验仓停止交易，已有记录仍可查看。"
                                    confirmLabel="归档实验仓"
                                    onConfirm={() => control.mutate({ action: 'archive_lab', target_id: lab.lab_id })}
                                  >
                                    归档实验仓
                                  </ConfirmButton>
                                </div>
                              ) : null}
                            </div>
                          ) : null}
                        </article>
                      );
                    })}
                  </div>
                )}
                </>) : null}
              </TabsContent>

              <TabsContent value="artifacts" className="bot-section">
                {view.has_discovery && <>
                  <HoldingComparisons key={'portfolio-' + id} botId={id} />
                  <DiscoveryInbox key={id} botId={id} requested={studyTarget} />
                </>}
                <div className="bot-section-title">
                  <div>
                    <h2>研究成果</h2>
                    <p className="bot-section-subtitle">按工作保存的研究报告和阶段性结论。</p>
                  </div>
                  {view.artifacts.length ? (
                    <span className="bot-section-count">{view.artifacts.length} 份</span>
                  ) : null}
                </div>
                {!view.artifacts.length ? (
                  <div className="bot-panel-empty">
                    <FileText size={20} aria-hidden="true" />
                    <p className="bot-muted">暂无研究报告</p>
                  </div>
                ) : (
                  <div className="bot-file-stack">
                    {orderedArtifacts.map((artifact: Artifact) => (
                      <button
                        className="bot-file-row"
                        key={artifact.id}
                        onClick={() => setViewing({ kind: 'artifacts', id: artifact.id })}
                      >
                        <span className="bot-file-icon" aria-hidden="true">
                          <FileSpreadsheet size={17} />
                        </span>
                        <span className="bot-file-copy">
                          <strong>{artifact.title}</strong>
                          <small className="bot-file-meta-row">
                            <span className="bot-version-tag">第 {artifact.revision} 版</span>
                            <span>{date(artifact.created_at)}</span>
                            {artifact.evidence_state === 'partial' ? (
                              <span className="bot-evidence-tag" data-state="partial">部分完成</span>
                            ) : artifact.evidence_state === 'validated' || artifact.evidence_state === 'complete' ? (
                              <span className="bot-evidence-tag" data-state="validated">已核验</span>
                            ) : null}
                          </small>
                        </span>
                        <ChevronRight size={15} className="bot-file-arrow" aria-hidden="true" />
                      </button>
                    ))}
                  </div>
                )}
                {sources.length ? (
                  <>
                    <div className="bot-section-title bot-subsection-heading">
                      <h2>你提供的资料</h2>
                      <span className="bot-section-count">{sources.length} 份</span>
                    </div>
                    <div className="bot-file-stack">
                      {(showAllSources ? sources : sources.slice(0, defaultVisibleSources)).map((source: Source) => (
                        <button
                          className="bot-file-row"
                          key={source.id}
                          onClick={() => setViewing({ kind: 'sources', id: source.id })}
                        >
                          <span className="bot-file-icon is-muted" aria-hidden="true">
                            <FileText size={16} />
                          </span>
                          <span className="bot-file-copy">
                            <strong>{source.name}</strong>
                            <small className="bot-file-meta-row">
                              <span>{date(source.created_at)}</span>
                            </small>
                          </span>
                          <ChevronRight size={15} className="bot-file-arrow" aria-hidden="true" />
                        </button>
                      ))}
                    </div>
                    {sources.length > defaultVisibleSources ? (
                      <div className="bot-sources-more">
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => setShowAllSources(current => !current)}
                        >
                          {showAllSources ? '收起资料列表' : `展开全部 ${sources.length} 份资料`}
                        </Button>
                      </div>
                    ) : null}
                  </>
                ) : null}
              </TabsContent>

              <TabsContent value="seats" className="bot-section">
                {tab !== 'seats' ? (
                  <div className="bot-subview-bar">
                    <button type="button" className="bot-panel-back" onClick={() => setTab('seats')}>
                      <ArrowLeft size={14} aria-hidden="true" />
                      <span>返回设置</span>
                    </button>
                  </div>
                ) : null}
                {tab === 'seats' ? (<>
                <div className="bot-section-title">
                  <div>
                    <h2>席位与偏好</h2>
                    <p className="bot-section-subtitle">管理当前幕僚席位、主动跟进权限与专属治理规则。</p>
                  </div>
                </div>
                <article className="bot-seat-profile">
                  <div className="bot-seat-profile-head">
                    <Avatar name={bot.spec.name} active={isBusy} />
                    <div className="bot-nav-copy">
                      <div className="bot-seat-name-row">
                        <strong>{bot.spec.name}</strong>
                        {bot.is_primary ? <span className="bot-role-tag">主幕僚</span> : null}
                      </div>
                      <small>
                        {bot.lifecycle === 'active'
                          ? bot.spec.autonomy_enabled
                            ? '后台主动跟进已开启'
                            : '仅响应手动对话'
                          : stateName(bot.lifecycle)}
                      </small>
                    </div>
                    <span
                      className="bot-state-chip"
                      data-state={bot.lifecycle === 'active' ? (bot.spec.autonomy_enabled ? 'active' : 'paused') : bot.lifecycle}
                    >
                      {bot.lifecycle === 'active' ? (bot.spec.autonomy_enabled ? '自动跟进' : '手动模式') : stateName(bot.lifecycle)}
                    </span>
                  </div>
                  {bot.spec.instructions ? (
                    <p className="bot-seat-instructions">{bot.spec.instructions}</p>
                  ) : null}
                  <div className="bot-actions bot-seat-profile-actions">
                    <Button size="sm" variant="outline" data-tone="primary" onClick={() => setEditing(true)}>
                      <SlidersHorizontal size={13.5} aria-hidden="true" />
                      Bot 设置
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={control.isPending || bot.lifecycle === 'archived'}
                      onClick={() => control.mutate({ action: bot.spec.autonomy_enabled ? 'pause_autonomy' : 'resume_autonomy' })}
                    >
                      {bot.spec.autonomy_enabled ? '暂停主动跟进' : '开启主动跟进'}
                    </Button>
                    {!bot.is_primary && bot.lifecycle !== 'archived' ? (
                      <Button size="sm" variant="outline" disabled={control.isPending} onClick={() => control.mutate({ action: 'set_primary' })}>
                        设为主幕僚
                      </Button>
                    ) : null}
                    <Button
                      size="sm"
                      variant="outline"
                      className="bot-action-end"
                      onClick={() => {
                        setDrawer(false);
                        onCreate();
                      }}
                    >
                      <Plus size={13.5} aria-hidden="true" />
                      新建 Bot
                    </Button>
                  </div>
                </article>

                {roster.length > 1 ? (
                  <div className="bot-seat-switcher" data-in-header={allSeatsInHeader || undefined}>
                    <h3 className="bot-group-eyebrow">切换席位</h3>
                    <div className="bot-seat-list">
                      {roster.map(seat => (
                        <Link
                          to={seat.is_primary ? '/bots' : `/bots/${seat.id}`}
                          key={seat.id}
                          className="bot-nav-item"
                          aria-current={seat.id === id ? 'page' : undefined}
                          onClick={() => setDrawer(false)}
                        >
                          <Avatar name={seat.spec.name} />
                          <span className="bot-nav-copy">
                            <strong>
                              {seat.spec.name}
                              {seat.is_primary ? ' · 主幕僚' : ''}
                            </strong>
                            <small>{seat.lifecycle === 'active' ? (seat.spec.autonomy_enabled ? '主动跟进已开启' : '仅手动交流') : stateName(seat.lifecycle)}</small>
                          </span>
                          <ChevronRight size={15} />
                        </Link>
                      ))}
                    </div>
                  </div>
                ) : null}

                <DailyResearch key={id} botId={id} onView={view.has_discovery ? () => {
                  setStudyTarget(undefined);
                  openSplitPane('artifacts');
                } : undefined} />
                <div className="bot-settings-hub">
                  <h3 className="bot-group-eyebrow">规则与记忆</h3>
                  <div className="bot-settings-group">
                    <button
                      type="button"
                      className="bot-settings-row"
                      aria-labelledby="bot-settings-decisions-title"
                      aria-describedby="bot-settings-decisions-desc"
                      onClick={() => setTab('decisions')}
                    >
                      <span className="bot-settings-row-icon" aria-hidden="true">
                        <ShieldCheck size={16} />
                      </span>
                      <span className="bot-settings-row-copy">
                        <strong id="bot-settings-decisions-title">我的决定</strong>
                        <small id="bot-settings-decisions-desc">同类事项自动处理规则与已排除的不做清单</small>
                      </span>
                      <span className="bot-settings-row-meta" aria-hidden="true">
                        <span className="bot-pill-count" data-muted={!enabledDecisions || undefined}>
                          {enabledDecisions ? `${enabledDecisions} 条生效` : view.decisions.length ? `${view.decisions.length} 条` : '0'}
                        </span>
                        <ChevronRight size={15} className="bot-settings-row-arrow" />
                      </span>
                    </button>
                    <button
                      type="button"
                      className="bot-settings-row"
                      aria-labelledby="bot-settings-memory-title"
                      aria-describedby="bot-settings-memory-desc"
                      onClick={() => setTab('memory')}
                    >
                      <span className="bot-settings-row-icon" aria-hidden="true">
                        <Brain size={16} />
                      </span>
                      <span className="bot-settings-row-copy">
                        <strong id="bot-settings-memory-title">记忆</strong>
                        <small id="bot-settings-memory-desc">仅对当前席位生效的研究口径与关注边界</small>
                      </span>
                      <span className="bot-settings-row-meta" aria-hidden="true">
                        <span className="bot-pill-count" data-muted={!activeMemoriesCount || undefined}>
                          {activeMemoriesCount ? `${activeMemoriesCount} 条` : '0'}
                        </span>
                        <ChevronRight size={15} className="bot-settings-row-arrow" />
                      </span>
                    </button>
                  </div>
                </div>
                </>) : null}
                {tab === 'decisions' ? (<>
                <BotDecisions
                  records={view.decisions}
                  attentions={view.attentions}
                  responsibilities={view.responsibilities}
                  request={botApi}
                  refresh={refresh}
                  openAttention={openApproval}
                  buttonClass="bot-text-link"
                />
                </>) : null}
                {tab === 'memory' ? (<>
                <MemoryPanel id={id} memories={view.memory} />
                </>) : null}
              </TabsContent>

              <div className="bot-drawer-errors">
                <ErrorMessage error={control.error} />
              </div>
            </Tabs>
            )}
          </div>
        </aside>
      ) : null}

        <Composer
          id={id}
          inputRef={composer}
          seats={roster}
          allowSpecialist={Boolean(bot.is_primary && bot.lifecycle === 'active')}
          archived={bot.lifecycle === 'archived'}
          historyUnavailable={Boolean(view.conversation_issue)}
          work={steer}
          workItems={view.work}
          seedRef={seedDraft}
          questionRef={chooseQuestion}
          recoverAnswerRef={recoverAnswer}
          onAnswerDelivery={setAnswerDelivery}
          onChoicesReady={setChoicesReady}
          suggestedQuestion={latestQuestion(entries, view.attentions)}
          attentions={view.attentions}
          onSelectWork={setSteer}
          onSentWork={finishSteering}
          onSendingChange={setSendingMessage}
          receipt={view.message_receipt}
          onReceiptRequest={setReceiptRequest}
        />
      </div>

      {editing ? (
        <BotEditor
          bot={bot}
          onClose={() => setEditing(false)}
          onSaved={() => setEditing(false)}
          onArchive={() => {
            control.mutate({ action: 'archive' });
            setEditing(false);
          }}
        />
      ) : null}
    </section>
  );
}

function Composer({
  id,
  inputRef,
  seats,
  allowSpecialist,
  archived,
  historyUnavailable,
  work,
  workItems,
  seedRef,
  questionRef,
  recoverAnswerRef,
  onAnswerDelivery,
  onChoicesReady,
  suggestedQuestion,
  attentions,
  onSelectWork,
  onSentWork,
  onSendingChange,
  receipt,
  onReceiptRequest,
}: {
  id: string;
  inputRef: RefObject<HTMLTextAreaElement | null>;
  seats: Bot[];
  allowSpecialist: boolean;
  archived: boolean;
  historyUnavailable: boolean;
  work: { id: string; revision?: number } | null;
  workItems: Snapshot['work'];
  seedRef?: RefObject<(prompt: string) => void>;
  questionRef: RefObject<(card: Attention | null, suggestedChoice?: string) => void>;
  recoverAnswerRef: RefObject<(rejected: boolean) => void>;
  onAnswerDelivery: (delivery?: QuestionAnswerDelivery) => void;
  onChoicesReady: (ready: boolean) => void;
  suggestedQuestion?: Attention;
  attentions: Attention[];
  onSelectWork: (work: { id: string; revision?: number } | null) => void;
  onSentWork: (workId?: string) => void;
  onSendingChange?: (sending: boolean) => void;
  receipt?: MessageReceipt | null;
  onReceiptRequest: (requestId: string | null) => void;
}) {
  const [params, setParams] = useSearchParams();
  const taskJob = params.get('task_job'),
    taskRun = params.get('task_run'),
    taskStep = params.get('task_step');
  const taskContext: TaskContext | undefined =
    taskJob && taskRun && taskStep ? { job_id: taskJob, run_id: taskRun, step_id: taskStep } : undefined;
  function selectTask(context?: TaskContext) {
    const next = new URLSearchParams(params);
    for (const key of ['task_job', 'task_run', 'task_step']) next.delete(key);
    if (context) {
      next.set('task_job', context.job_id);
      next.set('task_run', context.run_id);
      next.set('task_step', context.step_id);
    }
    if (next.toString() !== params.toString()) setParams(next, { replace: true });
  }

  const storageKey = botDraftKey(id);
  const readTextDraft = useCallback(() => {
    try {
      return localStorage.getItem(storageKey) ?? '';
    } catch {
      return '';
    }
  }, [storageKey]);
  const [content, setContent] = useState(readTextDraft);
  const [files, setFiles] = useState<BotAttachment[]>([]);
  const [reading, setReading] = useState(false);
  const [fileError, setFileError] = useState<unknown>(null);
  const [draftError, setDraftError] = useState<unknown>(null);
  const [record, setRecord] = useState<StoredSubmission | null>();
  const [readingError, setReadingError] = useState(false);
  const [readAttempt, setReadAttempt] = useState(0);
  const [editingRejected, setEditingRejected] = useState<string | null>(null);
  const [dropping, setDropping] = useState(false);
  const sendLock = useRef(false);
  const answeredQuestions = useRef(new Set<string>());
  const generation = useRef(0);
  const mounted = useRef(false);
  const refresh = useRefresh();
  const { reply, save: saveReply, reset: resetReply } = useBotQuestionDraft(
    storageKey, content, work || taskContext || files.length ? undefined : suggestedQuestion,
  );

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      generation.current += 1;
    };
  }, []);
  useEffect(() => {
    let active = true;
    loadSubmission(id)
      .then(saved => {
        if (active) setRecord(saved);
      })
      .catch(() => {
        if (active) setReadingError(true);
      });
    return () => {
      active = false;
    };
  }, [id, readAttempt]);

  const editText = useCallback(
    (value: string) => {
      setContent(value);
      try {
        localStorage.setItem(storageKey, value);
        setDraftError(null);
      } catch {
        setDraftError(new Error('草稿尚未保存，离开前请复制。'));
      }
    },
    [storageKey],
  );

  const saved = record && editingRejected !== record.request.request_id ? record : null;
  const savedAnswer = saved?.request.questionAnswer ? saved.request : null;
  const answerId = savedAnswer?.reply_to_question?.attention_id;
  const inlineAnswer = !!answerId && attentions.some(card => card.id === answerId && card.choices.length > 0);
  const displayedReply = saved && !savedAnswer ? saved.request.reply_to_question : work ? undefined : reply;
  const mentionEnabled = allowSpecialist && !displayedReply && !work && !taskContext;
  const onMentionSaveError = useCallback(() => setDraftError(new Error('Bot 点名暂时无法保存，请重新选择。')), []);
  const mention = useBotSpecialistPicker({
    input: inputRef, textKey: storageKey, text: content, editText, seats,
    enabled: mentionEnabled && !saved && record !== undefined, onSaveError: onMentionSaveError,
  });
  const setSpecialist = mention.setSpecialist;
  questionRef.current = (card, answer) => {
    if (record === undefined || saved || archived || sendLock.current) return;
    const target = card ? questionReply(card) : null;
    if (target && answer) {
      if (reading || answeredQuestions.current.has(target.attention_id)) return;
      sendRequest({ request_id: requestId(), content: answer, sources: [], reply_to_question: target, questionAnswer: true });
      return;
    }
    saveReply(content, target);
    if (!card) return;
    onSelectWork(null);
    requestAnimationFrame(() => inputRef.current?.focus());
  };
  if (seedRef) {
    seedRef.current = (prompt: string) => {
      if (saved || content.trim()) return;
      saveReply(prompt, null);
      editText(prompt);
    };
  }

  const workId = saved && !savedAnswer ? saved.request.work_id : work?.id;
  const displayedWork = workItems.find(item => item.id === workId);
  const workRevision = work?.revision ?? displayedWork?.revision;
  const displayedTask = saved && !savedAnswer ? saved.request.task_context : taskContext;
  const displayedFiles = savedAnswer ? files : saved?.request.sources ?? files;
  const finishDraft = useCallback(
    (sentWorkId?: string) => {
      const remainingText = readTextDraft();
      setContent(remainingText);
      if (!remainingText) {
        setFiles([]);
        resetReply();
        setSpecialist(undefined);
      }
      onSentWork(sentWorkId);
    },
    [readTextDraft, onSentWork, resetReply, setSpecialist],
  );

  const send = useMutation({
    mutationFn: async (request: BotSubmission) => {
      let next: StoredSubmission;
      try {
        next = await stageSubmission(id, request, editingRejected ?? undefined);
      } catch {
        throw new Error('暂时无法保存发送记录，请重试。');
      }
      if (mounted.current) {
        setRecord(next);
        setEditingRejected(null);
      }
      if (next.request.request_id !== request.request_id) return { saved: next, accepted: false };

      try {
        const { questionAnswer: _local, specialist, ...message } = request;
        await botApi(`/${id}/messages`, 'POST', { ...message, ...(specialist ? { specialist_id: specialist.id } : {}) });
      } catch (error) {
        if (!(error instanceof BotApiError) || ![400, 403, 404, 409, 413, 422].includes(error.status)) throw error;
        await settleSubmission(id, request.request_id, error.message);
        return { saved: await loadSubmission(id), accepted: false };
      }
      await settleSubmission(id, request.request_id);
      return { saved: await loadSubmission(id), accepted: true };
    },
    onSuccess: ({ saved: remaining, accepted }, request) => {
      if (accepted) refresh();
      if (!mounted.current) return;
      setRecord(remaining);
      if (accepted && request.questionAnswer && request.reply_to_question) {
        answeredQuestions.current.add(request.reply_to_question.attention_id);
      } else if (accepted && !remaining) finishDraft(request.work_id);
    },
  });

  function sendRequest(request: BotSubmission) {
    if (historyUnavailable || sendLock.current) return;
    sendLock.current = true;
    send.mutate(request, { onSettled: () => { sendLock.current = false; } });
  }

  const choicesReady = record !== undefined && !saved && !reading && !archived && !historyUnavailable && !send.isPending;
  const answerError = saved?.rejection || (send.error instanceof Error ? send.error.message : undefined);
  const answerRejected = !!saved?.rejection;
  useEffect(() => onChoicesReady(choicesReady), [choicesReady, onChoicesReady]);
  useEffect(() => {
    onAnswerDelivery(inlineAnswer ? { attentionId: answerId, busy: send.isPending, error: answerError, rejected: answerRejected } : undefined);
  }, [inlineAnswer, answerId, send.isPending, answerError, answerRejected, onAnswerDelivery]);
  recoverAnswerRef.current = rejected => {
    if (!savedAnswer || send.isPending) return;
    if (rejected) editRejected();
    else sendRequest(savedAnswer);
  };

  const awaiting = !send.isPending && !saved?.rejection ? saved?.request : undefined;
  const receiptRequestId = awaiting?.request_id ?? null;
  useEffect(() => onReceiptRequest(receiptRequestId), [onReceiptRequest, receiptRequestId]);
  useEffect(() => onSendingChange?.(send.isPending), [onSendingChange, send.isPending]);
  const confirmedRequestId = receipt?.request_id;
  const resetSend = send.reset;
  useEffect(() => {
    if (!awaiting || awaiting.request_id !== confirmedRequestId) return;
    let active = true;
    void settleSubmission(id, awaiting.request_id)
      .then(async cleared => {
        const remaining = cleared ? null : await loadSubmission(id);
        if (!active) return;
        setRecord(remaining);
        if (!remaining) {
          if (awaiting.questionAnswer && awaiting.reply_to_question) {
            answeredQuestions.current.add(awaiting.reply_to_question.attention_id);
          } else finishDraft(awaiting.work_id);
          resetSend();
        }
      })
      .catch(() => {
        /* Keep the original request available if local cleanup fails. */
      });
    return () => {
      active = false;
    };
  }, [id, awaiting, confirmedRequestId, finishDraft, resetSend]);

  function editRejected() {
    if (!saved?.rejection) return;
    const request = saved.request;
    if (request.questionAnswer) {
      setEditingRejected(request.request_id);
      send.reset();
      return;
    }
    saveReply(request.content, request.reply_to_question ?? null);
    editText(request.content);
    if (!request.specialist_mentions?.length) setSpecialist(request.specialist);
    setFiles(request.sources);
    selectTask(request.task_context);
    onSelectWork(request.work_id ? { id: request.work_id, revision: request.expected_work_revision } : null);
    setEditingRejected(request.request_id);
  }

  async function selectFiles(list: FileList | File[] | null) {
    const items = list ? Array.from(list) : [];
    if (!items.length) return;
    saveReply(content);
    const current = ++generation.current;
    setReading(true);
    setFileError(null);
    try {
      const ordered = await readBotAttachments(items);
      if (generation.current === current) setFiles(previous => [...previous, ...ordered].slice(0, botAttachmentLimit));
    } catch (error) {
      if (generation.current === current) setFileError(error);
    } finally {
      if (generation.current === current) setReading(false);
    }
  }

  function submit(event: React.FormEvent) {
    event.preventDefault();
    if (record === undefined || reading || send.isPending || saved?.rejection || inlineAnswer) return;
    if (saved) {
      sendRequest(saved.request);
      return;
    }
    if (!content.trim() || archived || (work && workRevision === undefined)) return;
    sendRequest({
      request_id: requestId(),
      content,
      sources: files,
      ...(taskContext ? { task_context: taskContext } : {}),
      ...(work ? { work_id: work.id, expected_work_revision: workRevision } : {}),
      ...(displayedReply ? { reply_to_question: displayedReply } : {}),
      ...(mentionEnabled && mention.submittedMentions ? { specialist_mentions: mention.submittedMentions } : {}),
    });
  }

  return (
    <div className="bot-composer-wrap">
      <form
        className="bot-composer"
        data-drop-active={dropping || undefined}
        onSubmit={submit}
        onDragOver={event => {
          if (saved || archived || !event.dataTransfer.types.includes('Files')) return;
          event.preventDefault();
          setDropping(true);
        }}
        onDragLeave={event => {
          if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDropping(false);
        }}
        onDrop={event => {
          if (saved || archived || !event.dataTransfer.files.length) return;
          event.preventDefault();
          setDropping(false);
          void selectFiles(event.dataTransfer.files);
        }}
      >
        {dropping ? <div className="bot-drop-hint" aria-hidden="true">松开即可添加 PDF、图片或文本附件</div> : null}
        {displayedReply ? (
          <BotQuestionReply
            reply={displayedReply}
            attentions={attentions}
            onNewTopic={!saved ? () => saveReply(content, null) : undefined}
          />
        ) : null}
        {displayedTask ? (
          <div className="bot-steering">
            <TaskOrigin context={displayedTask} />
            {!saved ? (
              <>
                <span>附带本次运行记录</span>
                <button type="button" className="bot-steering-clear" aria-label="取消关联任务" onClick={() => selectTask()}>
                  <X size={14} />
                </button>
              </>
            ) : null}
          </div>
        ) : null}
        {workId ? (
          <div className="bot-steering">
            <span>继续补充：{displayedWork?.title ?? '原工作'}</span>
            {!saved ? (
              <button type="button" className="bot-steering-clear" aria-label="取消关联工作" onClick={() => onSelectWork(null)}>
                <X size={14} />
              </button>
            ) : null}
          </div>
        ) : null}
        {record === undefined ? (
          readingError ? (
            <p role="alert" className="bot-error">
              暂时无法读取发送记录。
              <button
                type="button"
                className="bot-text-link"
                onClick={() => {
                  setReadingError(false);
                  setReadAttempt(value => value + 1);
                }}
              >
                重试读取
              </button>
            </p>
          ) : (
            <p role="status" className="bot-composer-status">正在读取发送记录…</p>
          )
        ) : null}
        {!inlineAnswer && (saved?.rejection ? (
          <p role="alert" className="bot-error">{saved.rejection}</p>
        ) : saved && !send.isPending ? (
          <p role="status" className="bot-composer-status">发送状态待确认，可直接重试。</p>
        ) : null)}
        <ErrorMessage error={(!inlineAnswer ? send.error : null) ?? fileError ?? draftError} />
        <fieldset disabled={send.isPending || (archived && !saved)}>
          <div ref={mention.anchor} className="bot-specialist-field">
            {mention.menu}
            <div className="bot-mention-editor">
              <BotMentionHighlights input={inputRef} text={content} ranges={mention.ranges} />
              <ComposerTextarea
                {...mention.inputProps}
                ref={inputRef}
                aria-label="给 Bot 发消息"
                placeholder={archived ? '恢复 Bot 后继续交流' : '输入研究问题、盯盘条件或交易想法…'}
                value={savedAnswer ? content : saved?.request.content ?? content}
                readOnly={!!saved}
                onChange={e => {
                  saveReply(e.target.value, displayedReply ?? null);
                  mention.change(e.currentTarget);
                  if (!(e.nativeEvent as InputEvent).isComposing) mention.search(e.currentTarget);
                }}
                onPaste={e => {
                  if (saved || archived) return;
                  const pasted = Array.from(e.clipboardData.files);
                  if (pasted.length) {
                    e.preventDefault();
                    void selectFiles(pasted);
                  }
                }}
                required={!savedAnswer}
                maxLength={50000}
              />
            </div>
          </div>
          {displayedFiles.length ? (
            <div className="bot-attachments">
              {displayedFiles.map((file, i) => (
                <span key={`${i}:${file.name}`}>
                  <FileText size={14} />
                  {file.name}
                  {!saved ? (
                    <button
                      type="button"
                      aria-label={`移除 ${file.name}`}
                      onClick={() => setFiles(old => old.filter((_, index) => i !== index))}
                    >
                      <X size={13} />
                    </button>
                  ) : null}
                </span>
              ))}
            </div>
          ) : null}
          <div className="bot-composer-toolbar">
            {!saved ? (
              <label className="bot-upload" title="支持 PDF、图片或 Markdown/文本笔记（单个 ≤ 2 MB）">
                <Paperclip size={16} />
                <span>{reading ? '正在读取…' : '添加附件'}</span>
                <input
                  type="file"
                  multiple
                  accept={botAttachmentAccept}
                  disabled={reading}
                  onChange={e => {
                    void selectFiles(e.target.files);
                    e.target.value = '';
                  }}
                />
              </label>
            ) : <span />}
            {mention.trigger}
            {saved?.rejection && !inlineAnswer ? (
              <Button
                type="button"
                size="sm"
                onClick={event => {
                  event.preventDefault();
                  editRejected();
                }}
              >
                {savedAnswer ? '关闭提示' : '编辑原消息'}
              </Button>
            ) : (
              <Button
                type="submit"
                size="sm"
                disabled={historyUnavailable || record === undefined || reading || (!saved && !content.trim()) || send.isPending || inlineAnswer}
              >
                <ArrowUp size={16} />
                {inlineAnswer ? '发送' : send.isPending ? '正在保存' : saved ? '重试原消息' : '发送'}
              </Button>
            )}
          </div>
        </fieldset>
      </form>
      <p className="composer-hint">{composerShortcut}</p>
    </div>
  );
}

function BotEditor({
  bot,
  onClose,
  onSaved,
  onArchive,
}: {
  bot?: Bot;
  onClose: () => void;
  onSaved: (bot: Bot, skill?: string) => void;
  onArchive?: () => void;
}) {
  const [spec, setSpec] = useState<BotSpec>(bot?.spec ?? structuredClone(defaultSpec));
  const [skill, setSkill] = useState('');
  const refresh = useRefresh();
  const stable = useRef(requestId());
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    dialog.current?.showModal();
  }, []);
  const save = useMutation({
    mutationFn: () =>
      botApi<Bot>(bot ? `/${bot.id}` : '', bot ? 'PATCH' : 'POST', {
        name: spec.name,
        instructions: spec.instructions,
        autonomy_enabled: spec.autonomy_enabled,
        budget: spec.budget,
        request_id: stable.current,
        ...(bot ? { expected_revision: bot.revision } : {}),
      }),
    onSuccess: result => {
      refresh();
      onSaved(result, skill.trim());
    },
  });
  function update(patch: Partial<BotSpec>) {
    stable.current = requestId();
    setSpec(current => ({ ...current, ...patch }));
  }
  return (
    <dialog
      ref={dialog}
      className="bot-dialog bot-editor-dialog"
      onCancel={onClose}
      onClick={e => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <form
        onSubmit={e => {
          e.preventDefault();
          save.mutate();
        }}
      >
        <div className="bot-row-spread bot-editor-header">
          <h2>{bot ? 'Bot 设置' : '认识你的新 Bot'}</h2>
          <Button variant="ghost" size="icon" aria-label="关闭设置" onClick={onClose}>
            <X size={18} />
          </Button>
        </div>
        <fieldset disabled={save.isPending}>
          <label>
            席位名称
            <input required maxLength={80} value={spec.name} onChange={e => update({ name: e.target.value })} />
          </label>
          <label>
            职责定位与研究偏好
            <textarea rows={4} required maxLength={12000} value={spec.instructions} onChange={e => update({ instructions: e.target.value })} />
          </label>
          {!bot ? (
            <label>
              专属 Skill（选填）
              <textarea rows={3} maxLength={3000} value={skill} onChange={e => setSkill(e.target.value)} />
              <small>创建后可在对话里发送这份要求。Skill 审阅并同意后生效。</small>
            </label>
          ) : null}
          {bot ? (
          <div className="bot-editor-row">
            <label className="bot-checkbox-tile bot-autonomy-tile">
              <input
                type="checkbox"
                checked={spec.autonomy_enabled}
                onChange={e => update({ autonomy_enabled: e.target.checked })}
              />
              <span>允许按已确认的职责在后台自动跟进</span>
            </label>
          </div>
          ) : null}
        </fieldset>
        <ErrorMessage error={save.error} />
        <div className="bot-row-spread bot-editor-footer">
          {bot && onArchive ? (
            <ConfirmButton
              variant="ghost"
              disabled={save.isPending}
              title={`归档「${bot.spec.name}」？`}
              description="归档后暂停处理消息和跟进工作。恢复前仍可查看历史与成果。"
              confirmLabel="归档 Bot"
              onConfirm={onArchive}
            >
              归档 Bot
            </ConfirmButton>
          ) : (
            <span />
          )}
          <Button type="submit" disabled={save.isPending}>
            {save.isPending ? '正在保存' : bot ? '保存设置' : '创建 Bot'}
          </Button>
        </div>
      </form>
    </dialog>
  );
}

function parseWorkObjective(raw: string) {
  const normalized = raw.trim();
  if (!normalized) return { brief: '', supplements: [] as string[] };
  const parts = normalized.split(/\n+\s*用户补充[：:]\s*/);
  const brief = parts[0]?.trim() ?? '';
  const supplements = parts
    .slice(1)
    .map(item => item.trim())
    .filter(Boolean)
    .filter((item, index, list) => index === 0 || item !== list[index - 1]);
  return { brief, supplements };
}

function WorkObjective({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false);
  const { brief, supplements } = parseWorkObjective(text);
  const isLong = brief.length > 92 || brief.split('\n').length > 2;
  if (!brief && !supplements.length) return null;
  return (
    <div className="bot-work-brief-group">
      {brief ? (
        <div className="bot-work-brief-wrap">
          <p className="bot-work-objective" data-clamped={isLong && !expanded ? 'true' : undefined}>
            {brief}
          </p>
          {isLong ? (
            <button
              type="button"
              className="bot-work-expand-toggle"
              aria-expanded={expanded}
              onClick={() => setExpanded(current => !current)}
            >
              {expanded ? '收起委托' : '展开委托'}
            </button>
          ) : null}
        </div>
      ) : null}
      {supplements.length ? (
        <ul className="bot-work-supplements" aria-label="补充要求">
          {supplements.map((item, index) => (
            <li key={index} className="bot-work-supplement-item">
              <span className="bot-work-supplement-tag">补充</span>
              <span className="bot-work-supplement-text">{item}</span>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

function WorkOutcome({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false);
  const isLong = text.length > 220 || text.split('\n').length > 5;
  return (
    <div className="bot-work-outcome-wrap">
      <div className="bot-work-outcome" data-collapsed={isLong && !expanded ? 'true' : undefined}>
        <Prose text={text} />
      </div>
      {isLong ? (
        <button
          type="button"
          className="bot-work-expand-toggle"
          aria-expanded={expanded}
          onClick={() => setExpanded(current => !current)}
        >
          {expanded ? '收起结论' : '展开完整结论'}
        </button>
      ) : null}
    </div>
  );
}

function MemoryPanel({ id, memories }: { id: string; memories: Memory[] }) {
  const [content, setContent] = useState('');
  const [editing, setEditing] = useState<Memory | null>(null);
  const refresh = useRefresh();
  const stable = useRef(requestId());
  const save = useMutation({
    mutationFn: () =>
      botApi(`/${id}/memory${editing ? `/${editing.id}` : ''}`, editing ? 'PATCH' : 'POST', {
        request_id: stable.current,
        content,
        pinned: true,
        ...(editing ? { expected_revision: editing.revision } : {}),
      }),
    onSuccess: () => {
      refresh();
      setContent('');
      setEditing(null);
      stable.current = requestId();
    },
  });
  const remove = useMutation({
    mutationFn: (memory: Memory) =>
      botApi(`/${id}/memory/${memory.id}/remove`, 'POST', { request_id: requestId(), expected_revision: memory.revision }),
    onSuccess: refresh,
  });
  const activeMemories = memories.filter(m => m.state === 'active');

  return (
    <div className="bot-memory-panel">
      <div className="bot-section-title">
        <div>
          <h2>专属偏好与记忆</h2>
          <p className="bot-section-subtitle">仅对当前席位生效，用于记住你的研究口径、仓位习惯与关注边界。</p>
        </div>
        {activeMemories.length ? (
          <span className="bot-section-count">{activeMemories.length} 条</span>
        ) : null}
      </div>
      <ErrorMessage error={remove.error} />
      {activeMemories.length ? (
        <div className="bot-card-stack">
          {activeMemories.map(memory => (
            <article className="bot-memory" key={memory.id}>
              <p>{memory.content}</p>
              <div className="bot-row-spread bot-memory-meta">
                <span className="bot-memory-origin" data-pinned={memory.pinned ? 'true' : undefined}>
                  {memory.pinned ? '你确认的记忆' : '对话中记录'}
                </span>
                <div className="bot-actions bot-memory-actions">
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => {
                      setEditing(memory);
                      setContent(memory.content);
                      stable.current = requestId();
                    }}
                  >
                    修改
                  </Button>
                  <ConfirmButton
                    variant="ghost"
                    size="sm"
                    disabled={remove.isPending}
                    title="移除这条记忆？"
                    description="移除后，这位 Bot 将停止使用这条记忆。"
                    confirmLabel="移除记忆"
                    onConfirm={() => remove.mutate(memory)}
                  >
                    移除
                  </ConfirmButton>
                </div>
              </div>
            </article>
          ))}
        </div>
      ) : (
        <div className="bot-panel-empty bot-panel-empty-compact">
          <Brain size={18} aria-hidden="true" />
          <p className="bot-muted">当前席位暂无专属记忆</p>
        </div>
      )}
      <form
        className="bot-memory-form"
        onSubmit={e => {
          e.preventDefault();
          save.mutate();
        }}
      >
        <label>
          {editing ? '修改这条记忆' : '新增专属记忆'}
          <textarea
            required
            rows={3}
            value={content}
            maxLength={4000}
            placeholder="例如：短线复盘只看放量突破首板，不追高缩量加速。"
            onChange={e => {
              setContent(e.target.value);
              stable.current = requestId();
            }}
          />
        </label>
        <ErrorMessage error={save.error} />
        <div className="bot-actions">
          <Button type="submit" size="sm" disabled={save.isPending || !content.trim()}>
            <Check size={15} />
            保存记忆
          </Button>
          {editing ? (
            <Button
              variant="ghost"
              size="sm"
              disabled={save.isPending}
              onClick={() => {
                setContent('');
                setEditing(null);
                stable.current = requestId();
              }}
            >
              取消修改
            </Button>
          ) : null}
        </div>
      </form>
    </div>
  );
}

type StudyArtifactContent = {
  report: string;
  presentation?: 'reviewed_report';
  study: {
    claims: {
      id: string;
      statement: string;
      source_id: string;
      quote: string;
      assessment: string;
      reason: string;
      conditions: string[];
      risks: string[];
      experiment_ids: string[];
    }[];
    limitations: string[];
  };
};

export function ReviewedStudyRecords({
  botId,
  artifactId,
  study,
}: {
  botId: string;
  artifactId: string;
  study: StudyArtifactContent['study'];
}) {
  return (
    <section className="bot-reviewed-records" aria-label="研究来源与验证">
      <h3>来源与验证</h3>
      <div className="bot-claims-stack">
        {study.claims.map(claim => (
          <div className="bot-claim" key={claim.id}>
            <blockquote>{claim.quote}</blockquote>
            <div className="bot-claim-links">
              <a className="bot-text-link" href={`/api/bots/${botId}/sources/${claim.source_id}/original`} target="_blank" rel="noreferrer">
                查看原始资料
              </a>
            </div>
            {claim.experiment_ids.map(experimentId => (
              <ExperimentReceipt key={experimentId} botId={botId} id={experimentId} />
            ))}
          </div>
        ))}
      </div>
      <div className="bot-reviewed-footer">
        <a className="bot-text-link" href={`/api/bots/${botId}/artifacts/${artifactId}`} target="_blank" rel="noreferrer">
          查看原始研究记录
        </a>
      </div>
    </section>
  );
}

function ArtifactView({
  botId,
  item,
  onBack,
  backLabel,
}: {
  botId: string;
  item: { kind: 'artifacts' | 'sources'; id: string };
  onBack: () => void;
  backLabel?: string;
}) {
  const query = useQuery({
    queryKey: ['bots', botId, item.kind, item.id],
    queryFn: ({ signal }) =>
      botApi<{ title?: string; name?: string; evidence_state?: string; can_delegate?: boolean; content: string | StudyArtifactContent }>(
        `/${botId}/${item.kind}/${item.id}`,
        'GET',
        undefined,
        signal,
      ),
  });
  return (
    <div className="bot-split-reader">
      <div className="bot-reader-nav">
        <button type="button" className="bot-reader-back" onClick={onBack}>
          <ArrowLeft size={14} aria-hidden="true" />
          <span>{backLabel ?? (item.kind === 'artifacts' ? '返回成果列表' : '返回资料列表')}</span>
        </button>
        <span className="bot-reader-kind-badge">
          {item.kind === 'artifacts' ? '研究报告' : '参考资料'}
        </span>
      </div>
      <div className="bot-reader-header">
        <h2>{query.data?.title ?? query.data?.name ?? (query.isError ? '无法读取' : '正在读取…')}</h2>
      </div>
      <div className="bot-reader-body">
        {item.kind === 'artifacts' && query.data?.can_delegate ? (
          <BotArtifactReference key={item.id} artifactId={item.id} buttonClass="bot-text-link" />
        ) : null}
        {query.isError ? (
          <QueryNotice
            title={item.kind === 'artifacts' ? '无法读取研究成果' : '无法读取资料'}
            error={query.error}
            retry={() => void query.refetch()}
          />
        ) : null}
        {query.data ? (
          typeof query.data.content === 'string' ? (
            <>
              {item.kind === 'sources' ? (
                <a className="bot-text-link bot-download-link" href={`/api/bots/${botId}/sources/${item.id}/original`}>
                  下载原件
                </a>
              ) : null}
              {query.data.evidence_state === 'partial' ? (
                <p className="bot-notice">这份研究仍有待核实内容，请结合资料缺口阅读。</p>
              ) : null}
              <Prose text={query.data.content} />
            </>
          ) : (
            <>
              <Prose text={query.data.content.report} />
              {query.data.evidence_state === 'partial' ? (
                <p className="bot-notice">以下研究记录尚有未核实内容，请结合上方的证据缺口阅读。</p>
              ) : null}
              {query.data.content.presentation === 'reviewed_report' ? (
                <ReviewedStudyRecords botId={botId} artifactId={item.id} study={query.data.content.study} />
              ) : (
                <>
                  <div className="bot-claims-stack">
                    {query.data.content.study.claims.map(claim => (
                      <article className="bot-claim" key={claim.id} data-assessment={claim.assessment}>
                        <div className="bot-claim-head">
                          <h3>{claim.statement}</h3>
                          <span className="bot-assessment-pill" data-assessment={claim.assessment}>
                            {(
                              {
                                supported: '有支持证据',
                                contradicted: '存在反证',
                                insufficient: '证据不足',
                                not_testable: '暂不可验证',
                              } as Record<string, string>
                            )[claim.assessment] ?? claim.assessment}
                          </span>
                        </div>
                        <blockquote>{claim.quote}</blockquote>
                        <p>{claim.reason}</p>
                        {claim.conditions.length ? <p className="bot-claim-meta">适用条件：{claim.conditions.join('；')}</p> : null}
                        {claim.risks.length ? <p className="bot-claim-meta">风险：{claim.risks.join('；')}</p> : null}
                        <a
                          className="bot-text-link"
                          href={`/api/bots/${botId}/sources/${claim.source_id}/original`}
                          target="_blank"
                          rel="noreferrer"
                        >
                          查看原始资料
                        </a>
                        {claim.experiment_ids.map(experimentId => (
                          <ExperimentReceipt key={experimentId} botId={botId} id={experimentId} />
                        ))}
                      </article>
                    ))}
                  </div>
                  {query.data.content.study.limitations.map((limitation, i) => (
                    <p className="bot-notice" key={i}>
                      {limitation}
                    </p>
                  ))}
                </>
              )}
            </>
          )
        ) : query.isPending ? (
          <p role="status" className="bot-muted">正在读取…</p>
        ) : null}
      </div>
    </div>
  );
}

type Experiment = {
  state: string;
  receipt: {
    method: string;
    is_sample: boolean;
    coverage?: { first_bar: string; last_bar: string; bar_count: number };
    parameters: { symbol: string; start_date: string; end_date: string; window?: number; horizon?: number };
    events?: { count: number; mean_return: number | null; positive_fraction: number | null };
    baseline?: { count: number; mean_return: number | null };
    limitations?: string[];
    dataset_sha256?: string;
  } | null;
};

function ExperimentReceipt({ botId, id }: { botId: string; id: string }) {
  const [open, setOpen] = useState(false);
  const query = useQuery({
    queryKey: ['bots', botId, 'experiments', id],
    enabled: open,
    queryFn: ({ signal }) => botApi<Experiment>(`/${botId}/experiments/${id}`, 'GET', undefined, signal),
  });
  const receipt = query.data?.receipt;
  const percent = (value: number | null | undefined) => (value == null ? '无可用结果' : `${(value * 100).toFixed(2)}%`);
  return (
    <div className="bot-experiment">
      <Button size="sm" variant="outline" onClick={() => setOpen(!open)}>
        {open ? '收起验证记录' : '查看验证记录'}
      </Button>
      {open ? (
        <div className="bot-experiment-body">
          <ErrorMessage error={query.error} />
          {query.isPending ? (
            <p role="status" className="bot-muted">正在读取验证记录…</p>
          ) : receipt ? (
            <>
              <h4>
                {receipt.parameters.symbol} · {receipt.method === 'event_statistics' ? '事件统计' : '策略回放'}
              </h4>
              {receipt.is_sample ? <p className="bot-notice bot-inline-notice">本次使用示例数据，结果不能支持投资判断。</p> : null}
              <p className="bot-claim-meta">
                请求区间：{receipt.parameters.start_date} 至 {receipt.parameters.end_date}
              </p>
              {receipt.coverage ? (
                <p className="bot-claim-meta">
                  实际数据：{receipt.coverage.first_bar} 至 {receipt.coverage.last_bar}，共 {receipt.coverage.bar_count} 根日线
                </p>
              ) : null}
              {receipt.events ? (
                <dl className="bot-experiment-metrics">
                  <div>
                    <dt>触发样本</dt>
                    <dd>{receipt.events.count}</dd>
                  </div>
                  <div>
                    <dt>平均毛收益</dt>
                    <dd>{percent(receipt.events.mean_return)}</dd>
                  </div>
                  <div>
                    <dt>上涨比例</dt>
                    <dd>{percent(receipt.events.positive_fraction)}</dd>
                  </div>
                  <div>
                    <dt>同区间基准均值</dt>
                    <dd>{percent(receipt.baseline?.mean_return)}</dd>
                  </div>
                </dl>
              ) : null}
              {receipt.limitations?.map((item, i) => (
                <p className="bot-muted" key={i}>
                  {item}
                </p>
              ))}
              <a className="bot-text-link" href={`/api/bots/${botId}/experiments/${id}`} target="_blank" rel="noreferrer">
                完整参数、数据与计算回执
              </a>
            </>
          ) : (
            <p className="bot-muted">本次验证没有可用回执。</p>
          )}
        </div>
      ) : null}
    </div>
  );
}
