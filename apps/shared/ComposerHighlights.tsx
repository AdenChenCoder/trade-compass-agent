import { Fragment, useLayoutEffect, useRef, type RefObject } from 'react';

export function ComposerHighlights({ input, text, ranges, className }: {
  className: string;
  input: RefObject<HTMLTextAreaElement | null>;
  text: string;
  ranges: { start: number; end: number }[];
}) {
  const layer = useRef<HTMLDivElement>(null);
  const mirror = useRef<HTMLDivElement>(null);
  const visible = ranges.length > 0;
  useLayoutEffect(() => {
    const field = input.current;
    const viewport = layer.current;
    const contents = mirror.current;
    if (!visible || !field || !viewport || !contents) return;
    function scroll() {
      if (field && contents) contents.style.transform = `translate(${-field.scrollLeft}px, ${-field.scrollTop}px)`;
    }
    function measure() {
      if (!field || !viewport || !contents) return;
      const style = getComputedStyle(field);
      viewport.style.inset = `${field.clientTop}px auto auto ${field.clientLeft}px`;
      viewport.style.width = `${field.clientWidth}px`;
      viewport.style.height = `${field.clientHeight}px`;
      for (const property of ['font-family', 'font-size', 'font-weight', 'font-style', 'font-stretch', 'font-variant',
        'font-kerning', 'font-feature-settings', 'font-variation-settings', 'line-height', 'letter-spacing',
        'padding', 'tab-size', 'text-align', 'text-indent', 'text-transform', 'word-spacing', 'direction']) {
        contents.style.setProperty(property, style.getPropertyValue(property));
      }
      scroll();
    }
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(field);
    field.addEventListener('scroll', scroll, { passive: true });
    return () => {
      observer?.disconnect();
      field.removeEventListener('scroll', scroll);
    };
  }, [input, text, visible]);
  if (!visible) return null;
  return (
    <div className={className} ref={layer} aria-hidden="true">
      <div ref={mirror}>
        {ranges.map(({ start, end }, index) => (
          <Fragment key={start}>
            {text.slice(ranges[index - 1]?.end ?? 0, start)}
            <mark>{text.slice(start, end)}</mark>
          </Fragment>
        ))}
        {text.slice(ranges[ranges.length - 1].end)}
        {text.endsWith('\n') ? ' ' : null}
      </div>
    </div>
  );
}
