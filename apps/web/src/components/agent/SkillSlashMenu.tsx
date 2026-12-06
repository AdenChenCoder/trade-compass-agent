import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject } from "react";
import { Sparkles } from "lucide-react";
import { fetchAgentSkillReferences } from "@/lib/agent-api";
import type { AgentSkill } from "@/lib/types";
import { cn } from "@/lib/utils";
import { draftSkillRanges, formatDraftSkill } from "../../../../shared/skill-message";

type Query = { start: number; end: number; raw: string; term: string };

export function useSkillSlashMenu(text: string, input: RefObject<HTMLTextAreaElement | null>, edit: (value: string) => void) {
  const [skills, setSkills] = useState<AgentSkill[]>([]);
  const [query, setQuery] = useState<Query | null>(null);
  const [selected, setSelected] = useState(0);
  const id = useId();
  const menuRef = useRef<HTMLDivElement>(null);
  const dismissAt = useRef<{ text: string; caret: number } | null>(null);
  const restoreAt = useRef<{ text: string; caret: number } | null>(null);
  const composing = useRef(false);

  const searching = query !== null;
  useEffect(() => {
    if (!searching) return;
    let active = true;
    setSkills([]);
    void fetchAgentSkillReferences()
      .then(response => { if (active) setSkills(response.skills ?? []); })
      .catch(() => {});
    return () => { active = false; };
  }, [searching]);

  const ranges = draftSkillRanges(text);
  const filtered = query ? skills.filter(skill =>
    skill.name.toLowerCase().includes(query.term) || (skill.description ?? "").toLowerCase().includes(query.term),
  ) : [];
  const active = Math.min(selected, filtered.length - 1);
  const visible = !!query && text.slice(query.start, query.end) === query.raw && filtered.length > 0;

  useEffect(() => {
    if (visible) menuRef.current?.querySelector("[aria-selected='true']")?.scrollIntoView?.({ block: "nearest" });
  }, [active, visible]);

  useLayoutEffect(() => {
    const next = restoreAt.current;
    restoreAt.current = null;
    if (next?.text === text) input.current?.setSelectionRange(next.caret, next.caret);
  }, [input, text]);

  function search(field: HTMLTextAreaElement) {
    if (composing.current) return;
    const end = field.selectionStart;
    const value = field.value;
    if (dismissAt.current?.text === value && dismissAt.current.caret === end) return;
    dismissAt.current = null;
    const match = end === field.selectionEnd ? /(?:^|[^\w/.:-])\/(skill[ \t]*|[^\s/，。！？；、：,.!?;:()（）]*)$/iu.exec(value.slice(0, end)) : null;
    const start = match ? end - match[1].length - 1 : end;
    const term = match?.[1].toLowerCase().trimEnd();
    const next = term !== undefined && !draftSkillRanges(value).some(range => start < range.end && end > range.start)
      ? { start, end, raw: value.slice(start, end), term: term === "skill" ? "" : term } : null;
    if (query?.start === next?.start && query?.end === next?.end && query?.raw === next?.raw) return;
    setSelected(0);
    setQuery(next);
  }

  function insert(value: string, caret: number) {
    const field = input.current;
    if (!field) return;
    dismissAt.current = { text: value, caret };
    setQuery(null);
    field.focus();
    if (value === text) field.setSelectionRange(caret, caret);
    else {
      restoreAt.current = { text: value, caret };
      edit(value);
    }
  }

  function choose(skill: AgentSkill) {
    const field = input.current;
    if (!field || !query) return;
    const suffix = field.value.slice(query.end);
    const replacement = `${formatDraftSkill(skill.name)}${/^[\s，。！？；、：,.!?;:）)]/u.test(suffix) ? "" : " "}`;
    insert(field.value.slice(0, query.start) + replacement + suffix, query.start + replacement.length);
  }

  function handleKey(event: KeyboardEvent<HTMLTextAreaElement>) {
    const field = event.currentTarget;
    if (!visible) {
      if (field.selectionStart !== field.selectionEnd) return;
      const range = ranges.find(item => (event.key === "Backspace" && field.selectionStart === item.end)
        || (event.key === "Delete" && field.selectionStart === item.start));
      if (range) {
        event.preventDefault();
        insert(text.slice(0, range.start) + text.slice(range.end), range.start);
      }
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      dismissAt.current = { text: field.value, caret: field.selectionStart };
      setQuery(null);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setSelected((active + (event.key === "ArrowDown" ? 1 : filtered.length - 1)) % filtered.length);
    } else if (event.key === "Tab" || event.key === "Enter") {
      event.preventDefault();
      choose(filtered[active]);
    }
  }

  const menu = visible ? (
    <div ref={menuRef} id={id} role="listbox" aria-label="选择技能"
      className="absolute bottom-full left-0 right-0 z-50 mb-1 max-h-64 overflow-y-auto rounded-lg border bg-popover shadow-lg"
      onMouseDown={event => event.preventDefault()}>
      {filtered.map((skill, index) => (
        <button key={skill.name} type="button" role="option" tabIndex={-1}
          id={`${id}-${index}`} aria-selected={index === active}
          className={cn("flex w-full items-center gap-2 px-3 py-2 text-left text-sm", index === active && "bg-accent text-accent-foreground")}
          onMouseEnter={() => setSelected(index)}
          onClick={() => choose(skill)}>
          <Sparkles aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-primary" />
          <span className="font-mono text-xs font-medium">{skill.name}</span>
          {skill.description ? <span className="truncate text-xs text-muted-foreground">{skill.description}</span> : null}
        </button>
      ))}
    </div>
  ) : null;

  return {
    menu, ranges, search,
    inputProps: {
      onKeyDown: handleKey,
      onSelect: (event: React.SyntheticEvent<HTMLTextAreaElement>) => search(event.currentTarget),
      onBlur: () => setQuery(null),
      onCompositionStart: () => { composing.current = true; setQuery(null); },
      onCompositionEnd: (event: React.CompositionEvent<HTMLTextAreaElement>) => {
        composing.current = false;
        search(event.currentTarget);
      },
      "aria-autocomplete": "list" as const,
      "aria-controls": visible ? id : undefined,
      "aria-activedescendant": visible ? `${id}-${active}` : undefined,
    },
  };
}
