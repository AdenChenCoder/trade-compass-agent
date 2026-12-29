import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ChevronRight, Radar } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { botApi, BotApiError } from '@/lib/bot-api';

type Options = {
  enabled: boolean; local_updates: boolean; notify: boolean; brief_at?: string | null; live_web: boolean; independent_review: boolean;
  account_id: string | null; share_position_symbols: boolean;
};
type Settings = {
  revision: number; bot_revision: number; options: Options; stage: string; day: string | null; start: string | null;
  runtime: { stage: string; next_day?: string; retry_at?: number };
  blocked: 'model' | 'permission' | 'external' | 'web' | 'unavailable' | null; retry_at?: string | null;
  can_read_positions: boolean; can_use_web: boolean; notifications_enabled: boolean; holdings_current: boolean;
  gaps: { start: string; through: string; resumed: string }[]; last_ended?: string | null;
  unreviewed?: string[];
  recovery?: { observation: string; day: string; cause: string; saved: number; can_resume: boolean } | null;
};
type Accounts = { ledger: string; accounts: { id: string; name: string }[] };
type Draft = { settings: Settings; options: Options; compare: boolean; confirmed: boolean; ledger?: string };

function description(s: Settings) {
  if (s.blocked === 'external' || s.runtime.stage === 'external') return '已绑定独立研究计划，请在原入口管理。';
  if (s.blocked === 'unavailable') return s.options.enabled
    ? '研究记录暂不可读，可关闭研究并核对本地数据。' : '研究已关闭，原记录暂不可读。';
  if (s.blocked === 'model') return '请先为 Bot 配置 Codex。';
  if (s.blocked === 'permission') return '需开启主动跟进，并允许行情、量化研究和公告取证。';
  if (s.blocked === 'web') return '网页研究权限已关闭，请调整研究范围。';
  if (!s.options.enabled) return '未开启 · 交易日收盘后寻找市场机会';
  if (s.runtime.stage === 'offline') return '已开启，后台服务未运行。';
  if (s.runtime.stage === 'blocked') return '研究未能继续，请核对数据与权限后重新保存。';
  if (s.stage === 'paused') return '已暂停，可在研究记录中恢复。';
  if (s.stage === 'incomplete') return '上次研究中断，等待你处理。';
  if (s.retry_at) return '模型服务暂不可用，恢复后继续。';
  if (s.runtime.stage === 'cooldown') return '取数暂未成功，稍后重试。';
  if (s.stage === 'running') return '正在研究 ' + s.day + ' 的市场变化';
  if (s.stage === 'pending') return '等待研究 ' + s.day + ' 的市场变化';
  if (s.options.account_id && !s.holdings_current) return '仅研究市场 · 持仓需重新授权';
  return '已开启' + (s.runtime.next_day || !s.day && s.start ? ' · 下次观察 ' + (s.runtime.next_day ?? s.start) : '');
}

export function useDailySettings(botId: string) {
  return useQuery({
    queryKey: ['bots', botId, 'daily'],
    queryFn: ({ signal }) => botApi<Settings>('/' + botId + '/discovery/settings', 'GET', undefined, signal),
    retry: false, refetchInterval: 30000,
  });
}

