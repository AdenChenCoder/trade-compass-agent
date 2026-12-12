import { useMemo, type ComponentProps } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { botArtifactLinkId, botAttentionLinkId, openBotRecordLink } from '../../shared/bot-attention';

const displayLink = ({ children }: ComponentProps<'a'>) => <span className="link-text">{children}</span>;
const briefingLink = ({ children, href }: ComponentProps<'a'>) => botArtifactLinkId(href) || botAttentionLinkId(href)
  ? <a className="link-text" href={href}>{children}</a> : displayLink({ children });

const displayOnly: Components = {
  img: () => <span>[图片请在电脑查看]</span>,
  a: displayLink,
};

const withBriefingLinks: Components = {
  ...displayOnly,
  a: briefingLink,
};

export type ReportRun = { kind: 'weekly' | 'premarket'; id: string };

export function Markdown({ text, openArtifact, reportRun, onOpenReport, issuerLinks }: {
  text: string;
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
    const ordinary = hasBriefingLinks ? withBriefingLinks : displayOnly;
    if (!issuerLinkJson && (!runKind || !runId || !onOpenReport)) return ordinary;
    const allowedIssuerLinks: string[] = issuerLinkJson ? JSON.parse(issuerLinkJson) : [];
    const hrefToReport = `/jobs/${runKind}/workspace?run=${runId}${runKind === 'premarket' ? '&step=agent_briefing' : ''}`;
    const result: Components = {
      ...ordinary,
      a: ({ children, href }) => {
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
  return <div className="markdown" onClick={openArtifact && (event => openBotRecordLink(event, openArtifact))}>
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>{text}</ReactMarkdown>
  </div>;
}
