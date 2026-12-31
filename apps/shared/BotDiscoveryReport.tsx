import { useState, type ReactNode } from 'react';

type Receipt = { revision: number; reaction: 'useful' | 'not_useful' | 'clear' | null };
export type FollowupState = { state: 'active' | 'paused' | 'taken_over'; revision: number };

type PriceResponse = {
  start: string; through: string; benchmark: string | null;
} & ({ status: 'unavailable'; reason: 'missing_origin' | 'missing_quote' | 'missing_session' | 'suspended' | 'unconfirmed' } | {
  status: 'observed'; sessions: number; min_peers: number; original_peers: number;
  subject_pct: number; reference_pct: number; difference_pp: number;
});

function PriceChange({ reaction: r }: { reaction: PriceResponse }) {
  if (r.status === 'unavailable') {
    const reasons = { missing_origin: '无法核对原始基准', missing_session: '交易日资料不连续', missing_quote: '缺少可比行情',
      suspended: '标的或基准有全天停牌', unconfirmed: '无法核对标的或基准的停复牌行情' };
    return <p>从 {r.start} 至 {r.through}，{reasons[r.reason]}，暂不比较涨跌。</p>;
  }
  const points = r.difference_pp;
  const delta = points === 0 ? '与基准持平' : (points > 0 ? '高于' : '低于') + '基准 '
    + (Math.abs(points) < 0.005 ? '不足 0.01' : Math.abs(points).toFixed(2)) + ' 个百分点';
  return (
    <div>
      <p>从 {r.start} 收盘至 {r.through}，标的涨跌幅为 {r.subject_pct.toFixed(2)}%，
        {r.benchmark || '原行业同行'} 为 {r.reference_pct.toFixed(2)}%，{delta}。</p>
      <p className="bot-muted">按 {r.sessions} 个交易日的涨跌幅复合计算，未计费用。
        {!r.benchmark && <>剔除标的后，原有 {r.original_peers} 家同行，每天至少 {r.min_peers} 家有数据，取当日中位数。</>}</p>
    </div>
  );
}

type Publications = {
  start: string; through: string; page: number; hits: number; basis: string; eps_gap?: string;
  rows: { id: string; org: string; org_id: string; published: string; title: string;
    eps: Record<string, number>; target_price: string }[];
};

function AnalystPublications({ page }: { page: Publications }) {
  return (
    <details style={{ overflowWrap: 'anywhere' }}>
      <summary>{page.start} 至 {page.through} · 第 {page.page} 页，本页 {page.rows.length} 篇，共 {page.hits} 篇</summary>
      <p className="bot-muted">{page.basis}</p>
      {page.eps_gap && <p>无法核实当时的预测财年，未列出每股盈利预测。</p>}
      {page.rows.map(item => (
        <p key={item.id}>
          {item.published} · {item.org || '机构 ' + item.org_id}<br />
          <a href={`https://data.eastmoney.com/report/info/${item.id}.html`} target="_blank" rel="noreferrer">
            {item.title}（{item.id}）
          </a>
          {Object.keys(item.eps).length > 0 && <>
            <br />每股盈利预测 {Object.entries(item.eps).map(([year, value]) => `${year} 年 ${value} 元`).join('、')}
          </>}
          {item.target_price && <><br />目标价 {item.target_price} 元</>}
        </p>
      ))}
    </details>
  );
}

type Filing = { key: string; as_of: string; reused: boolean; quote: string; claim: string; excerpt: string; page?: number; through?: number };

