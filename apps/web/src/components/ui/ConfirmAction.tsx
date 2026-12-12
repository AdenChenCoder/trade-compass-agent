import { useId, useRef, type ReactNode } from "react";

export function ConfirmAction({ trigger, title, description, confirmLabel, onConfirm }: {
  trigger: (open: () => void) => ReactNode;
  title: string;
  description: string;
  confirmLabel: string;
  onConfirm: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const descriptionId = useId();

  return <>
    {trigger(() => dialog.current?.showModal())}
    <dialog ref={dialog} className="confirm-action" role="alertdialog" aria-labelledby={titleId} aria-describedby={descriptionId}>
      <h2 id={titleId}>{title}</h2>
      <p id={descriptionId}>{description}</p>
      <div className="confirm-action-buttons">
        <button type="button" autoFocus onClick={() => dialog.current?.close()}>取消</button>
        <button type="button" className="confirm-action-submit" onClick={() => {
          dialog.current?.close();
          onConfirm();
        }}>{confirmLabel}</button>
      </div>
    </dialog>
  </>;
}
