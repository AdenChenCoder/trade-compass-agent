import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Button } from '@/components/ui/button';
import { botApi, BotApiError } from '@/lib/bot-api';

type Targets = {
  bot_revision: number;
  settings_revision: number;
  work: { id: string; title: string; revision: number }[];
};

export function DiscoveryWork({ botId, study, revision }: { botId: string; study: string; revision: number }) {
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [objective, setObjective] = useState('');
  const [selected, setSelected] = useState('');
  const [follow, setFollow] = useState(false);
  const path = '/' + botId + '/discovery/work';
  const targets = useQuery({
    queryKey: ['bots', botId, 'research-destinations', study], enabled: open, gcTime: 0, retry: false,
    queryFn: ({ signal }) => botApi<Targets>(path, 'GET', undefined, signal),
  });
  const assign = useMutation({
    mutationFn: (request: object) => botApi<{ created: boolean }>(path, 'POST', request),
    retry: false,
    onSuccess: () => {
      setOpen(false);
      setObjective('');
      setSelected('');
      setFollow(false);
      return client.invalidateQueries({ queryKey: ['bots', botId] });
    },
  });
  const work = targets.data?.work.find(w => w.id + '/' + w.revision === selected);
  const uncertain = assign.isError && !(assign.error instanceof BotApiError && assign.error.status < 500);
  if (!open) return <>
    <Button size="sm" variant="ghost" onClick={() => { assign.reset(); setOpen(true); }}>交给 Bot 复核</Button>
    {assign.isSuccess && <p role="status">{assign.data.created ? '复核已排队，可在工作中查看。' : '已附入原工作，待下次执行时核对。'}</p>}
  </>;
  return <div className="bot-assignment">
    {targets.isPending ? <p role="status">正在读取可关联的工作…</p>
      : targets.isError ? <p role="alert">无法读取工作。<Button size="sm" variant="ghost" onClick={() => void targets.refetch()}>重试</Button></p>
      : <fieldset disabled={assign.isPending || uncertain}>
        <legend>复核这条判断</legend>
        {targets.data.work.length > 0 && <label>交给哪项工作
          <select value={selected} onChange={e => setSelected(e.target.value)}>
            <option value="">新建只读研究</option>
            {targets.data.work.map(w => <option key={w.id} value={w.id + '/' + w.revision}>{w.title}</option>)}
          </select>
        </label>}
        {selected ? (work ? <p>保留原目标，下次执行时带入这条资料。不会立即重启工作。</p>
          : <p role="alert">原工作已变化，请重新选择。</p>) :
          <label>希望 Bot 核对什么
            <textarea value={objective} maxLength={50000} rows={3} onChange={e => setObjective(e.target.value)} />
          </label>}
        <p className="bot-muted">所选判断和留存依据将作为待核实资料交给这位 Bot。{!selected && '开始研究会使用模型额度，结果只回到主对话。'}</p>
        <label className="bot-attach-follow"><input type="checkbox" checked={follow} onChange={e => setFollow(e.target.checked)} />
          本工作后续执行时，附入同一判断的新证据</label>
        <Button size="sm" disabled={(selected ? !work : !objective.trim()) || targets.isFetching}
          onClick={() => assign.mutate({
            request_id: crypto.randomUUID(), study_id: study, expected_revision: revision,
            bot_revision: targets.data.bot_revision, settings_revision: targets.data.settings_revision,
            follow_updates: follow, ...(work ? { work_id: work.id, expected_work_revision: work.revision } : { objective }),
          })}>
          {assign.isPending ? '提交中…' : selected ? '确认附入' : '开始只读研究'}
        </Button>
      </fieldset>}
    {assign.isError && <p role="alert">{uncertain ? '无法确认是否交办，请先到工作中核对。'
      : (assign.error as BotApiError).message}
      {uncertain && assign.variables && <Button size="sm" variant="ghost"
        onClick={() => assign.mutate(assign.variables)}>用原请求重试</Button>}</p>}
    <Button disabled={assign.isPending} size="sm" variant="ghost" onClick={() => setOpen(false)}>
      {uncertain ? '关闭' : '取消交办'}</Button>
  </div>;
}