function Citations({ entries }: { entries: Filing[] }) {
  return entries.map((source, i) => (
    <div key={i}>
      <strong>{source.claim}</strong>
      <p>「{source.quote}」</p>
      <p className="bot-muted" style={{ overflowWrap: 'anywhere' }}>{source.reused ? '沿用存档' : '本轮取证'} · {source.as_of} · {source.key.replace(/^fresh\//, '').replace('/pdf/', ' · ').split('/')[0]}</p>
      {source.excerpt && <details>
        <summary>查看公告片段{source.page && ` · 第 ${source.page}${source.through && source.through !== source.page ? '–' + source.through : ''} 页`}</summary>
        <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{source.excerpt}</p>
      </details>}
    </div>
  ));
}

type MethodCheck = { state: 'unverified' } | {
  state: 'active' | 'suspended' | 'conflict' | 'needs_repair'; trial_days: number;
  plans?: { day: string; through: string; criterion: string; observations: number; expired: boolean;
    matched_days: string[]; failed_days: string[] }[];
  trials: { day: string; disposition: 'keep' | 'suspend' | 'restore'; same_output: boolean;
    impact: string; lesson: string }[];
};

function MethodReviews({ check }: { check: MethodCheck }) {
  if (check.state === 'unverified') return <p>无法核对后续复验记录。</p>;
  const state = { active: '可供参考', suspended: '已暂停沿用', conflict: '复验意见有冲突，暂不沿用',
    needs_repair: '复算未完成，方法待修复' }[check.state];
  if (!check.trials.length && !check.plans?.length) return <p>{state}</p>;
  return <details style={{ overflowWrap: 'anywhere' }}>
    <summary>后续复验 · {check.trial_days} 个观察日 · {state}</summary>
    {check.plans?.map((plan, i) => (
      <div key={i}>
        <strong>{plan.day} 登记 · 截至 {plan.through}{plan.expired ? ' · 已结束' : ''}</strong>
        <p>{plan.criterion}</p>
        <p>登记后同一范围内已完成 {plan.observations} 个观察日，{plan.matched_days.length} 日有配对复验。</p>
        {!!plan.failed_days.length && <p>复算失败或未完成的日期为 {plan.failed_days.join('、')}。</p>}
      </div>
    ))}
    {!!check.plans?.length && <p className="bot-muted">配对复验表示用同一批资料重跑了新旧方法并记录了判断，仍需对照判据核实效果。</p>}
    {check.trials.map((t, i) => (
      <div key={i}>
        <strong>{t.day} · {t.disposition === 'suspend' ? '暂停沿用' : t.disposition === 'restore' ? '恢复参考' : '复验'}</strong>
        <p className="bot-muted">{check.plans?.some(p => p.matched_days.includes(t.day)) ? '复验前已有判据' : '未关联事先判据'}</p>
        <p>新旧方法计算结果{t.same_output ? '相同' : '不同'}。{t.impact}</p>
        <p>{t.lesson}</p>
      </div>
    ))}
  </details>;
}

const relations = {
  previous: '查看上次判断', next: '查看后续复查', corrects: '查看被更正的判断', corrected_by: '查看更正',
};
type DecisionLink = { relation: keyof typeof relations; report_id: string; id: string; day: string };

export function focusStudy(id: string, decision?: string, exact = false) {
  const record = document.getElementById('bot-study-' + id);
  if (!(record instanceof HTMLDetailsElement)) return null;
  const note = decision ? document.getElementById('bot-followup-' + decision) : null;
  const match = note && record.contains(note) ? note : null;
  if (!match && exact) return null;
  record.open = true;
  const destination = match ?? record.querySelector('summary') ?? record;
  destination.focus({ preventScroll: true });
  destination.scrollIntoView?.({ block: 'start' });
  return destination;
}

function DecisionLinks({ links }: { links: DecisionLink[] }) {
  const [missing, setMissing] = useState(false);
  return <>
    <div className="bot-message-links research-actions">
      {links.map(link => (
        <button key={link.id} type="button" className="bot-text-link secondary"
          onClick={() => setMissing(!focusStudy(link.report_id, link.id, true))}>
          {relations[link.relation]} · {link.day}
        </button>
      ))}
    </div>
    {missing && <p role="alert">找不到关联的判断，请刷新核对。</p>}
  </>;
}

export type NativeReview = {
  comparisons?: { benchmark: string; candidate: string; mechanism: string; judgment: string; invalidate: string; relative_label?: string;
    downside?: string | null; evidence_status?: 'observed' | 'unavailable';
    unavailable: number; citations: Filing[] }[];
  method_updates?: { day: string; impact: string; lesson: string; program?: string }[];
  method_checks?: Record<string, MethodCheck>;
  due_reviews?: { subject: string; hypothesis?: string | null; price_response?: PriceResponse;
    member_reactions?: Record<string, PriceResponse>; missing_members?: string[];
    changes?: Record<string, { notices?: string[]; financials?: unknown }> }[];
  decisions?: { id: string; control?: FollowupState; subject: string; benchmark?: string | null; hypothesis?: string | null; finding: string; action: string; invalidate: string;
    delivery?: string | null; delivery_reason?: string | null; links?: DecisionLink[];
    tracking_blocked?: 'scope'; owner_state?: FollowupState['state'] | null;
    pending_review?: { since: string; last: string; observations: number; reasons: string[] };
    claim_issue?: 'conflict' | 'ambiguous';
    members?: string[];
    revisit?: string; above?: number; below?: number; source?: string; source_name?: string; parent?: string;
    briefing?: { at: string }; reminder?: { until: string; delay_cost: string };
    evidence?: { status: 'observed' | 'unavailable'; as_of?: string; excerpt?: string; page?: number;
      indices?: string[];
      observations?: { subject: string; key: string; label: string; excerpt?: string; page?: number; publications?: Publications }[];
      through?: number; citations?: Filing[] } | null }[];
  triggered?: string[];
  id: string; day: string; report: string; feedback: Receipt; live_web: boolean;
  suspension_check?: { status: 'observed' | 'unavailable' | 'execution_failed'; suspended: number; unconfirmed: number };
  notice_window?: { cutoff: string; earlier: number; revised: number; missing_time: number };
  statement_sources?: Record<string, { status: 'observed' | 'unavailable' | 'execution_failed'; missing_time?: number }>;
  consulted_days: string[];
  reused_filings: { key: string; as_of: string; origin: string }[];
};

export function deliveryText(status: string, reason?: string | null, at?: string, legacy = false) {
  switch (status) {
    case 'withheld':
      switch (reason) {
        case 'inactive': return '未发布 · 研究权限或状态已变化';
        case 'expired': return '未发布 · 已过有效期或已有后续判断';
        case 'insufficient': return '未发布 · 未满足提醒条件';
        case 'conflict':
        case 'ambiguous': return '未发布 · 依据待复核';
        default: return '未发布';
      }
    case 'pending': return '主对话写入待确认';
    case 'uncertain': return '暂时无法确认主对话是否写入';
    case 'missing_message': return '主对话中找不到这条消息，可在此查看研究原文';
    case 'unreadable_message': return '主对话原消息暂不可读，可在此查看研究原文';
    case 'local': return '已写入主对话';
    case 'scheduled': return (legacy ? '已写入主对话，等待本机简报' : '已写入主对话，等待合并提醒')
      + (at ? '（北京时间 ' + at + '）' : '');
    case 'published': return legacy ? '已写入主对话，本机通知待确认' : '已写入主对话，本机提醒待确认';
    case 'delivered': return legacy ? '已写入主对话和本机通知' : '已写入主对话和本机提醒';
    default: return '消息状态待核实';
  }
}

const triggerLabels: Record<string, string> = {
  announcement: '公告变化', financials: '财务数据更新', date: '到达复查日期',
  above: '收盘价达到或高于设定值', below: '收盘价达到或低于设定值',
};

function reasons(items: string[]) {
  return items.map(item => triggerLabels[item]).filter(Boolean).join('、');
}

export function PendingReviews({ reports, chevron }: { reports?: NativeReview[]; chevron: ReactNode }) {
  const [missing, setMissing] = useState(false);
  const rows = reports?.flatMap(r => (r.decisions ?? []).flatMap(n =>
    n.pending_review ? [{ report: r.id, n, pending: n.pending_review }] : []));
  if (!rows?.length) return null;
  rows.sort((a, b) => a.pending.since.localeCompare(b.pending.since));
  return (
    <details className="bot-research-record" aria-label="复查进度">
      <summary><strong>触发复查后尚无新判断 · {rows.length} 条</strong>{chevron}</summary>
      {rows.map(({ report, n, pending }) => {
        const state = n.control?.state ?? n.owner_state;
        const detail = [
          reasons(pending.reasons),
          state === 'taken_over' ? '已接管' : state === 'paused' ? '已暂停' : null,
          n.tracking_blocked === 'scope' && '授权范围已变化',
        ].filter(Boolean).join(' · ');
        return <div key={n.id} className="bot-message-links research-actions">
          <button type="button" className="bot-text-link secondary" onClick={() => setMissing(!focusStudy(report, n.id, true))}>
            {[n.subject, n.hypothesis].filter(Boolean).join(' · ')}
          </button>
          <span className="bot-muted"><time>{pending.since}</time> 触发{detail && ' · ' + detail}</span>
        </div>;
      })}
      {missing && <p role="alert">找不到关联的判断，请刷新核对。</p>}
    </details>
  );
}

export function BotDiscoveryReport({ entry, controls, feedback, renderReport, chevron }: {
  entry: NativeReview;
  controls: (id: string, control: FollowupState) => ReactNode;
  feedback: (name: string) => ReactNode;
  renderReport: (text: string) => ReactNode;
  chevron: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const name = entry.report.trim().split('\n', 1)[0].replace(/^#+\s*/, '').replace(/\*\*/g, '') || '市场研究';
  const due: NativeReview['due_reviews'] = entry.due_reviews ?? entry.triggered?.map(subject => ({ subject, hypothesis: null }));
  const dates = [...new Set(entry.reused_filings.map(f => f.as_of))];
  return (
    <details id={`bot-study-${entry.id}`} className="bot-research-record" onToggle={e => setExpanded(e.currentTarget.open)}>
      <summary>
        <div>
          <strong className="bot-research-brief">{name}</strong>
          <p className="bot-muted"><time>{entry.day}</time> · 未经核验{entry.live_web && ' · 允许补查实时网页'}</p>
        </div>
        {chevron}
      </summary>
      {entry.notice_window && <p className="bot-muted">
        公告目录截至 {entry.notice_window.cutoff.slice(0, 19).replace('T', ' ')}（北京时间）。
        {entry.notice_window.earlier > 0 && <>其中 {entry.notice_window.earlier} 条公告日期早于当日。</>}
        {entry.notice_window.revised > 0 && <>{entry.notice_window.revised} 条原有记录发生变化，需核对公告原文。</>}
        {entry.notice_window.missing_time > 0 && <>{entry.notice_window.missing_time} 条入库时间无法核实，已排除。</>}
      </p>}
      {entry.suspension_check && entry.suspension_check.unconfirmed > 0 && <p className="bot-muted">
        {entry.suspension_check.status === 'execution_failed' ? '未能取得停复牌资料。' : '部分停复牌行情无法核实。'}
        已排除 {entry.suspension_check.unconfirmed} 只证券的当日价格，相关比较可能不完整。
      </p>}
      {Object.entries(entry.statement_sources ?? {}).map(([period, source]) => {
        if (source.status === 'execution_failed') {
          return <p key={period}>未能取得截至 {period} 的财报数据，本次比较可能不完整。</p>;
        }
        return source.missing_time ? <p key={period} className="bot-muted">
          截至 {period} 的财报中，有 {source.missing_time} 条入库时间无法核实，已排除。
        </p> : null;
      })}
      {entry.comparisons?.map(pair => (
        <details key={pair.benchmark + pair.candidate} className="bot-research-record">
          <summary><strong>{pair.benchmark} 与 {pair.candidate} 的比较依据</strong>{chevron}</summary>
          {pair.relative_label && <p>{pair.relative_label}</p>}
          <p>{pair.mechanism}</p>
          <p>{pair.judgment}</p>
          {pair.downside && <p>额外风险为{pair.downside}</p>}
          {pair.evidence_status === 'unavailable' && <p>无法核对比较双方的原始资料，暂不能判断相对优势。</p>}
          <p>反证条件为{pair.invalidate}</p>
          <Citations entries={pair.citations} />
          {pair.unavailable > 0 ? <p>部分引文与留存资料不符，暂不可用。</p>
            : !pair.citations.length && <p className="bot-muted">这项比较未附公告原文。</p>}
        </details>
      ))}
      {entry.method_updates?.map((update, i) => (
        <div key={i}>
          <strong>{update.day} · 研究方法更正 · 未经核验</strong>
          <p>{update.impact}</p>
          <p>{update.lesson}</p>
          {update.program && entry.method_checks?.[update.program] &&
            <MethodReviews check={entry.method_checks[update.program]} />}
        </div>
      ))}
      {due?.map(t => <div key={JSON.stringify([t.subject, t.hypothesis])}>
        <p>{t.subject} {t.hypothesis} 已达到复查条件
        {!entry.decisions?.some(n => n.subject === t.subject && (n.hypothesis ?? null) === (t.hypothesis ?? null)) && '，尚无新判断'}</p>
        {t.price_response && <PriceChange reaction={t.price_response} />}
        {!!t.missing_members?.length && <p>本次未覆盖 {t.missing_members.join('、')}，请留意样本缺失。</p>}
        {t.member_reactions && <details>
          <summary>查看原样本各自的价格变化</summary>
          {Object.entries(t.member_reactions).map(([code, reaction]) => (
            <div key={code}><strong>{code}</strong><PriceChange reaction={reaction} /></div>
          ))}
        </details>}
        {Object.entries(t.changes ?? {}).map(([code, change]) => (
          <p key={code}>{code} · {[change.notices?.length && `新见 ${change.notices.length} 份公告`,
            change.financials && '财务数据更新'].filter(Boolean).join('、')}</p>
        ))}
      </div>)}
      {entry.decisions?.map(n => (
        <div key={n.id} id={`bot-followup-${n.id}`} tabIndex={-1}>
          <strong>{n.subject} {n.hypothesis} · {n.action === 'correct' ? '研究更正' : n.action === 'close' ? '结束跟踪' : '跟踪判断'}</strong>
          {n.benchmark && <p>比较基准为 {n.benchmark}</p>}
          {n.claim_issue && <p>{n.claim_issue === 'conflict'
            ? '判断中的数字或比较方向与依据不符，请核对原件。'
            : '依据中的期间、数值或口径无法对应，请核对原件。'}</p>}
          <p>{n.finding}</p>
          {(n.members || !!n.evidence?.observations?.length) && <details>
            <summary>{n.members ? `原观察样本 · ${n.members.length} 家` : '查看依据'}</summary>
            {n.members && <p>{n.members.join('、')}</p>}
            {n.evidence?.status === 'observed' && n.evidence.observations?.map(source => (
              <div key={source.key}>
                <p style={{ overflowWrap: 'anywhere' }}>{n.members && source.subject + ' · '}{source.label}</p>
                {source.publications && <AnalystPublications page={source.publications} />}
                {source.excerpt && <details>
                  <summary>查看公告节选{source.page && ' · 第 ' + source.page + ' 页起'}</summary>
                  <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{source.excerpt}</p>
                </details>}
              </div>
            ))}
          </details>}
          <p>反证条件为{n.invalidate}</p>
          {n.parent && !n.links?.some(link => link.day === n.parent) && <p>复查了 {n.parent} 的判断</p>}
          {!!n.links?.length && <DecisionLinks links={n.links} />}
          {n.evidence?.status === 'observed' && n.evidence.indices?.map(line => (
            <p key={line} style={{ overflowWrap: 'anywhere' }}>{line}</p>
          ))}
          {n.source && n.evidence?.status !== 'unavailable' &&
            <p style={{ overflowWrap: 'anywhere' }}>取证记录 · {n.source_name ?? n.source}</p>}
          {n.evidence?.status === 'unavailable' && <p>取证记录与留存资料不符，当前无法核对。</p>}
          {!n.members && n.evidence?.status === 'observed' && !n.evidence.observations?.length && n.evidence.excerpt && <details>
            <summary>查看公告节选 · {n.evidence.as_of}
              {n.evidence.page && ' · 第 ' + n.evidence.page +
                (n.evidence.through && n.evidence.through !== n.evidence.page ? '–' + n.evidence.through : '') + ' 页'}</summary>
            <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{n.evidence.excerpt}</p>
          </details>}
          {!!n.evidence?.citations?.length && <details>
            <summary>对照原文 · {n.evidence.citations.length} 条引文</summary>
            <Citations entries={n.evidence.citations} />
          </details>}
          {n.action !== 'close' && <p>复查条件为{[n.revisit && `观察日达到 ${n.revisit}`,
            n.above && `收盘价不低于 ${n.above}`, n.below && `收盘价不高于 ${n.below}`].filter(Boolean).join('或')}</p>}
          {n.reminder && <p>当日 {n.reminder.until} 前需留意　{n.reminder.delay_cost}</p>}
          {n.pending_review && <p>
            {n.pending_review.since} 已触发复查，尚无新判断。
            {reasons(n.pending_review.reasons) && <>触发原因包括{reasons(n.pending_review.reasons)}。</>}
            {n.pending_review.last !== n.pending_review.since && <>最近一次观察在 {n.pending_review.last}。</>}
          </p>}
          {n.tracking_blocked === 'scope' && <p>
            {n.owner_state === 'taken_over' ? '你已接管。' : n.owner_state === 'paused' ? '你已暂停。' : ''}
            授权范围已变化，原判断已保留，当前不会自动复查。
          </p>}
          {n.control && controls(n.id, n.control)}
          {n.delivery != null
            ? <p>{deliveryText(n.delivery, n.delivery_reason, n.briefing?.at)}</p>
            : (n.action === 'alert' || n.action === 'correct') && <p>暂无投递记录</p>}
        </div>
      ))}
      {entry.consulted_days.length > 0 && <p className="bot-muted">参考了 {entry.consulted_days.join('、')} 的研究</p>}
      {dates.length > 0 && <p className="bot-muted">含 {dates.join('、')} 留存的公告，未重新下载的版本可能已有更新。</p>}
      {expanded && <div className="bot-prose">
        {renderReport(entry.report)}
      </div>}
      {feedback(name)}
    </details>
  );
}
