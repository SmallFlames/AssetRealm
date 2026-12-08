import { useCallback, useRef, useState } from "react";
import type { ChangeEvent, CompositionEvent } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { PAGE_ROUTES, routeHref, routeInfo, type ViewKey } from "./routes";

export function useRouteTab(view: ViewKey) {
  const location = useLocation();
  const navigate = useNavigate();
  const key = routeInfo(location.pathname)?.tab?.key ?? PAGE_ROUTES[view].tabs?.[0].key ?? "";
  const currentPath = useRef(location.pathname);
  currentPath.current = location.pathname;
  const setTab = useCallback((key: string) => {
    if (!PAGE_ROUTES[view].tabs?.some(tab => tab.key === key)) return;
    const path = routeHref(view, "", key);
    if (currentPath.current === path) return;
    currentPath.current = path;
    navigate(routeHref(view, location.search, key) + location.hash);
  }, [view, location.search, location.hash, navigate]);
  return [key, setTab] as const;
}

/** URL is the source of truth, including POP navigation. Batch edits preserve unrelated parameters. */
export function useRouteQuery() {
  const [params] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const current = useRef(params);
  current.current = params;
  const update = useCallback((patch: Record<string, string | null>, replace = true) => {
    const next = new URLSearchParams(current.current);
    for (const [key, value] of Object.entries(patch)) {
      if (value === null || value === "") next.delete(key); else next.set(key, value);
    }
    if (next.toString() === current.current.toString()) return;
    current.current = next;
    navigate({ pathname: location.pathname, search: next.toString() ? `?${next}` : "", hash: location.hash }, { replace });
  }, [navigate, location.pathname, location.hash]);
  return { params, update };
}

/**
 * 绑到 URL 的输入框必须护住输入法组合期：组合期间一旦 navigate，React 会把 URL 回读的值
 * 写回 input.value，未上屏的拼音被当场打断。组合期间文本只存本地草稿（与 DOM 现值一致，
 * 重写不会发生），组合结束才提交给 URL；英文等无组合输入逐键照常即时同步。
 * 草稿保留到 URL 回读值追上为止——location 状态更新比 history.replaceState 晚一帧，
 * 提前清草稿会让输入框闪一下空值。
 */
export function useImeSafeInput(value: string, onCommit: (value: string) => void) {
  const [draft, setDraft] = useState<string | null>(null);
  const composing = useRef(false);
  if (draft !== null && draft === value) setDraft(null);
  return {
    value: draft ?? value,
    onChange: (event: ChangeEvent<HTMLInputElement>) => {
      const next = event.target.value;
      if (composing.current || next !== value) setDraft(next);
      if (!composing.current) onCommit(next);
      else if (next === value) setDraft(null);
    },
    onCompositionStart: () => { composing.current = true; },
    onCompositionEnd: (event: CompositionEvent<HTMLInputElement>) => {
      composing.current = false;
      const next = event.currentTarget.value;
      if (next === value) setDraft(null);
      onCommit(next);
    },
  };
}
