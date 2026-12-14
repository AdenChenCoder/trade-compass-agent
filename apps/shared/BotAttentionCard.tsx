import { useEffect, useRef, useState, type ReactNode } from 'react';
import { BotFollowupReplay } from './BotFollowupReplay';
import { sortByRecency } from './recency';
import { SuspensionNotice } from './BotWhyPanel';
import {
  attentionAnchor,
  attentionLabel,
  botAccountLabels,
  focusAttention,
  formatSecurityQuantity,
  isAcknowledgement,
  isOpenQuestion,
  shanghaiTime,
  triggerLabel,
  type Attention,
  type AttentionQuote,
  type BotRequest,
  type DelegationReceipt,
  type Lab,
} from './bot-attention';

const accounts: Record<string, string> = botAccountLabels;
const timeLabel = (value: string) => (value.includes('T') ? shanghaiTime(value) : value);
const errorText = (error: unknown) => (error instanceof Error ? error.message : '请求未完成，请稍后重试。');

const knownPriceSources: Record<string, string> = {
  sina_realtime: '新浪实时行情',
  sina: '新浪行情',
  eastmoney: '东财行情',
  tencent: '腾讯行情',
  tushare: 'Tushare 行情',
  akshare: 'AKShare 行情',
  baostock: 'BaoStock 行情',
  market_quote: '实时行情',
  user_confirmed: '手工确认价',
  broker_fill: '券商回执',
};

function priceSourceLabel(raw: string): string {
  return knownPriceSources[raw] ?? raw;
}

function ChevronGlyph() {
  return (
    <svg className="bot-disclosure-chevron" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round">
      <path d="m6 9 6 6 6-6" />
    </svg>
  );
}

function ReplyGlyph() {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
      <polyline points="9 14 4 9 9 4" />
      <path d="M20 20v-7a4 4 0 0 0-4-4H4" />
    </svg>
  );
}

function CheckGlyph() {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M20 6 9 17l-5-5" />
    </svg>
  );
}

function cardCategoryLabel(card: Attention): string {
  if (card.payload && 'symbol' in card.payload) return '模拟盘委托方案';
  if (card.payload && 'delegation' in card.payload) return '专员研究授权';
  if (card.payload && 'skill' in card.payload) return '私有技能审阅';
  if (card.payload && 'version' in card.payload) return '规则变更审阅';
  if (card.payload && 'trigger' in card.payload) return '长期职责确认';
  if (
    card.payload &&
    ('price_alert' in card.payload ||
      'price_analysis' in card.payload ||
      'risk_alert' in card.payload ||
      'suspension_alert' in card.payload ||
      'announcement_alert' in card.payload)
  ) {
    return '主动提醒授权';
  }
  return '待你拍板';
}

function cardTone(card: Attention): 'actionable' | 'waiting' | 'positive' | 'muted' {
  if (card.deadline_reached) return 'muted';
  if (card.state === 'open') return isAcknowledgement(card.kind) ? 'waiting' : 'actionable';
  if (card.state === 'waiting_price' || card.state === 'applying' || card.state === 'save_paused') return 'waiting';
  if (card.state === 'resolved' && card.resolution?.decision !== 'reject') return 'positive';
  return 'muted';
}

function useAttentionResolution(card: Attention, request: BotRequest, refresh: () => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const command = useRef<{ fingerprint: string; id: string } | null>(null);
  const sending = useRef(false);

  async function resolve(fields: object, onResolved?: () => void) {
    if (sending.current) return;
    sending.current = true;
    setBusy(true);
    setError('');
    const body = { expected_revision: card.revision, ...fields };
    const fingerprint = JSON.stringify(body);
    if (command.current?.fingerprint !== fingerprint) command.current = { fingerprint, id: crypto.randomUUID() };
    try {
      await request(`/attentions/${card.id}/resolve`, 'POST', { ...body, request_id: command.current.id });
      onResolved?.();
    } catch (err) {
      setError(errorText(err));
    } finally {
      refresh();
      setBusy(false);
      sending.current = false;
    }
  }

  return { busy, error, resolve };
}

export function BotConditionalOrders({
  cards,
  request,
  refresh,
  onOpen,
}: {
  cards: Attention[];
  request: BotRequest;
  refresh: () => void;
  onOpen: (id: string) => void;
}) {
  const [actedOn, setActedOn] = useState<Set<string>>(() => new Set());
  const orders = cards.filter(card => card.kind === 'order_card' && (card.state === 'waiting_price' || actedOn.has(card.id)));
  if (!orders.length) return null;

  const hasWaiting = orders.some(card => card.state === 'waiting_price' && !card.deadline_reached);

  return (
    <section className="bot-conditional-orders" aria-label="条件单">
      <div className="bot-conditional-header">
        <h3>{hasWaiting ? '当日待成交条件单' : '条件单记录'}</h3>
        <span className="bot-pill-count">{orders.length}</span>
      </div>
      <ul>
        {orders.map(card => (
          <ConditionalOrder
            key={card.id}
            card={card}
            request={request}
            refresh={refresh}
            onWithdraw={() => setActedOn(ids => new Set(ids).add(card.id))}
            onOpen={() => onOpen(card.id)}
          />
        ))}
      </ul>
    </section>
  );
}

