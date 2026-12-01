export function readSkillMessage(content: string) {
  const wrapped = /^\[请使用 ([\w-]+) 技能\] ([\s\S]+)$/.exec(content);
  if (wrapped) return { skill: wrapped[1], text: wrapped[2] };
  const skillOnly = /^请加载并使用 ([\w-]+) 技能$/.exec(content);
  return skillOnly ? { skill: skillOnly[1], text: "" } : { skill: null, text: content };
}
