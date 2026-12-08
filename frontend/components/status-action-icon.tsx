import { Ban, CirclePlay, Loader2 } from "lucide-react";
import { cn } from "@/lib/utils";

/** Shows the action the button will perform; state changes only after success. */
export function StatusActionIcon({ enabled, busy = false, className }: {
  enabled: boolean;
  busy?: boolean;
  className?: string;
}) {
  const action = busy ? "busy" : enabled ? "disable" : "enable";
  const Icon = busy ? Loader2 : enabled ? Ban : CirclePlay;
  return <span className={cn("status-action-icon", className)} data-action={action} aria-hidden="true">
    <Icon key={action} className={busy ? "status-action-spinner" : "status-action-symbol"} />
  </span>;
}