function ConditionalOrder({
  card,
  request,
  refresh,
  onWithdraw,
  onOpen,
}: {
  card: Attention;
  request: BotRequest;
  refresh: () => void;
  onWithdraw: () => void;
  onOpen: () => void;
}) {
  const { busy, error, resolve } = useAttentionResolution(card, request, refresh);
  const waiting = card.state === 'waiting_price' && !card.deadline_reached;
  const order = card.payload && 'symbol' in card.payload ? card.payload : null;
  return (
    <li className="bot-conditional-item" data-waiting={waiting || undefined}>
      <div className="bot-conditional-top">
        <h4>{card.title}</h4>
        <p className="bot-conditional-order-status" role="status" data-tone={cardTone(card)}>
          {waiting && busy ? '正在撤单…' : attentionLabel(card)}
        </p>
      </div>
      {waiting && order ? (
        <dl className="bot-order-facts">
          <div>
            <dt>模拟账户</dt>
            <dd>{order.account_name || accounts[order.account] || order.account}</dd>
          </div>
          <div>
            <dt>成交区间</dt>
            <dd>¥{order.price_min} – ¥{order.price_max}</dd>
          </div>
          <div>
            <dt>当日有效至</dt>
            <dd>
              <time dateTime={order.expires_at}>{shanghaiTime(order.expires_at)}</time>
            </dd>
          </div>
        </dl>
      ) : null}
      {waiting && error ? <p role="alert" className="bot-inline-alert">{error}</p> : null}
      <div className="bot-attention-actions">
        <button type="button" className="bot-btn-ghost" onClick={onOpen}>查看原订单</button>
        {waiting && order ? (
          <button
            type="button"
            className="bot-btn-danger-outline"
            disabled={busy}
            onClick={() => {
              onWithdraw();
              void resolve({ decision: 'withdraw' });
            }}
          >
            撤单
          </button>
        ) : null}
      </div>
    </li>
  );
}

export type QuestionAnswerDelivery = {
  attentionId: string;
  busy: boolean;
  error?: string;
  rejected?: boolean;
};

function InlineQuestionAnswer({ storageKey, disabled, onReply }: {
  storageKey: string;
  disabled?: boolean;
  onReply: (answer: string) => void;
}) {
  const [draft, setDraft] = useState(() => {
    try {
      return localStorage.getItem(storageKey) ?? '';
    } catch {
      return '';
    }
  });
  const [draftSaved, setDraftSaved] = useState(true);

  return (
    <>
      <form className="bot-inline-answer" onSubmit={event => {
        event.preventDefault();
        if (!disabled && draft.trim()) onReply(draft.trim());
      }}>
        <textarea
          aria-label="自定义回答"
          placeholder="输入自己的回答…"
          rows={1}
          maxLength={50000}
          value={draft}
          readOnly={disabled}
          onChange={event => {
            const answer = event.target.value;
            setDraft(answer);
            try {
              if (answer) localStorage.setItem(storageKey, answer);
              else localStorage.removeItem(storageKey);
              setDraftSaved(true);
            } catch {
              setDraftSaved(false);
            }
          }}
        />
        <button type="submit" className="bot-inline-answer-send" disabled={disabled || !draft.trim()}>发送回答</button>
      </form>
      {!draftSaved && draft.trim() ? <p role="alert" className="bot-inline-alert">回答草稿尚未保存，离开前请复制。</p> : null}
    </>
  );
}

