import { useLayoutEffect, useRef, type ComponentProps, type KeyboardEvent, type RefObject } from "react";

export const composerShortcut = "Enter 发送 · Shift + Enter 换行";

export function isImeEvent(event: KeyboardEvent) {
  return event.nativeEvent.isComposing || event.keyCode === 229;
}

export function ComposerTextarea({ ref, onKeyDown, value, style, submitOnEnter = true, ...props }: Omit<ComponentProps<"textarea">, "ref"> & {
  ref?: RefObject<HTMLTextAreaElement | null>;
  submitOnEnter?: boolean;
  onKeyDown?: (event: KeyboardEvent<HTMLTextAreaElement>) => void;
}) {
  const fallbackRef = useRef<HTMLTextAreaElement>(null);
  const textarea = ref ?? fallbackRef;

  useLayoutEffect(() => {
    const element = textarea.current;
    if (!element) return;
    const measure = () => {
      element.style.height = "auto";
      const border = element.offsetHeight - element.clientHeight;
      element.style.height = `${Math.min(element.scrollHeight + border, 160)}px`;
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    let width = element.clientWidth;
    const observer = new ResizeObserver(() => {
      if (width === element.clientWidth) return;
      width = element.clientWidth;
      measure();
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, [textarea, value]);

  return <textarea {...props} ref={textarea} rows={1} value={value} style={{ ...style, maxHeight: 160, resize: "none" }}
    onKeyDown={event => {
      if (isImeEvent(event) || (event.key === "Enter" && event.shiftKey)) return;
      onKeyDown?.(event);
      if (submitOnEnter && !event.defaultPrevented && event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        event.currentTarget.form?.requestSubmit();
      }
    }} />;
}
