import {
  useCallback, useEffect, useId, useLayoutEffect, useRef, useState,
  type ComponentProps, type FocusEvent, type KeyboardEvent, type RefObject,
} from 'react';
import { ComposerHighlights } from './ComposerHighlights';
import { botMentionText, specialistDraftKey, type BotSpecialist, type BotMention } from './bot-specialist';

type Seat = {
  id: string;
  spec: { name: string; instructions: string };
  lifecycle: string;
  is_primary?: boolean;
};

type Query = { start: number; end: number; value: string };
type DraftMention = BotSpecialist & { start?: number };

function mentionRange(text: string, mention?: DraftMention) {
  if (mention?.start === undefined) return null;
  const label = botMentionText(mention);
  return text.startsWith(label, mention.start) ? {
    start: mention.start, end: mention.start + label.length,
  } : null;
}

function editRange(before: string, after: string, caret: number) {
  // Anchor repeated text to the native caret where the unchanged suffix agrees.
  let oldEnd = before.length;
  let newEnd = after.length;
  while (oldEnd > 0 && newEnd > caret && before[oldEnd - 1] === after[newEnd - 1]) {
    oldEnd--;
    newEnd--;
  }
  let start = 0;
  while (start < oldEnd && start < newEnd && before[start] === after[start]) start++;
  return { start, oldEnd, newEnd };
}

