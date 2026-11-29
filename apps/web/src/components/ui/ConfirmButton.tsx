import type { ComponentProps } from "react";
import { ConfirmAction } from "./ConfirmAction";
import { Button } from "./button";

export function ConfirmButton({ title, description, confirmLabel, onConfirm, ...button }: Omit<ComponentProps<typeof Button>, "onClick" | "title"> & {
  title: string; description: string; confirmLabel: string; onConfirm: () => void;
}) {
  return <ConfirmAction title={title} description={description} confirmLabel={confirmLabel} onConfirm={onConfirm}
    trigger={open => <Button {...button} onClick={open} />} />;
}
