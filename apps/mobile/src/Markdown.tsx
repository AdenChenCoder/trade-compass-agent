import { useId, useRef, useMemo, type ComponentProps } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { botArtifactLinkId, botAttentionLinkId, openBotRecordLink } from '../../shared/bot-attention';


// Stable component types preserve native details/focus state during background polls.
const readerComponents: Components = {
  img: () => <span>[图片请在电脑查看]</span>,
  a: ({ node, children, ...props }) => node?.properties.dataFootnoteRef !== undefined || node?.properties.dataFootnoteBackref !== undefined
    ? <a {...props}>{children}</a> : <span className="link-text">{children}</span>,
  section: ({ node, children, ...props }) => node?.properties.dataFootnotes !== undefined
    ? <details className="report-sources"><summary>数据来源</summary>{children}</details>
    : <section {...props}>{children}</section>,
};
const previewComponents: Components = {
  ...readerComponents,
  a: ({ children }) => <span className="link-text">{children}</span>,
  section: ({ node, children, ...props }) => node?.properties.dataFootnotes !== undefined
    ? <div hidden>{children}</div> : <section {...props}>{children}</section>,
};

const displayLink = ({ children }: ComponentProps<'a'>) => <span className="link-text">{children}</span>;
const briefingLink = ({ children, href }: ComponentProps<'a'>) => botArtifactLinkId(href) || botAttentionLinkId(href)
  ? <a className="link-text" href={href}>{children}</a> : displayLink({ children });

export type ReportRun = { kind: 'weekly' | 'premarket'; id: string };

export function Markdown({ text, interactive = true, openArtifact, reportRun, onOpenReport, issuerLinks }: {
  text: string; interactive?: boolean;
  openArtifact?: (id: string) => void;
  reportRun?: ReportRun;
  onOpenReport?: (run: ReportRun) => void;
  issuerLinks?: readonly string[];
}) {
  const hasBriefingLinks = Boolean(openArtifact);
  const runKind = reportRun?.kind;
  const runId = reportRun?.id;
  const issuerLinkJson = issuerLinks?.length ? JSON.stringify(issuerLinks) : '';
  const components = useMemo(() => {
    const ordinary = readerComponents;
    if (!hasBriefingLinks && !issuerLinkJson && (!runKind || !runId || !onOpenReport)) return ordinary;
    const allowedIssuerLinks: string[] = issuerLinkJson ? JSON.parse(issuerLinkJson) : [];
    const hrefToReport = `/jobs/${runKind}/workspace?run=${runId}${runKind === 'premarket' ? '&step=agent_briefing' : ''}`;
    const result: Components = {
      ...ordinary,
      a: ({ children, href, node, ...props }) => {
        if (node?.properties.dataFootnoteRef !== undefined || node?.properties.dataFootnoteBackref !== undefined)
          return <a {...props} href={href}>{children}</a>;
        if (href && allowedIssuerLinks.includes(href)) {
          return <a className="link-text" href={href} target="_blank" rel="noreferrer">{children}</a>;
        }
        if (runKind && runId && onOpenReport && href === hrefToReport) {
          return <button type="button" className="text-button" aria-haspopup="dialog" onClick={() => onOpenReport({ kind: runKind, id: runId })}>{children}</button>;
        }
        return (hasBriefingLinks ? briefingLink : displayLink)({ children, href });
      },
    };
    return result;
  }, [hasBriefingLinks, runKind, runId, onOpenReport, issuerLinkJson]);
  const root = useRef<HTMLDivElement>(null);
  const prefix = useId();
  return <div className="markdown" ref={root} onClick={event => {
    if (interactive && openArtifact) openBotRecordLink(event, openArtifact);
    const link = (event.target as Element).closest<HTMLAnchorElement>('a[data-footnote-ref], a[data-footnote-backref]');
    if (!link || !root.current) return;
    // Resolve within this message, never navigate the PWA or another report.
    const id = link.hash.slice(1);
    const target = Array.from(root.current.querySelectorAll<HTMLElement>('[id]')).find(element => element.id === id);
    if (!target) return;
    event.preventDefault();
    const details = target.closest('details');
    if (details) details.open = true;
    target.tabIndex = -1;
    target.focus({ preventScroll: true });
    target.scrollIntoView({ block: 'nearest' });
  }}>
    <ReactMarkdown remarkPlugins={[remarkGfm]}
      remarkRehypeOptions={{ clobberPrefix: prefix, footnoteLabel: '数据来源', footnoteBackLabel: '返回正文引用' }}
      components={interactive ? components : previewComponents}>{text}</ReactMarkdown>
  </div>;
}
