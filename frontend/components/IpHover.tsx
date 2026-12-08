import * as React from "react";

import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { DEFAULT_IP_LABEL, MAIN_IP_LABEL, type IpEntry, type VmRow } from "@/lib/ledger";

// 一台机器最多 7 个地址，列宽放不下也没必要摊开：格子里只显主 IP，悬停看全量。
// 主 IP 的标签固定是「主IP」不给选，附加地址各自带一个用途标签，库里没标的按默认档「其他IP」显
export function IpHover({ vm, children }: { vm: VmRow; children: React.ReactNode }) {
  const all: IpEntry[] = [
    ...(vm.ip ? [{ ip: vm.ip, label: MAIN_IP_LABEL }] : []),
    ...vm.extra_ips,
  ];
  if (all.length < 2) return <>{children}</>;
  return (
    <Tooltip>
      <TooltipTrigger asChild>{children}</TooltipTrigger>
      <TooltipContent side="top" className="w-44 rounded-md bg-slate-900 px-2.5 py-2 text-white">
        <div className="space-y-1">
          {all.map((e) => (
            <div key={e.ip} className="flex items-center justify-between gap-3 text-[11px]">
              <span className="text-slate-300">{e.label ?? DEFAULT_IP_LABEL}</span>
              <span className="font-mono">{e.ip}</span>
            </div>
          ))}
        </div>
      </TooltipContent>
    </Tooltip>
  );
}