export function useBotSpecialistPicker({
  textKey, text, editText, seats, enabled, input, onSaveError,
}: {
  textKey: string;
  text: string;
  editText: (text: string) => void;
  seats: Seat[];
  enabled: boolean;
  input: RefObject<HTMLTextAreaElement | null>;
  onSaveError: () => void;
}) {
  const key = specialistDraftKey(textKey);
  const listId = useId();
  const anchor = useRef<HTMLDivElement>(null);
  const popover = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const [mentions, setMentions] = useState<DraftMention[]>(() => {
    try {
      const stored = JSON.parse(localStorage.getItem(key) ?? 'null');
      return (Array.isArray(stored) ? stored : [stored]).filter(item =>
        typeof item?.id === 'string' && typeof item?.name === 'string' &&
        (item.start === undefined || (Number.isSafeInteger(item.start) && item.start >= 0 && mentionRange(text, item))));
    } catch {
      return [];
    }
  });
  const saveMentions = useCallback((next: DraftMention[]) => {
    try {
      if (next.length) localStorage.setItem(key, JSON.stringify(next));
      else localStorage.removeItem(key);
    } catch {
      onSaveError();
      return false;
    }
    setMentions(next);
    return true;
  }, [key, onSaveError]);
  const setSpecialist = useCallback((specialist?: DraftMention) => {
    const current = mentions.filter(item => item.id === specialist?.id);
    const next = current.length ? current : specialist ? [specialist] : [];
    if (!saveMentions(next)) setMentions(next);
  }, [mentions, saveMentions]);
  const [query, setQuery] = useState<Query | 'toolbar' | null>(null);
  const dismissedAt = useRef<{ text: string; caret: number } | null>(null);
  const composing = useRef(false);
  const nextCaret = useRef<{ text: string; offset: number } | null>(null);
  const [focused, setFocused] = useState(0);
  const [previewId, setPreviewId] = useState<string | null>(null);
  const activeSeats = seats.filter(seat => !seat.is_primary && seat.lifecycle === 'active');
  const available = enabled && activeSeats.length > 0;
  const visible = available ? query : null;
  const term = visible && visible !== 'toolbar' ? visible.value : '';
  const options = visible ? activeSeats.filter(seat => seat.spec.name.toLocaleLowerCase().includes(term)) : [];
  const active = Math.min(focused, options.length - 1);
  const open = visible !== null;
  const preview = options.find(seat => seat.id === previewId);
  const previewText = preview?.spec.instructions.trim();
  const descriptionId = `${listId}-details`;

  useEffect(() => {
    if (!open) return;
    function closeOutside(event: PointerEvent) {
      const target = event.target;
      if (target instanceof Node && !anchor.current?.contains(target) && !triggerRef.current?.contains(target)) {
        setQuery(null);
        setPreviewId(null);
      }
    }
    document.addEventListener('pointerdown', closeOutside);
    return () => document.removeEventListener('pointerdown', closeOutside);
  }, [open]);

  useLayoutEffect(() => {
    const field = anchor.current;
    if (!open || !field) return;
    const viewport = window.visualViewport;
    const measure = () => {
      const top = Math.max(0, viewport?.offsetTop ?? 0);
      field.style.setProperty('--bot-specialist-room', `${Math.max(52, field.getBoundingClientRect().top - top - 20)}px`);
      const menu = popover.current;
      if (menu) {
        const right = viewport ? viewport.offsetLeft + viewport.width : window.innerWidth;
        const bounds = menu.getBoundingClientRect();
        const side = right - bounds.right >= 274 ? 'right' : 'above';
        menu.dataset.detailsSide = side;
        menu.style.setProperty('--bot-specialist-details-room', `${Math.max(52, bounds.top - top - 16)}px`);
        const row = menu.querySelector('[data-details-current="true"]');
        const details = menu.querySelector('.bot-specialist-description');
        if (side === 'right' && row && details) {
          const alignedTop = Math.min(row.getBoundingClientRect().top, bounds.bottom - details.clientHeight);
          menu.style.setProperty('--bot-specialist-details-offset', `${Math.max(top + 8, alignedTop) - bounds.top}px`);
        }
      }
    };
    measure();
    const fieldObserver = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    fieldObserver?.observe(field);
    viewport?.addEventListener('resize', measure);
    viewport?.addEventListener('scroll', measure);
    window.addEventListener('resize', measure);
    return () => {
      fieldObserver?.disconnect();
      viewport?.removeEventListener('resize', measure);
      viewport?.removeEventListener('scroll', measure);
      window.removeEventListener('resize', measure);
    };
  }, [open, previewId]);

  const ranges = mentions.flatMap(mention => {
    const range = mentionRange(text, mention);
    return range ? [{ ...range, mention }] : [];
  }).sort((a, b) => a.start - b.start);


  useLayoutEffect(() => {
    // Older drafts may have a selected Bot without a stored caret position.
    const legacy = mentions.find(item => item.start === undefined);
    if (!enabled || !legacy) return;
    const existing = text.indexOf(botMentionText(legacy));
    if (existing >= 0) {
      saveMentions([{ ...legacy, start: existing }]);
    } else if (saveMentions([{ ...legacy, start: 0 }])) {
      editText(botMentionText(legacy) + ' ' + text);
    }
  }, [editText, enabled, mentions, saveMentions, text]);

  function remap(value: string, start: number, oldEnd: number, newEnd: number) {
    return ranges.flatMap(range => {
      if (start >= range.end) return [range.mention];
      if (oldEnd > range.start) return [];
      const moved = range.start + newEnd - oldEnd;
      return value.startsWith(botMentionText(range.mention), moved) ? [{ ...range.mention, start: moved }] : [];
    });
  }

  function change(target: HTMLTextAreaElement) {
    const value = target.value;
    if (ranges.length && value !== text) {
      const { start, oldEnd, newEnd } = editRange(text, value, target.selectionStart);
      const next = remap(value, start, oldEnd, newEnd);
      if (next.length !== ranges.length || next.some((item, index) => item.start !== ranges[index].start)) {
        if (!saveMentions(next)) setMentions(next);
      }
    }
    editText(value);
  }

  function search(target: HTMLTextAreaElement) {
    if (!available || composing.current) return;
    const caret = target.selectionStart;
    if (dismissedAt.current?.text === target.value && dismissedAt.current.caret === caret) return;
    dismissedAt.current = null;
    const match = caret === target.selectionEnd && caret <= target.value.length
      ? /(?:^|[^a-zA-Z0-9_.+%\-])[@＠]([^\s@＠，。！？、：:；;,.!?()（）]*)$/u.exec(target.value.slice(0, caret))
      : null;
    const start = match ? caret - match[1].length - 1 : caret;
    const insideMention = ranges.some(range => start < range.end && caret > range.start);
    const next = match && !insideMention ? { start, end: caret, value: match[1].toLocaleLowerCase() } : null;
    const last = query === 'toolbar' ? null : query;
    if (query !== 'toolbar' && last?.start === next?.start && last?.end === next?.end && last?.value === next?.value) return;
    setPreviewId(null);
    setQuery(next);
    setFocused(0);
  }

  useLayoutEffect(() => {
    const caret = nextCaret.current;
    nextCaret.current = null;
    if (caret?.text === text) input.current?.setSelectionRange(caret.offset, caret.offset);
  }, [input, text]);

  function insertText(element: HTMLTextAreaElement, value: string, caret: number) {
    dismissedAt.current = { text: value, caret };
    setQuery(null);
    setPreviewId(null);
    element.focus();
    if (value === text) {
      element.setSelectionRange(caret, caret);
    } else {
      nextCaret.current = { text: value, offset: caret };
      editText(value);
    }
  }

  function pick(seat: Seat) {
    const element = input.current;
    if (!element || !visible) return;
    const start = visible === 'toolbar' ? element.selectionStart : visible.start;
    const end = visible === 'toolbar' ? element.selectionEnd : visible.end;
    const value = element.value;
    const specialist = { id: seat.id, name: seat.spec.name, start };
    const tail = value.slice(end);
    const label = botMentionText(specialist) + (/^[\s，。！？、：:；;,.!?）)]/u.test(tail) ? '' : ' ');
    const caret = start + label.length;
    const next = value.slice(0, start) + label + tail;
    if (element.maxLength >= 0 && next.length > element.maxLength) return;
    if (saveMentions([...remap(next, start, end, caret), specialist])) insertText(element, next, caret);

  }

  function dismiss() {
    const element = input.current;
    if (element) dismissedAt.current = { text: element.value, caret: element.selectionStart };
    setQuery(null);
    setPreviewId(null);
  }

  function blur(event: FocusEvent) {
    const next = event.relatedTarget;
    if (next instanceof Node && (anchor.current?.contains(next) || triggerRef.current?.contains(next))) return;
    setQuery(null);
    setPreviewId(null);
  }

  function onKeyDown(event: KeyboardEvent<HTMLTextAreaElement | HTMLButtonElement>) {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (!open) {
      const element = input.current;
      if (!element || event.currentTarget !== element || element.selectionStart !== element.selectionEnd) return;
      const range = ranges.find(item => (event.key === 'Backspace' && element.selectionStart === item.end)
        || (event.key === 'Delete' && element.selectionStart === item.start));
      if (range) {
        event.preventDefault();
        const next = text.slice(0, range.start) + text.slice(range.end);
        const remaining = remap(next, range.start, range.end, range.start);
        if (!saveMentions(remaining)) setMentions(remaining);
        insertText(element, next, range.start);
      }
      return;
    }
    if (event.key === 'Escape') {
      event.preventDefault();
      dismiss();
    } else if (event.key === 'Tab') {
      dismiss();
    } else if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && options.length) {
      event.preventDefault();
      const next = (active + (event.key === 'ArrowDown' ? 1 : options.length - 1)) % options.length;
      setFocused(next);
      setPreviewId(options[next].id);
      document.getElementById(`${listId}-${next}`)?.scrollIntoView?.({ block: 'nearest' });
    } else if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      if (options[active]) pick(options[active]);
    }
  }

  const menu = open ? (
    <div ref={popover} className="bot-specialist-popover"
      onMouseDown={event => event.preventDefault()}
      onPointerLeave={event => { if (event.pointerType === 'mouse') setPreviewId(null); }}>
      <div className="bot-specialist-menu">
        <div className="bot-specialist-options" role="listbox" id={listId} aria-label="选择 Bot">
          {options.map((seat, i) => {
            const namesakes = activeSeats.filter(other => other.spec.name === seat.spec.name);
            const seatLabel = namesakes.length > 1 ? `席位 ${namesakes.indexOf(seat) + 1}` : null;
            return <button type="button" role="option" key={seat.id} id={`${listId}-${i}`} tabIndex={-1}
              aria-selected={active === i}
              data-details-current={preview?.id === seat.id || undefined}
              aria-describedby={preview?.id === seat.id && previewText ? descriptionId : undefined}
              onPointerEnter={event => { if (event.pointerType === 'mouse' || event.pointerType === 'pen') setPreviewId(seat.id); }}
              onClick={() => pick(seat)}>
              <span className="bot-specialist-avatar" aria-hidden="true">{Array.from(seat.spec.name.trim())[0]}</span>
              <span className="bot-specialist-option-copy">
                <strong>{seat.spec.name}</strong>
                {seatLabel ? <small>{seatLabel}</small> : null}
              </span>
              <span className="bot-specialist-type">Bot</span>
            </button>;
          })}
        </div>
        {!options.length ? <p role="status">没有匹配的 Bot</p> : null}
      </div>
      {preview && previewText ? (
        <aside className="bot-specialist-description" aria-label={`${preview.spec.name}介绍`}>
          <strong>{preview.spec.name}</strong>
          <p id={descriptionId}>{previewText}</p>
        </aside>
      ) : null}
    </div>
  ) : null;

  const trigger = available ? (
    <button type="button" className="bot-specialist-trigger" ref={triggerRef}
      aria-label="提及 Bot" aria-haspopup="listbox" aria-expanded={open}
      aria-controls={open ? listId : undefined} title="提及 Bot"
      onKeyDown={onKeyDown} onBlur={blur}
      onClick={() => {
        if (open) dismiss();
        else {
          setFocused(0);
          setPreviewId(null);
          setQuery('toolbar');
        }
      }}>
      <span aria-hidden="true">@</span>
    </button>
  ) : null;

  return {
    submittedMentions: ranges.length ? ranges.map(({ start, mention }): BotMention => ({
      id: mention.id, start: Array.from(text.slice(0, start)).length,
    })) : undefined,
    ranges,
    hasMessage: Boolean(text.trim()),
    setSpecialist, change, search, anchor, menu, trigger,
    inputProps: {
      'aria-autocomplete': available ? 'list' as const : undefined,
      'aria-controls': open ? listId : undefined,
      'aria-activedescendant': open && active >= 0 ? `${listId}-${active}` : undefined,
      onSelect: (event: React.SyntheticEvent<HTMLTextAreaElement>) => search(event.currentTarget),
      onBlur: blur,
      onCompositionStart: () => { composing.current = true; setQuery(null); setPreviewId(null); },
      onCompositionEnd: (event: React.CompositionEvent<HTMLTextAreaElement>) => {
        composing.current = false;
        search(event.currentTarget);
      },
      onKeyDown,
    },
  };
}

export function BotMentionHighlights(props: Omit<ComponentProps<typeof ComposerHighlights>, 'className'>) {
  return <ComposerHighlights {...props} className="bot-mention-highlights" />;
}

export function BotSpecialistLabel({ specialist, remove }: { specialist: BotSpecialist; remove?: () => void }) {
  return <span className="bot-specialist-label">
    <span className="bot-specialist-label-name" title={specialist.name}>@{specialist.name}</span>
    {remove ? <button type="button" onClick={remove} aria-label={`移除 Bot ${specialist.name}`}><span aria-hidden="true">×</span></button> : null}
  </span>;
}
