import { useRef, useState } from 'react';
import type { Attention, BotRequest, DecisionRecord } from './bot-attention';

const groups = [
  ['standing_decision', '我的决定', '同类事项自动按此处理，不再重复询问。'],
  ['do_not_do', '不做清单', '已排除的方向或条件，不再生成相关提议。'],
] as const;

const categories = new Map([
  ['question', '需澄清的问题'],
  ['order_card', '模拟订单提议'],
  ['responsibility', '长期职责提议'],
  ['rules', '规则提议'],
  ['skill', '技能提议'],
]);

function decisionScope(record: DecisionRecord, origin?: string, responsibility?: string) {
  switch (record.scope_type) {
    case 'symbol':
      return record.scope_value ? `证券 ${record.scope_value}` : '指定证券';
    case 'attention_key':
      return origin ? `与「${origin}」同类的提议` : '同类提议';
    case 'responsibility':
      return responsibility ? `职责「${responsibility}」` : '指定职责';
    case 'action_category':
      return categories.get(record.scope_value ?? '') ?? '指定类别的提议';
    default:
      return '全部 Bot';
  }
}

export function BotDecisions({
  records,
  attentions,
  responsibilities,
  request,
  refresh,
  openAttention,
  buttonClass,
}: {
  records: DecisionRecord[];
  attentions: Attention[];
  responsibilities?: { id: string; spec: { objective: string } }[];
  request: BotRequest;
  refresh: () => void;
  openAttention: (id: string) => void;
  buttonClass: string;
}) {
  const [confirming, setConfirming] = useState<{ record: DecisionRecord; requestId: string } | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [receipts, setReceipts] = useState<Record<string, DecisionRecord>>({});
  const triggers = useRef(new Map<string, HTMLButtonElement>());
  const displayed = records.map(record => {
    const receipt = receipts[record.id];
    return receipt && receipt.revision > record.revision ? receipt : record;
  });

  async function confirm(record: DecisionRecord) {
    if (saving || confirming?.record.id !== record.id || confirming.record.revision !== record.revision) return;
    setError('');
    setSaving(true);
    try {
      const updated = await request<DecisionRecord>(`/decisions/${encodeURIComponent(record.id)}`, 'PATCH', {
        request_id: confirming.requestId,
        expected_revision: record.revision,
        enabled: record.enabled === false,
      });
      setReceipts(previous => ({ ...previous, [updated.id]: updated }));
      setConfirming(null);
      requestAnimationFrame(() => triggers.current.get(record.id)?.focus());
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '无法保存决定，请重试。');
    } finally {
      refresh();
      setSaving(false);
    }
  }

  return (
    <div className="bot-decisions-stack">
      {groups.map(([kind, title, subtitle]) => {
        const group = displayed.filter(record => record.kind === kind);
        return (
          <section className="bot-decision-group" key={kind} aria-label={title} data-kind={kind}>
            <div className="bot-decision-heading">
              <div>
                <h3>{title}</h3>
                <p className="bot-decision-subtitle">{subtitle}</p>
              </div>
              <span className="bot-pill-count">{group.length}</span>
            </div>
            {group.length ? (
              <ul className="bot-decision-list">
                {group.map(record => {
                  const isEnabled = record.enabled !== false;
                  const origin = record.origin_attention_id ? attentions.find(card => card.id === record.origin_attention_id) : undefined;
                  const responsibility =
                    record.scope_type === 'responsibility'
                      ? responsibilities?.find(item => item.id === record.scope_value)?.spec.objective
                      : undefined;
                  const reviewing = confirming?.record.id === record.id;
                  const stale = reviewing && confirming.record.revision !== record.revision;
                  return (
                    <li key={record.id} className="bot-decision-card" data-enabled={isEnabled ? 'true' : 'false'}>
                      <div className="bot-decision-row">
                        <p className="bot-decision-quote">{record.user_quote}</p>
                        <span className="bot-decision-state" data-enabled={isEnabled ? 'true' : 'false'}>
                          {isEnabled ? '生效中' : '已暂停'}
                        </span>
                      </div>
                      <div className="bot-decision-row bot-decision-meta">
                        <span className="bot-decision-scope">{decisionScope(record, origin?.title, responsibility)}</span>
                        <div className="bot-decision-actions">
                          {origin ? (
                            <button className={buttonClass} type="button" onClick={() => openAttention(origin.id)}>
                              查看原确认卡
                            </button>
                          ) : null}
                          <button
                            className={buttonClass}
                            type="button"
                            disabled={saving}
                            aria-expanded={reviewing}
                            ref={node => {
                              if (node) triggers.current.set(record.id, node);
                              else triggers.current.delete(record.id);
                            }}
                            onClick={() => {
                              setError('');
                              setConfirming(reviewing ? null : { record, requestId: crypto.randomUUID() });
                            }}
                          >
                            {isEnabled ? '暂停决定' : '恢复决定'}
                          </button>
                        </div>
                      </div>
                      {reviewing ? (
                        <div className="bot-decision-confirm" aria-busy={saving}>
                          {stale || error ? (
                            <p role="alert" className="bot-inline-alert">
                              {stale ? '这条决定已有更新，请核对当前状态。' : error}
                            </p>
                          ) : null}
                          {!stale ? (
                            <p>
                              {confirming.record.enabled === false
                                ? '恢复后，将按这条决定判断同类提议是否需要你确认。'
                                : '暂停后，后续同类提议可能再次需要你确认。'}
                            </p>
                          ) : null}
                          <div className="bot-decision-actions">
                            <button
                              className="bot-btn-primary"
                              type="button"
                              disabled={saving || stale}
                              onClick={() => void confirm(record)}
                            >
                              {saving ? '正在保存…' : confirming.record.enabled === false ? '确认恢复' : '确认暂停'}
                            </button>
                            <button
                              className={buttonClass}
                              type="button"
                              disabled={saving}
                              onClick={() => {
                                setConfirming(null);
                                triggers.current.get(record.id)?.focus();
                              }}
                            >
                              取消
                            </button>
                          </div>
                        </div>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className="bot-decision-empty">暂无记录</p>
            )}
          </section>
        );
      })}
    </div>
  );
}
