import type { ReactElement, ReactNode } from "react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";

// Shared with user management: retain the standard bubble, arrow, spacing and delay.
export function AppTooltip({ content, children }: { content?: ReactNode; children: ReactElement }) {
  if (!content) return children;
  return <TooltipProvider delayDuration={250}><Tooltip>
    <TooltipTrigger asChild>{children}</TooltipTrigger>
    <TooltipContent className="max-w-[min(320px,calc(100vw-24px))] break-words">{content}</TooltipContent>
  </Tooltip></TooltipProvider>;
}