export function BotConversationAttention({
  card,
  request,
  refresh,
  renderText,
  workTitle,
  onOpenObservation,
  messageText,
  choicesDisabled,
  onReply,
  answerDelivery,
  onRecoverAnswer,
}: {
  card: Attention;
  request: BotRequest;
  refresh: () => void;
  renderText: (text: string) => ReactNode;
  workTitle?: string;
  onOpenObservation?: (eventId: string) => void;
  messageText?: string;
  choicesDisabled?: boolean;
  onReply: (answer?: string) => void;
  answerDelivery?: QuestionAnswerDelivery;
  onRecoverAnswer?: (rejected: boolean) => void;
}) {
  const { busy, error, resolve } = useAttentionResolution(card, request, refresh);
  const diagnostic = card.payload && 'diagnostics' in card.payload ? card.payload : null;
  const pendingDiagnostics = card.resolution?.diagnostic_pending_keys ?? (card.state === 'superseded' ? [] : null);
  const acknowledgement = isAcknowledgement(card.kind);
  const openQuestion = isOpenQuestion(card);
  const inlineAnswer = card.kind === 'question' && card.choices.length > 0;
  const draftKey = `trade-compass.bot-question-answer:${card.id}`;
  const choices = card.kind === 'question' ? card.choices.filter(choice => !card.question.includes(choice) && !messageText?.includes(choice)) : [];

  useEffect(() => {
    if (card.kind === 'question' && card.state === 'resolved') {
      try {
        localStorage.removeItem(draftKey);
      } catch {
        // Resolving a question does not depend on draft storage.
      }
    }
  }, [card.kind, card.state, draftKey]);

  return (
    <div
      className="bot-conversation-attention"
      id={attentionAnchor(card.id)}
      tabIndex={-1}
      aria-label={card.question}
      data-kind={card.kind}
      data-open={openQuestion || (acknowledgement && card.state === 'open') || undefined}
    >
      {messageText?.trim() ? renderText(messageText) : null}
      {card.question.trim() && !messageText?.includes(card.question.trim()) ? renderText(card.question) : null}
      {choices.length ? (
        <ul className="bot-choice-chips" aria-label="快捷选项">
          {choices.map((choice, index) => (
            <li key={index}>
              {openQuestion ? (
                <button type="button" className="bot-choice-chip" disabled={choicesDisabled} onClick={() => onReply(choice)}>
                  {choice}
                </button>
              ) : (
                <span className="bot-choice-chip is-static">{choice}</span>
              )}
            </li>
          ))}
        </ul>
      ) : null}
      {openQuestion && inlineAnswer ? (
        <InlineQuestionAnswer storageKey={draftKey} disabled={choicesDisabled} onReply={onReply} />
      ) : null}
      {answerDelivery ? (
        <div className="bot-inline-answer-feedback">
          {answerDelivery.error ? <p role="alert" className="bot-inline-alert">{answerDelivery.error}</p> : (
            <p role="status">{answerDelivery.busy ? '正在发送回答…' : '回答发送状态待确认。'}</p>
          )}
          {!answerDelivery.busy && onRecoverAnswer ? (
            <button type="button" className="bot-btn-link" onClick={() => onRecoverAnswer(!!answerDelivery.rejected)}>
              {answerDelivery.rejected ? '关闭提示' : '重试回答'}
            </button>
          ) : null}
        </div>
      ) : null}
      {card.kind === 'cascade_limit' && workTitle ? <p className="bot-attention-work-ref">关联工作：{workTitle}</p> : null}
      {card.uncertainty ? <p className="bot-attention-uncertainty">{card.uncertainty}</p> : null}
      {diagnostic ? (
        <details className="bot-disclosure">
          <summary>
            <span>{pendingDiagnostics ? '查看处理记录' : '查看待核对项'}</span>
            <ChevronGlyph />
          </summary>
          <div className="bot-disclosure-body">
            <p className="bot-disclosure-meta">核对时间 {shanghaiTime(diagnostic.reported_at)}（上海）</p>
            <ul className="bot-diagnostic-list">
              {diagnostic.diagnostics.map(({ key, title, detail, since, event_id: eventId }) => (
                <li key={key}>
                  <div className="bot-diagnostic-head">
                    <strong>{title}</strong>
                    {pendingDiagnostics ? (
                      <span className="bot-mini-tag" data-active={pendingDiagnostics.includes(key) || undefined}>
                        {pendingDiagnostics.includes(key) ? '仍待处理' : '已恢复'}
                      </span>
                    ) : null}
                  </div>
                  <p>{detail}</p>
                  <p className="bot-disclosure-meta">持续自 {shanghaiTime(since)}（上海）</p>
                  {eventId && onOpenObservation ? (
                    <button
                      type="button"
                      className="bot-btn-link"
                      aria-label={`查看 ${title} 的观察记录`}
                      onClick={() => onOpenObservation(eventId)}
                    >
                      查看观察记录
                    </button>
                  ) : null}
                </li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}

      {card.kind === 'cascade_limit' && card.work_id ? <BotFollowupReplay workId={card.work_id} request={request} /> : null}
      {error ? <p role="alert" className="bot-inline-alert">{error}</p> : null}
      {(!openQuestion || !inlineAnswer) ? <div className="bot-conversation-footer">
        {openQuestion ? (
          <button type="button" className="bot-reply-pill" onClick={() => onReply()}>
            <ReplyGlyph />
            <span>回复</span>
          </button>
        ) : acknowledgement && card.state === 'open' ? (
          <button type="button" className="bot-ack-pill" disabled={busy} onClick={() => void resolve({ decision: 'approve' })}>
            <CheckGlyph />
            <span>{busy ? '正在确认…' : '知道了'}</span>
          </button>
        ) : (
          <span className="bot-conversation-resolved">
            {card.kind === 'question' && card.state === 'resolved' ? '已回复' : attentionLabel(card)}
          </span>
        )}
      </div> : null}
    </div>
  );
}

export function BotAttentionCard({
  card,
  request,
  refresh,
  renderText,
}: {
  card: Attention;
  request: BotRequest;
  refresh: () => void;
  renderText: (text: string) => ReactNode;
}) {
  const [decision, setDecision] = useState<'standing_decision' | 'do_not_do' | null>(null);
  const [record, setRecord] = useState('');
  const [editing, setEditing] = useState(false);
  const [bandError, setBandError] = useState('');
  const [quoteRead, setQuoteRead] = useState<{ id: string; revision: number; value: AttentionQuote } | null>(null);
  const [loading, setLoading] = useState(false);
  const [quoteError, setQuoteError] = useState('');
  const quoteDetailsRef = useRef<HTMLDetailsElement>(null);
  const quantityInputRef = useRef<HTMLInputElement>(null);
  const decisionInputRef = useRef<HTMLInputElement>(null);
  const { busy, error, resolve: resolveAttention } = useAttentionResolution(card, request, refresh);

  useEffect(() => {
    if (editing) requestAnimationFrame(() => quantityInputRef.current?.focus());
  }, [editing]);

  useEffect(() => {
    if (decision) requestAnimationFrame(() => decisionInputRef.current?.focus());
  }, [decision]);

  const order = card.payload && 'symbol' in card.payload ? card.payload : null;
  const rules = card.payload && 'version' in card.payload ? card.payload : null;
  const delegation = card.payload && 'delegation' in card.payload ? card.payload.delegation : null;
  const skill = card.payload && 'skill' in card.payload ? card.payload.skill : null;
  const responsibility = card.payload && 'trigger' in card.payload ? card.payload : null;
  const alertApproval =
    card.payload &&
    ('price_alert' in card.payload ||
      'price_analysis' in card.payload ||
      'risk_alert' in card.payload ||
      'suspension_alert' in card.payload)
      ? card.payload
      : null;
  const announcementApproval = card.payload && 'announcement_alert' in card.payload ? card.payload : null;
  const requiresApproval = rules || skill || delegation || responsibility || alertApproval || announcementApproval;
  const path = `/attentions/${card.id}`;
  const open = card.state === 'open';
  const waiting = card.state === 'waiting_price';
  const quote = quoteRead?.id === card.id && quoteRead.revision === card.revision ? quoteRead.value : null;
  const canActOnOrder = !card.deadline_reached && quote?.actionable !== false;
  const label =
    quote?.actionable === false && !card.deadline_reached
      ? quote.code === 'attention_expired'
        ? '已到截止时间'
        : '订单状态已更新'
      : attentionLabel(card);
  const tone = cardTone(card);

  async function updateQuote() {
    if (quoteDetailsRef.current && !quoteDetailsRef.current.open) {
      quoteDetailsRef.current.open = true;
    }
    setLoading(true);
    setQuoteError('');
    try {
      const value = await request<AttentionQuote>(`${path}/quote`);
      setQuoteRead({ id: card.id, revision: card.revision, value });
      if (value.actionable === false) refresh();
    } catch (err) {
      setQuoteError(errorText(err));
    } finally {
      setLoading(false);
    }
  }

  function resolve(fields: object) {
    return resolveAttention(fields, () => {
      setEditing(false);
      setBandError('');
      setDecision(null);
    });
  }

  return (
    <section
      className="bot-attention-card"
      id={attentionAnchor(card.id)}
      tabIndex={-1}
      aria-label={card.title}
      data-tone={tone}
      data-kind={card.kind}
    >
      <header className="bot-attention-header">
        <div className="bot-attention-heading">
          <small className="bot-attention-eyebrow">{cardCategoryLabel(card)}</small>
          <h3>{card.title}</h3>
        </div>
        <span className="bot-attention-badge" data-tone={tone}>
          <i aria-hidden="true" />
          {label}
        </span>
      </header>

      <div className="bot-attention-body">{renderText(card.question)}</div>

      {card.uncertainty ? <p className="bot-attention-uncertainty">{card.uncertainty}</p> : null}

      {order ? (
        <div className="bot-order-ticket" data-side={order.side}>
          <div className="bot-order-ticket-head">
            <span className={`bot-order-side-pill ${order.side === 'buy' ? 'is-buy' : 'is-sell'}`}>
              {order.side === 'buy' ? '买入' : '卖出'} {formatSecurityQuantity(order.quantity, card.quantity_unit)}
            </span>
            <strong className="bot-order-instrument">
              {order.name ? `${order.name} ` : ''}
              <code>{order.symbol}</code>
            </strong>
            <span className="bot-order-account-pill">
              {order.account_name || accounts[order.account] || order.account}
            </span>
          </div>
          <dl className="bot-order-facts">
            <div>
              <dt>成交区间</dt>
              <dd className="bot-order-band">¥{order.price_min} – ¥{order.price_max}</dd>
            </div>
            <div>
              <dt>参考现价</dt>
              <dd>
                ¥{order.reference_price} · {priceSourceLabel(order.reference_price_source)}
                <small>{timeLabel(order.reference_price_as_of)}</small>
              </dd>
            </div>
            <div>
              <dt>当日有效至（上海）</dt>
              <dd>{shanghaiTime(order.expires_at)}</dd>
            </div>
          </dl>
          {order.risks?.length ? (
            <ul className="bot-order-risks" aria-label="订单风险提示">
              {order.risks.map((risk, idx) => (
                <li key={idx}>{risk}</li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : card.expires_at ? (
        <p className="bot-attention-expiry">有效至（上海） {shanghaiTime(card.expires_at)}</p>
      ) : null}

      {rules ? (
        <div className="bot-rule-review">
          <p className="bot-review-version">版本 {rules.version}</p>
          <div className="bot-diff-grid">
            <div>
              <h4>修改前</h4>
              <pre>{rules.before || '新增规则'}</pre>
            </div>
            <div>
              <h4>修改后</h4>
              <pre>{rules.after}</pre>
            </div>
          </div>
        </div>
      ) : null}

      {skill ? (
        <div className="bot-rule-review">
          <p className="bot-review-version">
            <strong>{skill.name}</strong> · {skill.base_version ? `版本 ${skill.base_version} → ${skill.next_version}` : `新建版本 ${skill.next_version}`}
          </p>
          <details className="bot-disclosure" open={open}>
            <summary>
              <span>查看全文与版本差异</span>
              <ChevronGlyph />
            </summary>
            <div className="bot-disclosure-body">
              {skill.before ? (
                <>
                  <h4>当前版本全文</h4>
                  <pre>{skill.before}</pre>
                </>
              ) : null}
              <h4>草稿全文</h4>
              <pre>{skill.after}</pre>
              <h4>版本差异</h4>
              <pre>{skill.diff}</pre>
              <h4>提炼依据</h4>
              <div className="bot-skill-evidence">
                {skill.evidence.map(({ message_id: messageId, role, quote: excerpt }, index) => (
                  <blockquote key={`${messageId}-${index}`}>
                    <strong>{role === 'previous_skill' ? '原技能内容' : role === 'user' ? '你的原话示范' : '幕僚执行示范'}</strong>
                    <pre>{excerpt}</pre>
                  </blockquote>
                ))}
              </div>
            </div>
          </details>
        </div>
      ) : null}

      {delegation ? (
        <div className="bot-delegation-box">
          <p className="bot-delegation-objective">{delegation.objective}</p>
          <dl className="bot-order-facts">
            <div>
              <dt>授权边界</dt>
              <dd>仅本次只读核验</dd>
            </div>
            <div>
              <dt>可读范围</dt>
              <dd>
                {[
                  ...delegation.sources.map(source => source.name),
                  ...(delegation.market_data ? ['公开行情'] : []),
                  ...(delegation.web_research ? ['公开网页与公告'] : []),
                ].join('、') || '仅限内部摘要'}
              </dd>
            </div>
            {delegation.artifacts?.length ? (
              <div>
                <dt>已核验成果</dt>
                <dd>
                  <ul className="bot-compact-list">
                    {delegation.artifacts.map(artifact => (
                      <li key={artifact.id}>
                        {artifact.name} · 第 {artifact.revision} 版
                      </li>
                    ))}
                  </ul>
                </dd>
              </div>
            ) : null}
          </dl>
        </div>
      ) : null}

      {responsibility ? (
        <div className="bot-mandate-summary">
          {responsibility.trigger.kind === 'holding_suspension' ? (
            <p>{responsibility.risk_scope ? `${responsibility.risk_scope.account_name} · 持仓停牌` : triggerLabel(responsibility.trigger)} · 仅记入观察回放</p>
          ) : responsibility.risk_scope ? (
            <p>{responsibility.risk_scope.account_name} · {triggerLabel(responsibility.trigger)}</p>
          ) : responsibility.trigger.kind === 'work_events' ? (
            <p>{triggerLabel(responsibility.trigger)} · 后续异动与核对结果持续归入原工作</p>
          ) : responsibility.trigger.kind === 'signal_review' ? (
            <p>{triggerLabel(responsibility.trigger)} · 收盘后自动复盘，结果记入观察回放</p>
          ) : responsibility.trigger.kind === 'announcement' || responsibility.trigger.kind === 'holding_announcements' ? (
            <p>
              {triggerLabel(responsibility.trigger)} ·{' '}
              {responsibility.trigger.kind === 'holding_announcements' && responsibility.trigger.review_documents
                ? '自动核对公开公告正文，结果记入观察回放'
                : '静默观察，有新增公告时记入观察回放'}
            </p>
          ) : (
            <p>
              {responsibility.trigger.kind === 'price_condition' ? '触发条件' : '跟进节奏'} {triggerLabel(responsibility.trigger)} ·{' '}
              {responsibility.trigger.kind === 'price_condition'
                ? '静默观察，触发后可在回放中核对'
                : responsibility.notify_when === 'every_result'
                  ? '每次完成后提醒'
                  : '仅在有实质变化时提醒'}
            </p>
          )}
        </div>
      ) : null}

      {alertApproval ? (
        <div className="bot-mandate-summary">
          <p>{alertApproval.objective}</p>
          <p>
            {triggerLabel(alertApproval.condition)} · 过去 7 天命中 {alertApproval.hits} 次，有效观察记录 {alertApproval.valid_records} 条
          </p>
          <p className="bot-disclosure-meta">统计截至 {shanghaiTime(alertApproval.window_end)}（上海）</p>
        </div>
      ) : null}

      {announcementApproval ? (
        <div className="bot-mandate-summary">
          <p>
            {triggerLabel(announcementApproval.condition)} · 过去 7 天共核对 {announcementApproval.reviewed} 批公告，按此标准会提醒 {announcementApproval.would_alert} 次
          </p>
          <p className="bot-disclosure-meta">统计截至 {shanghaiTime(announcementApproval.window_end)}（上海）</p>
        </div>
      ) : null}

      {card.resolution?.error ? <p className="bot-resolution-note">{card.resolution.error}</p> : null}
      {card.resolution?.suspension ? <SuspensionNotice evidence={card.resolution.suspension} /> : null}
      {card.resolution?.superseded_by ? (
        <button type="button" className="bot-btn-link" onClick={() => focusAttention(card.resolution!.superseded_by!)}>
          查看修改后的新订单
        </button>
      ) : null}

      {error ? <p role="alert" className="bot-inline-alert">{error}</p> : null}

      {order && (open || waiting) ? (
        <div className="bot-order-execution">
          <details
            ref={quoteDetailsRef}
            className="bot-disclosure bot-quote-inspector"
            data-order-actions
            onToggle={event => {
              if (event.currentTarget.open && !card.deadline_reached && !loading) void updateQuote();
            }}
          >
            <summary>
              <span className="bot-quote-summary-row">
                <span>核对实时行情</span>
                {quote?.available && quote.current_price != null ? (
                  <span className="bot-quote-summary-pill" data-in-band={quote.in_band || undefined}>
                    ¥{quote.current_price} · {quote.in_band ? '区间内' : '区间外'}
                  </span>
                ) : null}
              </span>
              <ChevronGlyph />
            </summary>
            <div className="bot-disclosure-body bot-quote-readout">
              <div className="bot-quote-readout-row">
                {card.deadline_reached ? (
                  <p role="status">已过当日有效截止时间，请核对最终状态。</p>
                ) : loading ? (
                  <p role="status">正在获取最新盘口价…</p>
                ) : quoteError ? (
                  <p role="alert" className="bot-inline-alert">{quoteError}</p>
                ) : quote ? (
                  <p role="status" data-in-band={quote.in_band || undefined}>
                    {waiting && quote.available
                      ? `最新价 ¥${quote.current_price} · ${quote.in_band ? '已进入目标区间，等待系统撮合确认' : '暂未进入目标区间，继续挂单等待'}`
                      : quote.status_text}
                    {quote.price_as_of ? ` · ${shanghaiTime(quote.price_as_of)}` : ''}
                  </p>
                ) : null}
                {!card.deadline_reached ? (
                  <button type="button" className="bot-btn-ghost bot-quote-refresh-btn" disabled={loading} onClick={() => void updateQuote()}>
                    {loading ? '更新中…' : '刷新实时价'}
                  </button>
                ) : null}
              </div>
              {!loading && !quoteError && quote?.suspension ? <SuspensionNotice evidence={quote.suspension} /> : null}
            </div>
          </details>

          {canActOnOrder && !editing ? (
            <div className="bot-attention-actions">
              {open ? (
                <>
                  <button type="button" className="bot-btn-primary" disabled={busy} onClick={() => void resolve({ decision: 'approve' })}>
                    {busy ? '正在提交…' : '同意'}
                  </button>
                  <button
                    type="button"
                    className="bot-btn-secondary"
                    disabled={busy}
                    aria-expanded={editing}
                    onClick={() => {
                      setBandError('');
                      setDecision(null);
                      setEditing(true);
                    }}
                  >
                    修改订单
                  </button>
                  <span className="bot-actions-divider" aria-hidden="true" />
                  <button
                    type="button"
                    className="bot-btn-ghost"
                    disabled={busy}
                    aria-expanded={decision === 'do_not_do'}
                    onClick={() => {
                      setEditing(false);
                      setDecision(current => (current === 'do_not_do' ? null : 'do_not_do'));
                      setRecord('');
                    }}
                  >
                    不同意并记入不做清单
                  </button>
                  <button type="button" className="bot-btn-danger-outline" disabled={busy} onClick={() => void resolve({ decision: 'reject' })}>
                    拒绝
                  </button>
                </>
              ) : (
                <button type="button" className="bot-btn-danger-outline" disabled={busy} onClick={() => void resolve({ decision: 'withdraw' })}>
                  {busy ? '正在撤单…' : '撤单'}
                </button>
              )}
            </div>
          ) : null}

          {open && canActOnOrder && editing ? (
            <form
              className="bot-order-edit-form"
              onKeyDown={event => {
                if (event.key === 'Escape') {
                  event.stopPropagation();
                  setEditing(false);
                  setBandError('');
                }
              }}
              onSubmit={event => {
                event.preventDefault();
                const values = new FormData(event.currentTarget);
                const min = Number(values.get('price_min'));
                const max = Number(values.get('price_max'));
                if (min > max) {
                  setBandError('价格区间下限不能高于上限，请核对后再提交。');
                  return;
                }
                setBandError('');
                void resolve({
                  decision: 'modify',
                  quantity: Number(values.get('quantity')),
                  price_min: min,
                  price_max: max,
                  expires_at: `${values.get('expires_at')}:00+08:00`,
                });
              }}
            >
              <div className="bot-order-edit-grid">
                <label>
                  {card.quantity_unit ? `${card.quantity_unit}数` : '数量'}
                  <input ref={quantityInputRef} name="quantity" type="number" min="1" required defaultValue={order.quantity} />
                </label>
                <label>
                  价格下限 (¥)
                  <input name="price_min" type="number" min="0.001" step="0.001" required defaultValue={order.price_min} onChange={() => setBandError('')} />
                </label>
                <label>
                  价格上限 (¥)
                  <input name="price_max" type="number" min="0.001" step="0.001" required defaultValue={order.price_max} onChange={() => setBandError('')} />
                </label>
                <label>
                  当日有效至（上海）
                  <input
                    name="expires_at"
                    type="datetime-local"
                    required
                    defaultValue={shanghaiTime(order.expires_at).replace(' ', 'T').slice(0, 16)}
                  />
                </label>
              </div>
              {bandError ? <p role="alert" className="bot-inline-alert">{bandError}</p> : null}
              <div className="bot-attention-actions">
                <button type="submit" className="bot-btn-primary" disabled={busy}>
                  {busy ? '正在提交…' : '修改并同意'}
                </button>
                <button
                  type="button"
                  className="bot-btn-ghost"
                  disabled={busy}
                  onClick={() => {
                    setEditing(false);
                    setBandError('');
                  }}
                >
                  取消修改
                </button>
              </div>
            </form>
          ) : null}
        </div>
      ) : null}

      {open && requiresApproval ? (
        <div className="bot-attention-actions">
          <button type="button" className="bot-btn-primary" disabled={busy} onClick={() => void resolve({ decision: 'approve' })}>
            {busy ? '正在确认…' : '同意'}
          </button>
          <button type="button" className="bot-btn-danger-outline" disabled={busy} onClick={() => void resolve({ decision: 'reject' })}>
            拒绝
          </button>
        </div>
      ) : null}

      {skill && card.state === 'save_paused' ? (
        <div className="bot-attention-actions">
          <button type="button" className="bot-btn-primary" disabled={busy} onClick={() => void resolve({ decision: 'retry_skill' })}>
            {busy ? '正在保存…' : '重试保存'}
          </button>
        </div>
      ) : null}

      {open && (!order || canActOnOrder) && decision ? (
        <form
          className="bot-standing-decision-form"
          onKeyDown={event => {
            if (event.key === 'Escape') {
              event.stopPropagation();
              setDecision(null);
            }
          }}
          onSubmit={event => {
            event.preventDefault();
            void resolve({
              decision: decision === 'do_not_do' ? 'reject' : 'answer',
              answer: record,
              record_decision: {
                kind: decision,
                scope_type: 'attention_key',
                scope_value: card.dedupe_key,
                user_quote: record,
              },
            });
          }}
        >
          <label>
            {decision === 'do_not_do' ? '记入不做清单的原则' : '以后沿用的决定'}
            <input
              ref={decisionInputRef}
              value={record}
              maxLength={2000}
              placeholder={decision === 'do_not_do' ? '例如：近期不追高缩量脉冲，或暂不加仓该标的' : '例如：默认采用 20 个交易日观察窗口'}
              onChange={event => setRecord(event.target.value)}
              required
            />
          </label>
          <p className="bot-form-hint">
            保存后将自动拦截同类提议，可在「我的决定」中随时管理。
          </p>
          <div className="bot-attention-actions">
            <button type="submit" className="bot-btn-primary" disabled={busy || !record.trim()}>
              {busy ? '正在保存…' : '确认并保存决定'}
            </button>
            <button type="button" className="bot-btn-ghost" onClick={() => setDecision(null)}>
              取消
            </button>
          </div>
        </form>
      ) : null}
    </section>
  );
}

export function LabSummary({ lab }: { lab: Lab }) {
  const trades = sortByRecency(lab.recent_trades ?? [], trade => trade.timestamp, { tieBreak: 'reverse-index' });
  const returnTone = lab.total_return_pct > 0 ? 'market-up' : lab.total_return_pct < 0 ? 'market-down' : '';
  return (
    <div className="bot-lab-summary">
      {lab.hypothesis ? <p className="bot-lab-hypothesis">{lab.hypothesis}</p> : null}
      <div className="bot-lab-metrics">
        <div>
          <span>初始本金</span>
          <strong>¥{lab.initial_capital}</strong>
        </div>
        <div>
          <span>可用现金</span>
          <strong>¥{lab.available_cash}</strong>
        </div>
        <div>
          <span>{lab.valuation_is_fresh ? '当前净值' : '参考净值（部分持仓缺实时价）'}</span>
          <strong>¥{lab.total_equity}</strong>
        </div>
        <div>
          <span>累计收益 · {lab.trade_count} 笔成交</span>
          <strong className={returnTone}>
            {lab.total_return_pct > 0 ? '+' : ''}
            {lab.total_return_pct}%
          </strong>
        </div>
      </div>
      {lab.positions.length ? (
        <div className="bot-lab-section">
          <h4>当前持仓</h4>
          <ul className="bot-lab-positions">
            {lab.positions.map(position => (
              <li key={position.symbol}>
                <strong>{position.symbol}</strong>
                <span>
                  {formatSecurityQuantity(position.quantity, position.quantity_unit)} · ¥{position.last_price}
                  {position.quantity_unit ? `/${position.quantity_unit}` : ''}
                </span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {trades.length ? (
        <div className="bot-lab-section">
          <h4>{trades.length < lab.trade_count ? `最近 ${trades.length} 笔成交` : '成交流水'}</h4>
          <ul className="bot-lab-trades">
            {trades.map(trade => (
              <li key={trade.trade_id} data-side={trade.side}>
                <div className="bot-lab-trade-line">
                  {trade.side === 'buy' ? '买入' : '卖出'} {trade.symbol} · {formatSecurityQuantity(trade.quantity, trade.quantity_unit)} · ¥{trade.price}
                  {trade.quantity_unit ? `/${trade.quantity_unit}` : ''}
                </div>
                <span>
                  <time dateTime={trade.timestamp}>
                    {/(?:Z|[+-]\d{2}:\d{2})$/.test(trade.timestamp)
                      ? shanghaiTime(trade.timestamp)
                      : trade.timestamp.slice(0, 19).replace('T', ' ')}
                  </time>
                  （上海）
                </span>
              </li>
            ))}
          </ul>
        </div>
      ) : lab.trade_count > 0 ? (
        <p className="bot-disclosure-meta">成交明细暂不可查看。</p>
      ) : null}
    </div>
  );
}

const delegationLabels: Record<DelegationReceipt['state'], string> = {
  verified: '已核验通过',
  incomplete: '未完成核验',
  missing_evidence: '资料不足',
  execution_failed: '执行失败',
  stopped: '已停止',
  changed: '授权已变更',
  timed_out: '已超时',
};

export function BotDelegationReceipt({
  receipt,
  onOpen,
}: {
  receipt: DelegationReceipt;
  onOpen: (id: string) => void;
}) {
  const { artifact_id: id, missing_items: missingItems, specialist_name: specialist, state } = receipt;
  return (
    <details className="bot-disclosure bot-delegation-receipt" data-state={state}>
      <summary>
        <span>专员核验回执 · {specialist}</span>
        <ChevronGlyph />
      </summary>
      <div className="bot-disclosure-body">
        <p className="bot-delegation-meta">
          <strong>{specialist}</strong> · <span>{delegationLabels[state]}</span>
        </p>
        {state === 'missing_evidence' && missingItems?.length ? (
          <>
            <p className="bot-disclosure-meta">待补充或核实事项</p>
            <ul className="bot-compact-list" aria-label="待核实事项">
              {missingItems.map(item => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </>
        ) : null}
        {id && state === 'verified' ? (
          <button type="button" className="bot-btn-secondary" onClick={() => onOpen(id)}>
            查看核验报告
          </button>
        ) : null}
      </div>
    </details>
  );
}
