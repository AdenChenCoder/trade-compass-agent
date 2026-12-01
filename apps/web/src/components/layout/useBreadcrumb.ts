import { useEffect } from "react";
import { useLocation, useOutletContext } from "react-router-dom";

export type SetBreadcrumb = (path: string, label: string) => void;

export function useBreadcrumb(label: string | undefined) {
  const { pathname } = useLocation();
  const setBreadcrumb = useOutletContext<SetBreadcrumb | null>();
  useEffect(() => {
    if (label) setBreadcrumb?.(pathname, label);
  }, [label, pathname, setBreadcrumb]);
}
