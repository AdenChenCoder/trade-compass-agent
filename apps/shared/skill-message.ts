export function readSkillMessage(content: string) {
  const wrapped = /^\[请使用 ([\w-]+) 技能\] ([\s\S]+)$/.exec(content);
  if (wrapped) return { skill: wrapped[1], text: wrapped[2] };
  const skillOnly = /^请加载并使用 ([\w-]+) 技能$/.exec(content);
  return skillOnly ? { skill: skillOnly[1], text: "" } : { skill: null, text: content };
}

const draftSkill = /(?<![\w/.:\-])\/skill[ \t]+([\w-]+)(?![\w/\-])/g;

export function draftSkillRanges(text: string) {
  return [...text.matchAll(draftSkill)].map(match => ({
    start: match.index ?? 0,
    end: (match.index ?? 0) + match[0].length,
    name: match[1],
  }));
}

export function sendSkillMessage(text: string) {
  const only = /^\/skill[ \t]+([\w-]+)$/.exec(text);
  if (only) return `请加载并使用 ${only[1]} 技能`;
  return text.replace(draftSkill, (_token, name: string) => `[请使用 ${name} 技能]`);
}

export function inlineSkillMessage(text: string) {
  const parts: { text: string; name?: string }[] = [];
  let offset = 0;
  for (const match of text.matchAll(/\[请使用 ([\w-]+) 技能\]/g)) {
    const start = match.index ?? 0;
    if (start > offset) parts.push({ text: text.slice(offset, start) });
    parts.push({ text: match[0], name: match[1] });
    offset = start + match[0].length;
  }
  if (!parts.length) return null;
  if (offset < text.length) parts.push({ text: text.slice(offset) });
  return parts;
}