export function DailyResearch({ botId, onView }: { botId: string; onView?: () => void }) {
  const client = useQueryClient();
  const path = '/' + botId + '/discovery/';
  const [draft, setDraft] = useState<Draft>();
  const [notice, setNotice] = useState('');
  const [endingId, setEnding] = useState<string>();
  const query = useDailySettings(botId);
  const accounts = useQuery({
    queryKey: ['bots', botId, 'research-accounts'],
    queryFn: async ({ signal }) => {
      const catalog = await botApi<Accounts>(path + 'accounts', 'GET', undefined, signal);
      if (!Array.isArray(catalog?.accounts) || !catalog.ledger) throw new Error('无法核对模拟账户。');
      return catalog;
    },
    enabled: !!draft?.compare && draft.settings.can_read_positions,
    gcTime: 0, retry: false,
  });
  const update = useMutation({
    mutationFn: ({ route, body }: { route: string; body: object; success: string }) =>
      botApi(path + route, 'POST', { ...body, request_id: crypto.randomUUID() }),
    retry: false,
    onSuccess: (_, v) => {
      setDraft(undefined);
      setEnding(undefined);
      setNotice(v.success);
    },
    onSettled: (_, error) => client.invalidateQueries({
      queryKey: ['bots', botId],
      predicate: query => !!error || query.queryKey[2] !== 'research-accounts',
    }),
  });
  const s = query.data;
  if (!s?.runtime || !s.options || !Array.isArray(s.gaps)) return query.isPending ? <p role="status" className="bot-muted">正在读取研究设置…</p> :
    <p role="alert">研究设置读取失败。<Button size="sm" variant="ghost" onClick={() => void query.refetch()}>重试</Button></p>;
  const disabled = query.isError || update.isPending;
  const outside = s.blocked === 'external' || s.runtime.stage === 'external';
  const stale = draft && (draft.settings.revision !== s.revision || draft.settings.bot_revision !== s.bot_revision);
  const recovery = s.recovery;
  const ending = !!recovery && endingId === recovery.observation;
  function edit() {
    if (!s) return;
    setNotice('');
    setEnding(undefined);
    update.reset();
    setDraft({ settings: s, options: { ...s.options, enabled: true }, compare: !!s.options.account_id, confirmed: false });
  }
  function recover(action: 'resume' | 'end') {
    if (!s || !recovery) return;
    update.mutate({ route: 'recovery', body: { action, observation: recovery.observation, expected_revision: s.revision },
      success: action === 'resume' ? '已提交继续研究请求。' : '已保留中断记录，下个观察日继续。' });
  }
  function set(options: Partial<Options>, fields: Partial<Draft> = {}) {
    if (draft) setDraft({ ...draft, ...fields, options: { ...draft.options, ...options } });
  }
  const eligible = accounts.data?.accounts.some(a => a.id === draft?.options.account_id);
  const consent = draft?.confirmed && eligible && accounts.data?.ledger === draft.ledger && !accounts.isError && !accounts.isFetching;
  return <section className="bot-daily bot-settings-group" aria-label="日常研究">
    <div className="bot-settings-row">
      <span className="bot-settings-row-icon" aria-hidden="true"><Radar size={16} /></span>
      <div className="bot-settings-row-copy"><strong>日常研究</strong><small>{description(s)}</small></div>
      {!outside && !draft && <Button size="sm" variant="outline" disabled={disabled} onClick={edit}>
        {s.options.enabled ? '调整' : '设置'}<ChevronRight size={13} aria-hidden="true" /></Button>}
    </div>
    {query.isError && <p role="alert">无法刷新，当前为上次读取的设置。<Button size="sm" variant="ghost" onClick={() => void query.refetch()}>重试</Button></p>}
    {!draft && recovery && <div className="bot-daily-recovery">
      <p>{recovery.day} 的研究{recovery.cause === 'uncertain' ? '结果尚未确认' : recovery.cause === 'incomplete' ? '未形成完整结论'
        : recovery.cause === 'model_limited' ? '因模型限流中断' : '执行失败'}，已保存 {recovery.saved} 条进度。</p>
      {!recovery.can_resume && <p>没有与当前研究范围和资料相符的进度，暂时无法继续。</p>}
      {ending ? <p>结束后不会补做这次研究，原记录保留。</p> : null}
      <div className="bot-actions">
        {recovery.can_resume && !ending && <Button size="sm" variant="outline" disabled={disabled} onClick={() => recover('resume')}>从已存进度继续</Button>}
        <Button size="sm" variant="outline" disabled={disabled} onClick={() => ending ? recover('end') : setEnding(recovery.observation)}>{ending ? '确认结束' : '结束这次研究'}</Button>
        {ending && <Button size="sm" variant="ghost" disabled={disabled} onClick={() => setEnding(undefined)}>取消</Button>}
      </div>
    </div>}
    {!draft && !!s.unreviewed?.length && <details><summary>有 {s.unreviewed.length} 天已采集但未研究</summary>
      <p>{s.unreviewed.join('、')} 排队期间已到下一观察日，未补跑。</p>
    </details>}
    {!draft && !!s.gaps.length && <details><summary>有 {s.gaps.length} 段观察缺失</summary>
      {s.gaps.map(g => <p key={g.start}>{g.start}{g.start !== g.through ? ' 至 ' + g.through : ''} 未研究</p>)}
    </details>}
    {!draft && s.last_ended && s.day === s.last_ended && <p>{s.last_ended} 的研究已由你结束，未形成完整结论。</p>}
    {!draft && onView && <Button size="sm" variant="ghost" onClick={onView}>查看研究与跟踪</Button>}
    {draft && <fieldset disabled={disabled} className="bot-daily-options">
      <legend>研究范围与提醒</legend>
      <p>交易日北京时间 19:00 后研究行情、财务与公告。电脑需保持服务运行，研究会使用 Codex 额度。</p>
      <label><input type="checkbox" checked={draft.options.local_updates} onChange={e => set({ local_updates: e.target.checked, notify: e.target.checked && draft.options.notify,
        brief_at: e.target.checked ? draft.options.brief_at : null })} />将重要发现和更正写入主对话</label>
      {draft.options.local_updates && <label><input type="checkbox" checked={draft.options.notify} disabled={!s.notifications_enabled && !draft.options.notify} onChange={e => set({ notify: e.target.checked, brief_at: null })} />同时写入本机提醒{!s.notifications_enabled && '（工作台提醒已关闭）'}</label>}
      {draft.options.notify && <div className="bot-daily-brief">
        <label>合并提醒时间（北京时间）
          <input type="time" min="19:00" max="23:59" value={draft.options.brief_at ?? ''}
            onChange={e => set({ brief_at: e.target.value || null })} />
        </label>
        {draft.options.brief_at && <Button size="sm" variant="ghost" onClick={() => set({ brief_at: null })}>清除时间</Button>}
        {draft.options.brief_at && draft.options.brief_at < '19:00' && <p role="alert">请选择 19:00 至 23:59。</p>}
        <p className="bot-muted">留空或研究结束时已过设定时间，完成后合并提醒。若等待会错过有依据的当日期限，可提前提醒。</p>
      </div>}
      <label><input type="checkbox" checked={draft.options.live_web} disabled={!s.can_use_web && !draft.options.live_web} onChange={e => set({ live_web: e.target.checked })} />允许补查公开网页{!s.can_use_web && '（需网页研究权限）'}</label>
      <label><input type="checkbox" checked={draft.options.independent_review} onChange={e => set({ independent_review: e.target.checked })} />需要时另做独立调查，会增加模型用量</label>
      <label><input type="checkbox" checked={draft.compare} disabled={!s.can_read_positions && !draft.compare}
        onChange={e => set({ account_id: null, share_position_symbols: false }, { compare: e.target.checked, confirmed: false, ledger: undefined })} />
        比较模拟持仓与同方向机会{!s.can_read_positions && '（需只读持仓权限）'}</label>
      {draft.compare && s.can_read_positions && <div className="bot-daily-account">
        {accounts.isPending ? <p role="status">正在读取模拟账户…</p> : accounts.isError ? <p role="alert">无法读取模拟账户。<Button size="sm" variant="ghost" onClick={() => void accounts.refetch()}>重试</Button></p>
          : !accounts.data.accounts.length ? <p>暂无可用模拟账户。</p> : <>
            <select aria-label="用于比较的模拟账户" value={eligible ? draft.options.account_id! : ''} onChange={e => set({ account_id: e.target.value || null }, { confirmed: false, ledger: undefined })}>
              <option value="">选择模拟账户</option>
              {accounts.data.accounts.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
            </select>
            {!s.holdings_current && <p>原账本已变化，持仓比较暂停。请核对后重新授权。</p>}
            <label><input type="checkbox" checked={!!consent} disabled={!eligible || accounts.isFetching}
              onChange={e => set({}, { confirmed: e.target.checked, ledger: accounts.data.ledger })} />
              同意将匹配的持仓代码交给 Codex，代码可能保留在研究记录中。</label>
            <p>仅本机读取账户，不提交数量、成本或流水。账本变动后需重新确认。</p>
          </>}
      </div>}
      {s.stage === 'running' && <p>保存或关闭将中断当前研究，已存进度保留。</p>}
      {stale && <p role="alert">设置或权限已变化。<Button size="sm" variant="ghost" onClick={edit}>载入最新设置</Button></p>}
      <div className="bot-actions">
        <Button size="sm" disabled={!!stale || !!s.blocked && s.blocked !== 'web' || (draft.compare && !consent) || (draft.options.live_web && !s.can_use_web) || (draft.options.notify && (!s.notifications_enabled || !!draft.options.brief_at && draft.options.brief_at < '19:00'))}
          onClick={() => update.mutate({ route: 'settings', success: '日常研究设置已保存。', body: {
            expected_revision: s.revision, bot_revision: s.bot_revision, options: { ...draft.options, share_position_symbols: draft.compare,
              ledger: draft.compare ? draft.ledger : null, account_id: draft.compare ? draft.options.account_id : null },
          } })}>{s.options.enabled ? '保存范围' : '开启日常研究'}</Button>
        <Button size="sm" variant="ghost" onClick={() => { setDraft(undefined); update.reset(); }}>取消</Button>
        {s.options.enabled && <Button size="sm" variant="outline" className="bot-action-end" disabled={!!stale} onClick={() => update.mutate({
          route: 'settings', success: '日常研究已关闭，历史记录保留。', body: {
            expected_revision: s.revision, bot_revision: s.bot_revision, options: { enabled: false },
          },
        })}>关闭研究</Button>}
      </div>
    </fieldset>}
    {update.isPending && <p role="status">正在更新…</p>}
    {notice && !update.isPending && <p role="status">{notice}</p>}
    {update.isError && <p role="alert">{update.error instanceof BotApiError ? update.error.message : '无法确认是否保存，请刷新核对。'}</p>}
  </section>;
}
