import { Card, CardContent, CardHeader } from "@/components/ui/card";
import { TableCell, TableRow } from "@/components/ui/table";
import { cn } from "@/lib/utils";

/**
 * 扫光骨架屏：内容还没到时按真内容的形状摆灰色占位块（Bone），
 * 再在整个骨架上盖一条半透明的光带从左往右匀速扫过、循环不止。
 * 占位块统一 bg-slate-100：浅色是灰底，深色模式靠全局色板翻转自动变深，
 * 光带是半透明白，两种底色上都看得见。
 */

export function Bone({ className, style }: { className?: string; style?: React.CSSProperties }) {
  return <div aria-hidden className={cn("rounded-md bg-slate-100", className)} style={style} />;
}

/** 盖在骨架上的扫光层：父容器要 relative + overflow-hidden。 */
export function Sweep() {
  return (
    <div aria-hidden className="pointer-events-none absolute inset-0 overflow-hidden">
      <div className="skeleton-sweep absolute inset-y-0 left-0 w-2/5 bg-gradient-to-r from-transparent via-white/50 to-transparent" />
    </div>
  );
}

/** KPI 卡骨架：小标题条 + 大数字条 + 副文字条，与 KpiCard 同形。 */
export function KpiSkeleton() {
  return (
    <Card className="relative overflow-hidden border-slate-200">
      <CardHeader className="px-4 pb-3 pt-4">
        <Bone className="h-3 w-16" />
      </CardHeader>
      <CardContent className="px-4 pb-5">
        <Bone className="h-7 w-20" />
        <Bone className="mt-2 h-3 w-24" />
      </CardContent>
      <Sweep />
    </Card>
  );
}

// 一栏一个占位条，按列循环取宽；真表格是 auto 布局，骨架只求「每栏有条」的观感
const ROW_WIDTHS = [40, 96, 88, 64, 72, 104, 56, 120, 80, 64, 72, 96, 56, 88, 64];

/** 表内骨架：用真 TableRow/TableCell 摆占位，行高、内边距、密度档位与真行同源。
 *  普通列是 h-5 行盒（20px，正文字号行盒高）里的细条；actions 列复刻操作按钮 h-7（28px）——
 *  行高由最高的单元格定，带按钮的表真行是 49px、纯文字的表是 41px，
 *  操作列不跟着复刻的话骨架行会矮一截（这正是台账页骨架 41 vs 真行 49 的差距来源）。
 *  actions="icons" 摆三颗方钮（图标按钮列），actions="text" 摆一宽一窄两根条（文字按钮列）。
 *  直接放进 <TableBody> 的加载分支（此时表里没有真行）；扫光请盖在卡片容器上（Sweep）——
 *  tr 不裁绝对定位的溢出，骨架本身不带 Sweep。 */
export function TableSkeleton({ rows = 6, cols, actions }: {
  rows?: number;
  cols: number;
  actions?: "icons" | "text";
}) {
  const last = cols - 1;
  return (
    <>
      {Array.from({ length: rows }, (_, r) => (
        <TableRow key={r}>
          {Array.from({ length: cols }, (_, c) => (
            <TableCell key={c} className={actions && c === last ? "text-right" : undefined}>
              {actions && c === last ? (
                <div className="ml-auto flex w-fit items-center justify-end gap-1">
                  {actions === "text" ? (
                    <>
                      <Bone className="h-7 w-16" />
                      <Bone className="h-7 w-10" />
                    </>
                  ) : (
                    <>
                      <Bone className="h-7 w-7" />
                      <Bone className="h-7 w-7" />
                      <Bone className="h-7 w-7" />
                    </>
                  )}
                </div>
              ) : (
                <div className="flex h-[21px] items-center">
                  <Bone className="h-3.5" style={{ width: ROW_WIDTHS[c % ROW_WIDTHS.length] }} />
                </div>
              )}
            </TableCell>
          ))}
        </TableRow>
      ))}
    </>
  );
}

/** 物理机面板的主机卡骨架：标题行 + 三根指标条 + 流量条 + 存储块。 */
export function HostCardSkeleton() {
  return (
    <Card className="relative overflow-hidden border-slate-200">
      <CardContent className="p-4">
        <div className="flex items-center justify-between">
          <Bone className="h-4 w-64" />
          <Bone className="h-5 w-16 rounded-full" />
        </div>
        <Bone className="mt-2 h-3 w-80" />
        {[0, 1, 2].map((i) => (
          <div key={i} className="mt-4">
            <div className="flex items-center justify-between">
              <Bone className="h-3 w-10" />
              <Bone className="h-3 w-28" />
            </div>
            <Bone className="mt-1.5 h-1.5 w-full rounded-full" />
          </div>
        ))}
        <Bone className="mt-4 h-8 w-full" />
        <Bone className="mt-3 h-16 w-full" />
      </CardContent>
      <Sweep />
    </Card>
  );
}

/** 可用 IP 池卡骨架：徽标 + 右侧数字、一排地址芯片、整宽按钮。 */
export function PoolCardSkeleton() {
  return (
    <Card className="relative overflow-hidden border-slate-200">
      <CardContent className="p-4">
        <div className="flex items-center justify-between">
          <Bone className="h-5 w-20 rounded-full" />
          <Bone className="h-3 w-24" />
        </div>
        <div className="mt-3 flex flex-wrap gap-1.5">
          {[0, 1, 2, 3].map((i) => (
            <Bone key={i} className="h-6 w-28" />
          ))}
        </div>
        <Bone className="mt-3 h-8 w-full" />
      </CardContent>
      <Sweep />
    </Card>
  );
}

/** 网段概览卡骨架：徽标 + 占用比、CIDR、说明行、进度条、计数行。 */
export function SegCardSkeleton() {
  return (
    <Card className="relative overflow-hidden border-slate-200">
      <CardContent className="p-4">
        <div className="flex items-center justify-between">
          <Bone className="h-5 w-20 rounded-full" />
          <Bone className="h-3 w-14" />
        </div>
        <Bone className="mt-3 h-4 w-40" />
        <Bone className="mt-2 h-3 w-56" />
        <Bone className="mt-3 h-2 w-full rounded-full" />
        <Bone className="mt-3 h-3 w-64" />
      </CardContent>
      <Sweep />
    </Card>
  );
}
