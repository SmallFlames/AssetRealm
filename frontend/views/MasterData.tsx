import { useCallback, useEffect, useRef, useState } from "react";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useRouteTab } from "@/lib/route-state";
import { Empty, EmptyHeader, EmptyTitle, EmptyDescription } from "@/components/ui/empty";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { ALL, DirectoryAction, DirectoryFilter, DirectoryPagination, DirectorySearch, DirectoryStatistics, DirectoryStatus, loginTime, useDirectoryView } from "@/views/masterdata/DirectoryControls";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import {
  addProjectMember,
  addTeamMember,
  createProject,
  createTeam,
  createUser,
  deleteProject,
  deleteUser,
  deleteTeam,
  downloadUserTemplate,
  fetchProjects,
  fetchTeams,
  fetchUsers,
  removeProjectMember,
  removeTeamMember,
  resetPassword,
  runUserImport,
  setProjectStatus,
  setTeamStatus,
  setUserStatus,
  updateProject,
  updateTeam,
  updateUser,
  validateUserImport,
  type ImportReport,
  type ProjectRow,
  type TeamRow,
  type UserRow,
} from "@/lib/masterdata";
import { ApiError } from "@/lib/client";
import { loadSession } from "@/lib/auth";
import { EntityPicker, FieldError, ToastHost, useToast, type PickerOption } from "@/components/bits";
import { TableSkeleton } from "@/components/skeleton";
import { cn, copyText } from "@/lib/utils";
import { Plus, SquarePen, Trash2, KeyRound, Loader2, Eye, EyeOff, Users, UserPlus, Search, Download, Upload, Copy, RefreshCw, Check, FolderKanban } from "lucide-react";
import { StatusActionIcon } from "@/components/status-action-icon";

const ROLES = [
  { value: "admin", label: "系统管理员" },
  { value: "editor", label: "资产登记人" },
  { value: "viewer", label: "审计查看者" },
];
const NO_TEAM = "__none__";
const NO_LEADER = "__none__";
// 与后端 masterdata.py 的校验规则保持一致，避免提交后才报错
const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
const ACCOUNT_RE = /^[A-Za-z0-9._-]{2,64}$/;

// 候选名单一次铺几十行会让人找不到自己要的人，所以无关键字时只给前这么多条，剩下的靠输入收窄
const CANDIDATE_PAGE = 20;

type SrvErr =
  | { form: "team"; field: keyof TeamDraft; msg: string }
  | { form: "project"; field: keyof ProjectDraft; msg: string }
  | { form: "user"; field: keyof UserDraft; msg: string };

// 后端 detail 前缀 → 表单字段：重名这类错误必须落回那一格，光靠浮层没有恢复路径。
// 文案与 backend/app/masterdata.py 的 raise 保持一致，映射不到的只走浮层，不硬猜。
const SERVER_FIELD_HINTS = [
  { re: /^登录名已存在/, form: "user", field: "username" },
  { re: /^团队名称已存在/, form: "team", field: "name" },
  { re: /^项目名称已存在/, form: "project", field: "name" },
  { re: /^负责人只能从本项目成员中选取/, form: "project", field: "leaderUserId" },
  { re: /^请先创建项目并添加成员/, form: "project", field: "leaderUserId" },
] as const;

function matchesQ(u: UserRow, q: string) {
  const k = q.trim().toLowerCase();
  if (!k) return true;
  return u.display_name.toLowerCase().includes(k) || u.username.toLowerCase().includes(k);
}

// 成员弹窗里的关键字框，列表和候选面板各用一个
function QInput({
  value,
  onChange,
  placeholder,
}: {
  value: string;
  onChange: (v: string) => void;
  placeholder: string;
}) {
  return (
    <div className="relative min-w-0 flex-1">
      <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
      <Input
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className="h-8 pl-8 text-xs"
      />
    </div>
  );
}

type TeamDraft = { name: string; leaderUserId: string; note: string };
// 项目与团队同形（第一百一十一轮）：同样是名称 + 负责人单选 + 备注，差别在成员关系，不在表单
type ProjectDraft = TeamDraft;
type UserDraft = { username: string; display_name: string; email: string; password: string; role: string; team_id: string };
type PendingDelete = { kind: "team" | "project" | "user"; id: number; label: string; hint: string };
type Errors<T> = Partial<Record<keyof T, string>>;

const emptyTeam: TeamDraft = { name: "", leaderUserId: NO_LEADER, note: "" };
const emptyProject: ProjectDraft = { name: "", leaderUserId: NO_LEADER, note: "" };
const emptyUser: UserDraft = { username: "", display_name: "", email: "", password: "", role: "editor", team_id: NO_TEAM };

function teamErrors(d: TeamDraft): Errors<TeamDraft> {
  const e: Errors<TeamDraft> = {};
  const name = d.name.trim();
  if (!name) e.name = "请填写团队名称";
  else if (name.length > 64) e.name = "团队名称最多 64 个字符";
  if (d.note.trim().length > 255) e.note = "备注最多 255 个字符";
  return e;
}

// 与后端 ProjectIn 的校验同口径（项目名称不能为空 / 过长），只是提前到提交之前
function projectErrors(d: ProjectDraft, project?: ProjectRow): Errors<ProjectDraft> {
  const e: Errors<ProjectDraft> = {};
  const name = d.name.trim();
  if (!name) e.name = "请填写项目名称";
  else if (name.length > 64) e.name = "项目名称最多 64 个字符";
  if (d.note.trim().length > 255) e.note = "备注最多 255 个字符";
  if (project && d.leaderUserId !== NO_LEADER && !project.member_ids.includes(Number(d.leaderUserId))) {
    e.leaderUserId = "负责人只能从本项目成员中选取";
  }
  return e;
}

function userErrors(d: UserDraft, editing: boolean): Errors<UserDraft> {
  const e: Errors<UserDraft> = {};
  if (!d.display_name.trim()) e.display_name = "请填写姓名";
  else if (d.display_name.trim().length > 64) e.display_name = "姓名最多 64 个字符";
  if (!editing) {
    if (!d.username.trim()) e.username = "请填写登录账号";
    else if (!ACCOUNT_RE.test(d.username.trim())) e.username = "仅允许字母、数字与 . _ -，长度 2-64";
    if (d.password.length < 6) e.password = "初始密码至少 6 位";
  }
  const email = d.email.trim();
  if (!email) e.email = "请填写邮箱，用于接收告警与到期提醒";
  else if (!EMAIL_RE.test(email)) e.email = "邮箱格式不正确，例如 user@assetrealm.local";
  return e;
}

function pwdErrors(p1: string, p2: string) {
  const e: { password?: string; confirm?: string } = {};
  if (p1.length < 6) e.password = "新密码至少 6 位";
  if (!p2) e.confirm = "请再次输入新密码";
  else if (p1 !== p2) e.confirm = "两次输入的密码不一致";
  return e;
}

// 整批初始口令：四类字符各保底一枚，其余从全池抽，再用 crypto 洗牌。
// 只在内存里存在——不落 localStorage、不进日志
const PWD_CLASSES = ["ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnpqrstuvwxyz", "23456789", "!@#$%^&*-_=+"];
const PWD_POOL = PWD_CLASSES.join("");

function randInt(max: number): number {
  const buf = new Uint32Array(1);
  crypto.getRandomValues(buf);
  return buf[0] % max;
}

function randomPassword(len = 12): string {
  const chars = PWD_CLASSES.map((cls) => cls[randInt(cls.length)]);
  while (chars.length < len) chars.push(PWD_POOL[randInt(PWD_POOL.length)]);
  for (let i = chars.length - 1; i > 0; i--) {
    const j = randInt(i + 1);
    [chars[i], chars[j]] = [chars[j], chars[i]];
  }
  return chars.join("");
}

const errCls = (msg?: string) => (msg ? "border-rose-400 focus-visible:ring-rose-200" : "");

// 内置行（初始化账号 / 内置团队）：固定启用、不可删除，前端不给出这些入口
function BuiltinBadge({ className }: { className?: string }) {
  return (
    <Badge variant="outline" className={cn("border-amber-200 bg-amber-50 text-amber-700", className)}>
      内置
    </Badge>
  );
}

// 密码框：默认密文，聚焦时才浮出小眼睛可切明文；失焦立刻收回密文，避免离开后屏幕上留着明文。
// 眼睛按钮用 mousedown preventDefault，否则点它会抢走输入框焦点、刚点就退回密文。
function PwdInput({
  value,
  onChange,
  onBlur,
  invalid,
  placeholder,
}: {
  value: string;
  onChange: (v: string) => void;
  onBlur: () => void;
  invalid?: boolean;
  placeholder?: string;
}) {
  const [focused, setFocused] = useState(false);
  const [visible, setVisible] = useState(false);
  return (
    <div className="relative">
      <Input
        type={visible ? "text" : "password"}
        autoComplete="new-password"
        placeholder={placeholder}
        className={cn("h-8 pr-9 text-xs", invalid && "border-rose-400 focus-visible:ring-rose-200")}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onFocus={() => setFocused(true)}
        onBlur={() => {
          setFocused(false);
          setVisible(false);
          onBlur();
        }}
      />
      {focused && (
        <button
          type="button"
          tabIndex={-1}
          aria-label={visible ? "隐藏明文" : "显示明文"}
          className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-700"
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => setVisible((v) => !v)}
        >
          {visible ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
        </button>
      )}
    </div>
  );
}

const headCell = "text-[11px] font-semibold uppercase tracking-wide text-slate-500";
// 弹窗内表头吸顶：整块滚动时列名要一直可见，否则滚到中段就对不上列
const stickyHead = `${headCell} sticky top-0 z-10 bg-slate-50`;
const actionBtn = "h-7 px-2 text-xs";

// 成员弹窗：团队与项目共用这一份渲染（第一百一十一轮）。两者的区别全在传进来的名单、
// 以及"谁有权改"由后端算好的那一个 canManage，界面不再各写一遍——否则哪天调了团队那一份的
// 行高或空态文案，项目这一份就悄悄长成另一个样子。
// 关键字与"添加中"这三格状态仍由调用方持有：打开/关闭时该清空的仍然由它清空。
function MembersDialog({
  open,
  onClose,
  title,
  members,
  candidates,
  canManage,
  leaderId,
  lockLeaderRemoval = false,
  memberQ,
  onMemberQ,
  candidateQ,
  onCandidateQ,
  adding,
  onToggleAdding,
  busy,
  busyKey,
  emptyText,
  noteOf,
  onAdd,
  onRemove,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  members: UserRow[];
  candidates: UserRow[];
  canManage: boolean;
  leaderId: number | null;
  lockLeaderRemoval?: boolean;
  memberQ: string;
  onMemberQ: (v: string) => void;
  candidateQ: string;
  onCandidateQ: (v: string) => void;
  adding: boolean;
  onToggleAdding: () => void;
  busy: boolean;
  busyKey: string | null;
  emptyText: string;
  noteOf: (u: UserRow) => string;
  onAdd: (u: UserRow) => void;
  onRemove: (u: UserRow) => void;
}) {
  const memberHits = members.filter((u) => matchesQ(u, memberQ));
  const candidateHits = candidates.filter((u) => matchesQ(u, candidateQ));
  const showCandidates = candidateQ.trim() ? candidateHits : candidateHits.slice(0, CANDIDATE_PAGE);
  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      {/* 弹窗高度锁在视口内：成员表吃剩余空间；真放不下时整个弹窗自己滚，也不让标题和关闭被裁掉 */}
      <DialogContent className="scroll-slim flex max-h-[calc(100vh-3rem)] flex-col overflow-y-auto sm:max-w-2xl">
        <DialogHeader className="shrink-0">
          <DialogTitle>{title} · 成员</DialogTitle>
          <DialogDescription className="text-xs">
            {memberQ.trim() ? `匹配 ${memberHits.length} / 共 ${members.length} 人` : `共 ${members.length} 人`}
          </DialogDescription>
        </DialogHeader>
        <div className="flex shrink-0 items-center gap-2">
          <QInput value={memberQ} onChange={onMemberQ} placeholder="按姓名或账号筛选成员" />
          {canManage && (
            <Button variant="outline" size="sm" className="h-8 shrink-0 text-xs" disabled={busy} onClick={onToggleAdding}>
              <UserPlus className="mr-1 h-3 w-3" />
              {adding ? "收起" : "添加成员"}
            </Button>
          )}
        </div>
        {adding && (
          <div className="shrink-0 space-y-2 rounded-md border border-slate-200 bg-slate-50/60 p-2">
            <QInput value={candidateQ} onChange={onCandidateQ} placeholder="搜索要加入的姓名或账号" />
            {candidateHits.length === 0 ? (
              <div className="px-3 py-4 text-center text-xs text-slate-400">
                {candidates.length === 0
                  ? "没有可加入的用户"
                  : `没有匹配「${candidateQ.trim()}」的候选用户`}
              </div>
            ) : (
              <>
                <div className="scroll-slim max-h-40 overflow-y-auto rounded-md border border-slate-200 bg-white">
                  {showCandidates.map((u) => (
                    <div
                      key={u.id}
                      className="flex items-center justify-between gap-2 border-b border-slate-100 px-3 py-1.5 text-xs last:border-b-0"
                    >
                      <div className="min-w-0 truncate">
                        <span className="font-medium text-slate-800">{u.display_name}</span>
                        <span className="ml-2 text-slate-400">{u.username}</span>
                        <span className="ml-2 text-slate-400">现属：{noteOf(u)}</span>
                      </div>
                      <Button variant="outline" size="sm" className="h-6 shrink-0 px-2 text-[11px]" disabled={busyKey === `member-${u.id}`} onClick={() => onAdd(u)}>
                        加入
                      </Button>
                    </div>
                  ))}
                </div>
                {!candidateQ.trim() && candidateHits.length > CANDIDATE_PAGE && (
                  <div className="text-[11px] text-slate-400">
                    共 {candidateHits.length} 人可选，仅显示前 {CANDIDATE_PAGE} 人，输入姓名或账号缩小范围
                  </div>
                )}
              </>
            )}
          </div>
        )}
        {/* 内层 container 有 overflow-x-auto，会让这层滚动容器变成 sticky 的参照而吸不住，先让它透明 */}
        {/* 空的那一边没必要撑出 10rem 的空白框，只有真有人时才给最小可视高度，避免候选面板一展开成员表就被压成 1px */}
        <div
          className={cn(
            "scroll-slim flex-1 overflow-y-auto rounded-md border border-slate-200 [&>div]:overflow-visible",
            members.length > 0 ? "min-h-[10rem]" : "min-h-0",
          )}
        >
          <Table>
            <TableHeader>
              <TableRow className="bg-slate-50">
                <TableHead className={stickyHead}>姓名</TableHead>
                <TableHead className={stickyHead}>账号</TableHead>
                <TableHead className={stickyHead}>角色</TableHead>
                <TableHead className={stickyHead}>状态</TableHead>
                {canManage && <TableHead className={cn(stickyHead, "text-right")}>操作</TableHead>}
              </TableRow>
            </TableHeader>
            <TableBody>
              {memberHits.map((u) => (
                <TableRow key={u.id}>
                  <TableCell>
                    {u.display_name}
                    {leaderId === u.id && (
                      <Badge variant="outline" className="ml-2 border-amber-200 bg-amber-50 text-[10px] text-amber-700">
                        负责人
                      </Badge>
                    )}
                    {u.pinned === 1 && <BuiltinBadge className="ml-2" />}
                  </TableCell>
                  <TableCell className="text-slate-600">{u.username}</TableCell>
                  <TableCell>
                    <Badge variant="outline" className={u.role === "admin" ? "border-[var(--brand-border)] bg-[var(--brand-soft)] text-[var(--brand)]" : "border-slate-200 text-[10px]"}>
                      {u.role_label}
                    </Badge>
                  </TableCell>
                  <TableCell>
                    <Badge variant="outline" className={u.status === 1 ? "border-emerald-200 bg-emerald-50 text-emerald-700" : "border-zinc-200 bg-zinc-50 text-zinc-600"}>
                      {u.status === 1 ? "启用" : "禁用"}
                    </Badge>
                  </TableCell>
                  {canManage && (
                    <TableCell className="text-right">
                      {u.pinned !== 1 && (
                        <Button
                          variant="ghost"
                          size="sm"
                          className={`${actionBtn} text-rose-600 hover:bg-rose-50`}
                          disabled={busyKey === `member-${u.id}` || (lockLeaderRemoval && leaderId === u.id)}
                          title={lockLeaderRemoval && leaderId === u.id ? "请先更换项目负责人" : undefined}
                          onClick={() => onRemove(u)}
                        >
                          移出
                        </Button>
                      )}
                    </TableCell>
                  )}
                </TableRow>
              ))}
              {memberHits.length === 0 && (
                <TableRow>
                  <TableCell colSpan={canManage ? 5 : 4} className="py-6 text-center text-xs text-slate-400">
                    {members.length === 0
                      ? emptyText
                      : `没有匹配「${memberQ.trim()}」的成员，共 ${members.length} 人`}
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </div>
        <DialogFooter className="shrink-0">
          <Button variant="outline" size="sm" className="h-8 text-xs" onClick={onClose}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

// 上一次读回的团队与用户档案留在模块里：再进这页先摊缓存、后台静默刷新，不再摆骨架
let peopleCache: { teams: TeamRow[]; projects: ProjectRow[]; users: UserRow[] } | null = null;

export default function MasterData() {
  // 写权限由登录角色决定：仅系统管理员可维护团队与用户档案
  const isAdmin = loadSession()?.role === "admin";
  const [teams, setTeams] = useState<TeamRow[]>(peopleCache?.teams ?? []);
  const [projects, setProjects] = useState<ProjectRow[]>(peopleCache?.projects ?? []);
  const [users, setUsers] = useState<UserRow[]>(peopleCache?.users ?? []);
  const [loading, setLoading] = useState(peopleCache === null);
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // 行内操作（启停、加/移成员）只锁那一行：整页一个 busy 会把两张表每一行的按钮一起置灰，看着像全表刷了一遍
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const { items: toasts, show, dismiss } = useToast();
  // 后端能定位到具体字段的错误（重名这类），除了浮层还要落回那一格
  const [srvErr, setSrvErr] = useState<SrvErr | null>(null);

  const [teamDlg, setTeamDlg] = useState<{ open: boolean; id: number | null }>({ open: false, id: null });
  const [projectDlg, setProjectDlg] = useState<{ open: boolean; id: number | null }>({ open: false, id: null });
  const [projectMembersDlg, setProjectMembersDlg] = useState<{ open: boolean; id: number | null }>({ open: false, id: null });
  const [userDlg, setUserDlg] = useState<{ open: boolean; id: number | null }>({ open: false, id: null });
  const [pwdDlg, setPwdDlg] = useState<{ open: boolean; user: UserRow | null }>({ open: false, user: null });
  const [membersDlg, setMembersDlg] = useState<{ open: boolean; id: number | null }>({ open: false, id: null });
  const [adding, setAdding] = useState(false);
  const [memberQ, setMemberQ] = useState("");
  const [candidateQ, setCandidateQ] = useState("");
  const [teamDraft, setTeamDraft] = useState<TeamDraft>(emptyTeam);
  const [projectDraft, setProjectDraft] = useState<ProjectDraft>(emptyProject);
  const [userDraft, setUserDraft] = useState<UserDraft>(emptyUser);
  const [pwd1, setPwd1] = useState("");
  const [pwd2, setPwd2] = useState("");
  const [pending, setPending] = useState<PendingDelete | null>(null);
  // touched：字段失焦后即提示；submitted：点过保存后全量提示
  const [teamSeen, setTeamSeen] = useState<{ touched: Record<string, boolean>; submitted: boolean }>({ touched: {}, submitted: false });
  const [projectSeen, setProjectSeen] = useState<{ touched: Record<string, boolean>; submitted: boolean }>({ touched: {}, submitted: false });
  // 项目成员弹窗自己那三格：与团队那一份各归各，切换页签不会把对方的筛选词带过去
  const [addingProject, setAddingProject] = useState(false);
  const [projectMemberQ, setProjectMemberQ] = useState("");
  const [projectCandidateQ, setProjectCandidateQ] = useState("");
  const [userSeen, setUserSeen] = useState<{ touched: Record<string, boolean>; submitted: boolean }>({ touched: {}, submitted: false });
  const [pwdSeen, setPwdSeen] = useState<{ touched: Record<string, boolean>; submitted: boolean }>({ touched: {}, submitted: false });

  // 批量导入：选完文件就发校验，口令与写入各走一次请求
  const [importOpen, setImportOpen] = useState(false);
  const [importFile, setImportFile] = useState<File | null>(null);
  const [importReport, setImportReport] = useState<ImportReport | null>(null);
  const [importErr, setImportErr] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const [writing, setWriting] = useState(false);
  const [batchPwd, setBatchPwd] = useState("");
  const [pwdCopied, setPwdCopied] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  // 换文件后上一轮的校验结果作废：只认最新一次请求的回填，不拿旧数冒充本轮
  const checkSeq = useRef(0);

  const [activeTab, setActiveTab] = useRouteTab("masterdata");
  const userView = useDirectoryView(users, (user, query, filters) =>
    (!query || [user.display_name, user.username, user.email ?? ""].some((value) => value.toLowerCase().includes(query))) &&
    (!filters.role || filters.role === ALL || user.role === filters.role) &&
    (!filters.team || filters.team === ALL || (filters.team === NO_TEAM ? user.team_id == null : String(user.team_id) === filters.team)) &&
    (!filters.status || filters.status === ALL || String(user.status) === filters.status), 5);
  const teamView = useDirectoryView(teams, (team, query, filters) =>
    (!query || [team.name, team.leader ?? "", team.note ?? ""].some((value) => value.toLowerCase().includes(query))) &&
    (!filters.status || filters.status === ALL || String(team.status) === filters.status), 10);
  // 与团队那一栏同一套筛选（搜索命中名称/负责人/备注 + 状态），只是没有内置行要说的那些事
  const projectView = useDirectoryView(projects, (project, query, filters) =>
    (!query || [project.name, project.leader ?? "", project.note ?? ""].some((value) => value.toLowerCase().includes(query))) &&
    (!filters.status || filters.status === ALL || String(project.status) === filters.status), 10);
  const statusOptions = [{ value: ALL, label: "全部状态" }, { value: "1", label: "启用" }, { value: "0", label: "停用" }];

  // silent=true 用于改动后的局部刷新：不清空页面、不显示首屏加载态
  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const [t, p, u] = await Promise.all([fetchTeams(), fetchProjects(), fetchUsers()]);
      peopleCache = { teams: t, projects: p, users: u };
      setTeams(t);
      setProjects(p);
      setUsers(u);
      if (!silent) setLoadErr(null);
    } catch (e) {
      const text = e instanceof Error ? e.message : "数据加载失败";
      if (silent) throw new ApiError(0, text);
      setLoadErr(text);
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => {
    load(peopleCache !== null).catch(() => undefined);
  }, [load]);

  // 派生列（成员数 / VM 数量）与状态由后端计算，改动后统一重新拉取
  // rowKey 传了就是"行内操作"——只锁那一行；不传是弹窗里的提交，遮罩已经盖住后面，用整页 busy
  async function run(action: () => Promise<unknown>, okText: string, rowKey?: string): Promise<boolean> {
    if (rowKey) setBusyKey(rowKey);
    else setBusy(true);
    try {
      await action();
      await load(true);
      show("ok", okText);
      return true;
    } catch (e) {
      const detail = e instanceof ApiError ? e.message : "操作失败，请稍后重试";
      show("err", detail);
      const hit = SERVER_FIELD_HINTS.find((h) => h.re.test(detail));
      if (hit?.form === "user") setSrvErr({ form: "user", field: hit.field, msg: detail });
      else if (hit?.form === "team") setSrvErr({ form: "team", field: hit.field, msg: detail });
      else if (hit?.form === "project") setSrvErr({ form: "project", field: hit.field, msg: detail });
      else setSrvErr(null);
      return false;
    } finally {
      if (rowKey) setBusyKey(null);
      else setBusy(false);
    }
  }

  const teamErrs = teamErrors(teamDraft);
  const editingProject = projectDlg.id != null ? projects.find((x) => x.id === projectDlg.id) : undefined;
  const projectErrs = projectErrors(projectDraft, editingProject);
  const userErrs = userErrors(userDraft, userDlg.id != null);
  const pwdErrs = pwdErrors(pwd1, pwd2);
  // 后端定位到字段的错误直接显示，不受 touched/submitted 门控——用户可能就是按 Enter 提交的，没碰过失焦
  const teamErr = (k: keyof TeamDraft) =>
    (srvErr?.form === "team" && srvErr.field === k ? srvErr.msg : ((teamSeen.touched[k] || teamSeen.submitted) && teamErrs[k]) || "");
  const projectErr = (k: keyof ProjectDraft) =>
    (srvErr?.form === "project" && srvErr.field === k ? srvErr.msg : ((projectSeen.touched[k] || projectSeen.submitted) && projectErrs[k]) || "");
  const userErr = (k: keyof UserDraft) =>
    (srvErr?.form === "user" && srvErr.field === k ? srvErr.msg : ((userSeen.touched[k] || userSeen.submitted) && userErrs[k]) || "");
  const pwdErr = (k: "password" | "confirm") => ((pwdSeen.touched[k] || pwdSeen.submitted) && pwdErrs[k]) || "";
  const markTeam = (k: string) => setTeamSeen((s) => ({ ...s, touched: { ...s.touched, [k]: true } }));
  const markProject = (k: string) => setProjectSeen((s) => ({ ...s, touched: { ...s.touched, [k]: true } }));
  const markUser = (k: string) => setUserSeen((s) => ({ ...s, touched: { ...s.touched, [k]: true } }));
  const markPwd = (k: string) => setPwdSeen((s) => ({ ...s, touched: { ...s.touched, [k]: true } }));
  const freshSeen = () => ({ touched: {}, submitted: false });

  const openTeam = (t?: TeamRow) => {
    setTeamDraft(
      t
        ? {
            name: t.name,
            leaderUserId: t.leader_user_id != null ? String(t.leader_user_id) : NO_LEADER,
            note: t.note ?? "",
          }
        : emptyTeam,
    );
    setTeamSeen(freshSeen());
    setSrvErr(null);
    setTeamDlg({ open: true, id: t?.id ?? null });
  };

  async function saveTeam() {
    if (Object.keys(teamErrs).length) {
      setTeamSeen((s) => ({ ...s, submitted: true }));
      show("err", "请先修正表单中标红的项");
      return;
    }
    const payload = {
      name: teamDraft.name.trim(),
      leader_user_id: teamDraft.leaderUserId === NO_LEADER ? null : Number(teamDraft.leaderUserId),
      note: teamDraft.note.trim(),
    };
    const ok = await run(
      () => (teamDlg.id != null ? updateTeam(teamDlg.id, payload) : createTeam(payload)),
      teamDlg.id != null ? "团队已更新" : `团队「${teamDraft.name.trim()}」已创建`,
    );
    if (ok) setTeamDlg({ open: false, id: null });
  }

  const openProject = (p?: ProjectRow) => {
    setProjectDraft(
      p
        ? {
            name: p.name,
            leaderUserId: p.leader_user_id != null && p.member_ids.includes(p.leader_user_id)
              ? String(p.leader_user_id)
              : NO_LEADER,
            note: p.note ?? "",
          }
        : emptyProject,
    );
    setProjectSeen(freshSeen());
    setSrvErr(null);
    setProjectDlg({ open: true, id: p?.id ?? null });
  };

  async function saveProject() {
    if (Object.keys(projectErrs).length) {
      setProjectSeen((s) => ({ ...s, submitted: true }));
      show("err", "请先修正表单中标红的项");
      return;
    }
    const payload = {
      name: projectDraft.name.trim(),
      leader_user_id: projectDraft.leaderUserId === NO_LEADER ? null : Number(projectDraft.leaderUserId),
      note: projectDraft.note.trim(),
    };
    const ok = await run(
      () => (projectDlg.id != null ? updateProject(projectDlg.id, payload) : createProject(payload)),
      projectDlg.id != null ? "项目已更新" : `项目「${projectDraft.name.trim()}」已创建`,
    );
    if (ok) setProjectDlg({ open: false, id: null });
  }

  const editingTeam = teamDlg.id != null ? teams.find((x) => x.id === teamDlg.id) : undefined;
  // 成员清单只按 team_id 过滤已拉到的用户，不另发请求；存 id 而非行对象，刷新后弹窗内容跟着更新
  const membersTeam = teams.find((x) => x.id === membersDlg.id);
  const members = membersTeam ? users.filter((u) => u.team_id === membersTeam.id) : [];
  // 能否维护成员由后端判定（管理员 / 在任负责人），前端只按 can_manage 决定要不要给入口
  const canManageMembers = membersTeam?.can_manage === true;
  // 候选：启用、非内置、不在本团队；负责人只能收编未归属的人，跨团队调整是管理员的活（与后端 403 同口径）
  const addCandidates = membersTeam
    ? users.filter(
        (u) =>
          u.team_id !== membersTeam.id &&
          u.pinned !== 1 &&
          u.status === 1 &&
          (isAdmin || u.team_id === null),
      )
    : [];

  function openMembers(t: TeamRow) {
    setAdding(false);
    setMemberQ("");
    setCandidateQ("");
    setMembersDlg({ open: true, id: t.id });
  }

  function closeMembers() {
    setAdding(false);
    setMemberQ("");
    setCandidateQ("");
    setMembersDlg({ open: false, id: null });
  }

  async function addMember(user: UserRow) {
    if (!membersTeam) return;
    await run(() => addTeamMember(membersTeam.id, user.id), `${user.display_name} 已加入「${membersTeam.name}」`, `member-${user.id}`);
  }

  async function removeMember(user: UserRow) {
    if (!membersTeam) return;
    await run(() => removeTeamMember(membersTeam.id, user.id), `${user.display_name} 已移出「${membersTeam.name}」`, `member-${user.id}`);
  }

  // 项目成员：与团队唯一的结构差别是关系表在成员侧（一人可在多个项目），所以名单只能读后端摊好的
  // member_ids，不能按 users.team_id 那样反查；候选也不再问"你有没有归属"——加入一个项目不会让人
  // 离开另一个项目，没有挖人这回事，闸门只剩启用 + 非内置（与后端 add_project_member 同口径）。
  const membersProject = projects.find((x) => x.id === projectMembersDlg.id);
  const projectMembers = membersProject
    ? users.filter((u) => membersProject.member_ids.includes(u.id))
    : [];
  const canManageProjectMembers = membersProject?.can_manage === true;
  const projectAddCandidates = membersProject
    ? users.filter(
        (u) =>
          u.pinned !== 1 &&
          u.status === 1 &&
          !membersProject.member_ids.includes(u.id),
      )
    : [];

  function openProjectMembers(p: ProjectRow) {
    setAddingProject(false);
    setProjectMemberQ("");
    setProjectCandidateQ("");
    setProjectMembersDlg({ open: true, id: p.id });
  }

  function closeProjectMembers() {
    setAddingProject(false);
    setProjectMemberQ("");
    setProjectCandidateQ("");
    setProjectMembersDlg({ open: false, id: null });
  }

  async function addToProject(user: UserRow) {
    if (!membersProject) return;
    await run(() => addProjectMember(membersProject.id, user.id), `${user.display_name} 已加入项目「${membersProject.name}」`, `member-${user.id}`);
  }

  async function removeFromProject(user: UserRow) {
    if (!membersProject) return;
    await run(() => removeProjectMember(membersProject.id, user.id), `${user.display_name} 已移出项目「${membersProject.name}」`, `member-${user.id}`);
  }

  const editingUser = userDlg.id != null ? users.find((x) => x.id === userDlg.id) : undefined;
  const teamPinned = editingTeam?.pinned === 1;
  const userPinned = editingUser?.pinned === 1;

  // 负责人候选：启用用户全部可选，不限本团队；已卸任/被禁用的当前负责人仍留在选项里，避免编辑时丢值
  const leaderChoices = users.filter(
    (u) => u.status === 1 || String(u.id) === teamDraft.leaderUserId,
  );
  // 内置团队必须留一名负责人（锚点行不能没人管）；历史数据里真为空时仍给出口，免得编辑弹窗显示不出来
  const leaderOptions: PickerOption[] = [
    ...(!(teamPinned && editingTeam?.leader_user_id != null)
      ? [{ value: NO_LEADER, label: "未设置", keywords: "未设置 none 无" }]
      : []),
    ...leaderChoices.map((u) => ({
      value: String(u.id),
      label: u.display_name,
      sub: u.username,
      hint: `${u.team_name ?? "未归属"}${u.status === 1 ? "" : " · 禁用"}`,
      keywords: `${u.display_name} ${u.username} ${u.team_name ?? "未归属"}`,
    })),
  ];

  // 这个人当下所在的全部项目：候选行要说清"加进来会重复吗、已经在几个项目里了"，
  // 多值一律全摊不省略。名单就在 projects[].member_ids 里，不再发一次请求。
  const projectNamesOf = (id: number) => {
    const names = projects.filter((p) => p.member_ids.includes(id)).map((p) => p.name);
    return names.length ? names.join("、") : "未加入项目";
  };

  // 负责人只能从本项目在册成员中挑；当前成员即使已禁用也保留原值，避免编辑其它栏时丢负责人。
  const projectLeaderOptions: PickerOption[] = [
    ...(editingProject ? [{ value: NO_LEADER, label: "未设置", keywords: "未设置 none 无" }] : []),
    ...users
      .filter((u) =>
        editingProject?.member_ids.includes(u.id) &&
        (u.status === 1 || String(u.id) === projectDraft.leaderUserId),
      )
      .map((u) => ({
        value: String(u.id),
        label: u.display_name,
        sub: u.username,
        hint: `${projectNamesOf(u.id)}${u.status === 1 ? "" : " · 禁用"}`,
        keywords: `${u.display_name} ${u.username} ${projectNamesOf(u.id)}`,
      })),
  ];

  // 所属团队候选：启用团队 + 当前所在团队（停用也留着，否则编辑会丢值）
  const teamOptions: PickerOption[] = [
    { value: NO_TEAM, label: "未归属", keywords: "未归属 none 无" },
    ...teams
      .filter((t) => t.status === 1 || String(t.id) === userDraft.team_id)
      .map((t) => ({
        value: String(t.id),
        label: t.name,
        sub: t.leader ?? "",
        hint: `${t.members} 人${t.status === 1 ? "" : " · 停用"}`,
        keywords: `${t.name} ${t.leader ?? ""}`,
      })),
  ];

  const openUser = (u?: UserRow) => {
    setUserDraft(
      u
        ? {
            username: u.username,
            display_name: u.display_name,
            email: u.email ?? "",
            password: "",
            role: u.role,
            team_id: u.team_id != null ? String(u.team_id) : NO_TEAM,
          }
        : emptyUser,
    );
    setUserSeen(freshSeen());
    setSrvErr(null);
    setUserDlg({ open: true, id: u?.id ?? null });
  };

  async function saveUser() {
    if (Object.keys(userErrs).length) {
      setUserSeen((s) => ({ ...s, submitted: true }));
      show("err", "请先修正表单中标红的项");
      return;
    }
    const name = userDraft.display_name.trim();
    const ok = await run(() => {
      const team_id = userDraft.team_id === NO_TEAM ? null : Number(userDraft.team_id);
      return userDlg.id != null
        ? updateUser(userDlg.id, { display_name: name, email: userDraft.email.trim(), role: userDraft.role, team_id })
        : createUser({ ...userDraft, display_name: name, email: userDraft.email.trim(), username: userDraft.username.trim(), team_id });
    }, userDlg.id != null ? "用户已更新" : `用户「${name}」已创建`);
    if (ok) setUserDlg({ open: false, id: null });
  }

  function openImport() {
    checkSeq.current += 1;
    setImportFile(null);
    setImportReport(null);
    setImportErr(null);
    setChecking(false);
    setWriting(false);
    setBatchPwd("");
    setPwdCopied(false);
    setImportOpen(true);
  }

  function closeImport() {
    // 写入途中不许关：200 行落库后页面还当"没发生"，比谁都更不知道现状
    if (writing) return;
    checkSeq.current += 1;
    setImportOpen(false);
  }

  async function pickFile(file: File) {
    const seq = ++checkSeq.current;
    setImportFile(file);
    setImportReport(null);
    setImportErr(null);
    setChecking(true);
    try {
      const report = await validateUserImport(file);
      if (seq === checkSeq.current) setImportReport(report);
    } catch (e) {
      if (seq === checkSeq.current) {
        setImportErr(e instanceof ApiError ? e.message : "校验失败，请稍后重试");
      }
    } finally {
      if (seq === checkSeq.current) setChecking(false);
    }
  }

  async function submitImport() {
    if (!importFile || batchPwd.length < 6) return;
    setWriting(true);
    try {
      const report = await runUserImport(importFile, batchPwd);
      if (report.ok) {
        show("ok", `已批量新建 ${report.count} 个账号`);
        setImportOpen(false);
        checkSeq.current += 1;
        await load(true);
        return;
      }
      // 确认那一下重跑校验，可能刚好有人建了同名：把新清单摊开，不落库任何一行
      setImportReport(report);
    } catch (e) {
      setImportErr(e instanceof ApiError ? e.message : "批量新建失败，请稍后重试");
    } finally {
      setWriting(false);
    }
  }

  async function copyBatchPwd() {
    await copyText(batchPwd);
    setPwdCopied(true);
    setTimeout(() => setPwdCopied(false), 2000);
  }

  const openPwd = (u: UserRow) => {
    setPwd1("");
    setPwd2("");
    setPwdSeen(freshSeen());
    setPwdDlg({ open: true, user: u });
  };

  async function savePwd() {
    if (Object.keys(pwdErrs).length) {
      setPwdSeen((s) => ({ ...s, submitted: true }));
      show("err", "请检查新密码填写是否正确");
      return;
    }
    const account = pwdDlg.user!.username;
    const ok = await run(() => resetPassword(pwdDlg.user!.id, pwd1), `已重置「${account}」的密码，请当面告知新密码`);
    if (ok) setPwdDlg({ open: false, user: null });
  }

  async function confirmDelete() {
    if (!pending) return;
    // 三类对象各走自己的接口与措辞：kind 只有这三档，不在此兜底
    const isProject = pending.kind === "project";
    const ok = await run(
      () =>
        pending.kind === "team"
          ? deleteTeam(pending.id)
          : isProject
            ? deleteProject(pending.id)
            : deleteUser(pending.id),
      pending.kind === "team" ? "团队已删除" : isProject ? "项目已删除" : "用户已删除",
    );
    if (ok) setPending(null);
  }

  return (
    <div className="masterdata-directory">
      <ToastHost items={toasts} onClose={dismiss} />
      <DirectoryStatistics users={users} teams={teams} loading={loading} unavailable={!!loadErr && teams.length === 0 && users.length === 0} />
      {loadErr && <Alert variant="destructive"><AlertDescription><div className="flex w-full items-center justify-between gap-3"><span>{loadErr}</span><Button variant="outline" size="sm" onClick={() => load()}>重试</Button></div></AlertDescription></Alert>}
      <Tabs value={activeTab} onValueChange={setActiveTab} activationMode="manual" className="directory-panel">
        <TabsList variant="line" className="directory-tabs" aria-label="用户、团队与项目管理">
          <TabsTrigger value="users"><Users />用户档案</TabsTrigger>
          <TabsTrigger value="teams"><Users />团队管理</TabsTrigger>
          <TabsTrigger value="projects"><FolderKanban />项目管理</TabsTrigger>
        </TabsList>
        <TabsContent value="users" className="directory-tab-content directory-tab-content--users" aria-busy={loading}>
          <div className="directory-toolbar">
            <div className="directory-toolbar-filters">
              <DirectorySearch value={userView.search} onChange={userView.setSearch} placeholder="搜索姓名、账号、邮箱..." />
              <DirectoryFilter label="角色筛选" value={userView.filters.role ?? ALL} onChange={(value) => userView.setFilter("role", value)} options={[{ value: ALL, label: "全部角色" }, ...ROLES]} />
              <DirectoryFilter label="团队筛选" value={userView.filters.team ?? ALL} onChange={(value) => userView.setFilter("team", value)} options={[{ value: ALL, label: "全部团队" }, { value: NO_TEAM, label: "未分配团队" }, ...teams.map((team) => ({ value: String(team.id), label: team.name }))]} />
              <DirectoryFilter label="用户状态筛选" value={userView.filters.status ?? ALL} onChange={(value) => userView.setFilter("status", value)} options={statusOptions} />
            </div>
            <div className="directory-toolbar-end"><span className="directory-result-count" aria-live="polite">{loading || loadErr ? "—" : "共 " + userView.total + " 条"}</span>
            {isAdmin && (
              <div className="directory-toolbar-actions">
                <Button
                  variant="outline"
                  size="sm"
                  className="directory-toolbar-button"
                  disabled={busy || loading}
                  onClick={() => run(() => downloadUserTemplate(), "模板已下载，按列填好后导入")}
                >
                  <Download className="mr-1 h-3 w-3" /> 下载模板
                </Button>
                <Button variant="outline" size="sm" className="directory-toolbar-button" disabled={busy || loading} onClick={openImport}>
                  <Upload className="mr-1 h-3 w-3" /> 批量导入
                </Button>
                <Button size="sm" className="directory-toolbar-button" disabled={loading} onClick={() => openUser()}>
                  <Plus className="mr-1 h-3 w-3" /> 新增用户
                </Button>
              </div>
            )}
            </div>
          </div>
          <Table className="directory-table directory-table--users" aria-label="用户档案">
            <TableHeader>
              <TableRow className="bg-slate-50">
                <TableHead className="directory-table-heading">用户</TableHead>
                <TableHead className="directory-table-heading">邮箱</TableHead>
                <TableHead className="directory-table-heading">角色</TableHead>
                <TableHead className="directory-table-heading">所属团队</TableHead>
                <TableHead className="directory-table-heading">最近登录</TableHead>
                <TableHead className="directory-table-heading">状态</TableHead>
                {isAdmin && <TableHead className="directory-table-heading text-right">操作</TableHead>}
              </TableRow>
            </TableHeader>
            <TableBody>
              {loading ? <TableSkeleton rows={5} cols={isAdmin ? 7 : 6} /> : null}
              {!loading && userView.total === 0 && <TableRow><TableCell colSpan={isAdmin ? 7 : 6}>
                <Empty><EmptyHeader><EmptyTitle>{loadErr ? "数据加载失败" : userView.hasFilters ? "没有符合条件的用户" : "暂无用户"}</EmptyTitle><EmptyDescription>{loadErr ? "请点击上方重试，重新获取数据。" : userView.hasFilters ? "请调整搜索词或筛选条件。" : "新增用户或批量导入后，用户档案将在这里显示。"}</EmptyDescription></EmptyHeader>
                  {userView.hasFilters && <Button variant="outline" size="sm" onClick={userView.clear}>清空筛选</Button>}
                </Empty>
              </TableCell></TableRow>}
            
              {userView.rows.map((u) => (
                <TableRow key={u.id} className="hover:bg-slate-50">
                  <TableCell>
                    <div className="directory-user">
                      <span className="directory-avatar" aria-hidden="true">{Array.from(u.display_name || u.username)[0]}</span>
                      <div><div className="directory-user-name">{u.display_name || u.username}{u.pinned === 1 && <BuiltinBadge />}</div><div className="directory-user-account">{u.username}</div></div>
                    </div>
                  </TableCell>
                  <TableCell className="text-slate-700">{u.email || <span className="text-slate-400">未登记</span>}</TableCell>
                  <TableCell>
                    <Badge variant="outline" className={cn("directory-role", u.role === "admin" && "directory-role--admin")}>
                      {u.role_label}
                    </Badge>
                  </TableCell>
                  <TableCell className="text-slate-600">{u.team_name ?? "-"}</TableCell>
                  <TableCell className="text-slate-600" title={u.last_login_ip ? `来源 ${u.last_login_ip}` : undefined}>
                    {loginTime(u.last_login_at)}
                  </TableCell>
                  <TableCell>
                    <DirectoryStatus status={u.status} />
                  </TableCell>
                  {isAdmin && (
                    <TableCell className="text-right">
                      <div className="flex justify-end gap-1">
                        <DirectoryAction variant="ghost" size="sm" className={actionBtn} disabled={busyKey === `user-${u.id}`} title="编辑" aria-label="编辑" onClick={() => openUser(u)}>
                          <SquarePen className="h-3.5 w-3.5" />
                        </DirectoryAction>
                        <DirectoryAction variant="ghost" size="sm" className={actionBtn} disabled={busyKey === `user-${u.id}`} title="密码管理" aria-label="密码管理" onClick={() => openPwd(u)}>
                          <KeyRound className="h-3 w-3" />
                        </DirectoryAction>
                        {u.pinned !== 1 && (
                          <>
                            <DirectoryAction
                              variant="ghost"
                              size="sm"
                              className={actionBtn}
                              disabled={busyKey === `user-${u.id}`}
                              title={u.status === 1 ? "停用" : "启用"}
                              aria-label={u.status === 1 ? "停用" : "启用"}
                              onClick={() => run(() => setUserStatus(u.id, u.status === 1 ? 0 : 1), `账号「${u.username}」已${u.status === 1 ? "禁用" : "启用"}`, `user-${u.id}`)}
                            >
                              <StatusActionIcon enabled={u.status === 1} busy={busyKey === `user-${u.id}`} />
                            </DirectoryAction>
                            <DirectoryAction
                              variant="ghost"
                              size="sm"
                              className={`${actionBtn} text-rose-600 hover:bg-rose-50`}
                              disabled={busyKey === `user-${u.id}`}
                              title={u.role === "admin" ? "删除后需保证仍有其他系统管理员" : "删除用户"}
                              aria-label="删除"
                              onClick={() =>
                                setPending({
                                  kind: "user",
                                  id: u.id,
                                  label: `用户「${u.display_name}（${u.username}）」`,
                                  hint:
                                    "删除后其站内通知一并清除，台账中的归属人与录入人将置空；历史审计按用户名保留。" +
                                    (() => {
                                      const led = teams.filter((t) => t.leader_user_id === u.id);
                                      return led.length
                                        ? `他同时是「${led.map((t) => t.name).join("、")}」的负责人，删除后这些团队的负责人会变为未设置。`
                                        : "";
                                    })(),
                                })
                              }
                            >
                              <Trash2 className="h-3 w-3" />
                            </DirectoryAction>
                          </>
                        )}
                      </div>
                    </TableCell>
                  )}
                </TableRow>
              ))}
            </TableBody>
          </Table>

          {!loading && !loadErr && <DirectoryPagination {...userView} />}
        </TabsContent>
        <TabsContent value="teams" className="directory-tab-content" aria-busy={loading}>
          <div className="directory-toolbar">
            <div className="directory-toolbar-filters">
              <DirectorySearch value={teamView.search} onChange={teamView.setSearch} placeholder="搜索团队名称、负责人、备注..." />
              <DirectoryFilter label="团队状态筛选" value={teamView.filters.status ?? ALL} onChange={(value) => teamView.setFilter("status", value)} options={statusOptions} />
            </div>
            <div className="directory-toolbar-end"><span className="directory-result-count" aria-live="polite">{loading || loadErr ? "—" : "共 " + teamView.total + " 条"}</span>
              {isAdmin && <Button size="sm" className="directory-toolbar-button" disabled={loading} onClick={() => openTeam()}><Plus data-icon="inline-start" />新增团队</Button>}
            </div>
          </div>
            <Table className="directory-table directory-table--teams" aria-label="团队清单">
              <TableHeader>
                <TableRow className="bg-slate-50">
                  <TableHead className="directory-table-heading">团队名称</TableHead>
                  <TableHead className="directory-table-heading">负责人</TableHead>
                  <TableHead className="directory-table-heading">成员数</TableHead>
                  <TableHead className="directory-table-heading">VM 数量</TableHead>
                  <TableHead className="directory-table-heading">状态</TableHead>
                  <TableHead className="directory-table-heading">备注</TableHead>
                  {isAdmin && <TableHead className="directory-table-heading text-right">操作</TableHead>}
                </TableRow>
              </TableHeader>
              <TableBody>
              {loading ? <TableSkeleton rows={5} cols={isAdmin ? 7 : 6} /> : null}
              {!loading && teamView.total === 0 && <TableRow><TableCell colSpan={isAdmin ? 7 : 6}>
                <Empty><EmptyHeader><EmptyTitle>{loadErr ? "数据加载失败" : teamView.hasFilters ? "没有符合条件的团队" : "暂无团队"}</EmptyTitle><EmptyDescription>{loadErr ? "请点击上方重试，重新获取数据。" : teamView.hasFilters ? "请调整搜索词或筛选条件。" : "新增团队后，可在这里维护负责人、成员和资产归属。"}</EmptyDescription></EmptyHeader>
                  {teamView.hasFilters && <Button variant="outline" size="sm" onClick={teamView.clear}>清空筛选</Button>}
                </Empty>
              </TableCell></TableRow>}
            
                {teamView.rows.map((t) => (
                  <TableRow key={t.id} className="hover:bg-slate-50">
                    <TableCell>
                      {t.name}
                      {t.pinned === 1 && <BuiltinBadge className="ml-2" />}
                    </TableCell>
                    <TableCell className="text-slate-700">
                      {t.leader ?? <span className="text-slate-400">未设置</span>}
                    </TableCell>
                    <TableCell className="relative p-0">
                      {t.members > 0 || t.can_manage ? (
                        // 绝对定位铺满整格：td 高度由同行其他单元格撑起，h-full 在 table-cell 里不生效，
                        // 只包住数字的小按钮容易被当成不可点，所以命中区域就是这一格。
                        // 空团队只要可维护成员就该有入口，否则负责人没法往里加第一个人。
                        <button
                          type="button"
                          title="查看成员"
                          onClick={() => openMembers(t)}
                          className="absolute inset-0 flex items-center gap-1.5 px-3 text-left text-slate-600 transition-colors hover:bg-slate-100 hover:text-slate-900"
                        >
                          <Users className="h-3 w-3 shrink-0 text-slate-400" />
                          {t.members}
                        </button>
                      ) : (
                        <div className="absolute inset-0 flex items-center gap-1.5 px-3 text-slate-400">
                          <Users className="h-3 w-3 shrink-0 text-slate-300" />
                          0
                        </div>
                      )}
                    </TableCell>
                    <TableCell className="directory-vm-count">{t.vm_count}</TableCell>
                    <TableCell>
                      <DirectoryStatus status={t.status} />
                    </TableCell>
                    <TableCell className="text-slate-600">
                      {t.note ? (
                        <div className="directory-team-note" title={t.note}>
                          {t.note}
                        </div>
                      ) : (
                        <span className="text-slate-300">—</span>
                      )}
                    </TableCell>
                    {isAdmin && (
                      <TableCell className="text-right">
                        <div className="flex justify-end gap-1">
                          <DirectoryAction variant="ghost" size="sm" className={actionBtn} disabled={busyKey === `team-${t.id}`} title="编辑" aria-label="编辑" onClick={() => openTeam(t)}>
                            <SquarePen className="h-3.5 w-3.5" />
                          </DirectoryAction>
                          {t.pinned !== 1 && (
                            <>
                              <DirectoryAction
                                variant="ghost"
                                size="sm"
                                className={actionBtn}
                                disabled={busyKey === `team-${t.id}`}
                                title={t.status === 1 ? "停用" : "启用"}
                                aria-label={t.status === 1 ? "停用" : "启用"}
                                onClick={() => run(() => setTeamStatus(t.id, t.status === 1 ? 0 : 1), `团队「${t.name}」已${t.status === 1 ? "停用" : "启用"}`, `team-${t.id}`)}
                              >
                                <StatusActionIcon enabled={t.status === 1} busy={busyKey === `team-${t.id}`} />
                              </DirectoryAction>
                              <DirectoryAction
                                variant="ghost"
                                size="sm"
                                className={`${actionBtn} text-rose-600 hover:bg-rose-50`}
                                disabled={busyKey === `team-${t.id}`}
                                title={t.members > 0 ? `删除后 ${t.members} 名成员将失去归属` : "删除团队"}
                                aria-label="删除"
                                onClick={() =>
                                  setPending({
                                    kind: "team",
                                    id: t.id,
                                    label: `团队「${t.name}」`,
                                    hint: t.members > 0
                                      ? `删除后 ${t.members} 名成员将失去归属；台账中的团队归属按名称保留历史记录。`
                                      : "该团队暂无成员，可安全删除。",
                                  })
                                }
                              >
                                <Trash2 className="h-3 w-3" />
                              </DirectoryAction>
                            </>
                          )}
                        </div>
                      </TableCell>
                    )}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          {!loading && !loadErr && <DirectoryPagination {...teamView} />}
        </TabsContent>
        <TabsContent value="projects" className="directory-tab-content" aria-busy={loading}>
          <div className="directory-toolbar">
            <div className="directory-toolbar-filters">
              <DirectorySearch value={projectView.search} onChange={projectView.setSearch} placeholder="搜索项目名称、负责人、备注..." />
              <DirectoryFilter label="项目状态筛选" value={projectView.filters.status ?? ALL} onChange={(value) => projectView.setFilter("status", value)} options={statusOptions} />
            </div>
            <div className="directory-toolbar-end"><span className="directory-result-count" aria-live="polite">{loading || loadErr ? "—" : "共 " + projectView.total + " 条"}</span>
              {isAdmin && <Button size="sm" className="directory-toolbar-button" disabled={loading} onClick={() => openProject()}><Plus data-icon="inline-start" />新增项目</Button>}
            </div>
          </div>
            <Table className="directory-table directory-table--projects" aria-label="项目清单">
              <TableHeader>
                <TableRow className="bg-slate-50">
                  <TableHead className="directory-table-heading">项目名称</TableHead>
                  <TableHead className="directory-table-heading">负责人</TableHead>
                  <TableHead className="directory-table-heading">成员数</TableHead>
                  <TableHead className="directory-table-heading">VM 数量</TableHead>
                  <TableHead className="directory-table-heading">状态</TableHead>
                  <TableHead className="directory-table-heading">备注</TableHead>
                  {isAdmin && <TableHead className="directory-table-heading text-right">操作</TableHead>}
                </TableRow>
              </TableHeader>
              <TableBody>
              {loading ? <TableSkeleton rows={5} cols={isAdmin ? 7 : 6} /> : null}
              {!loading && projectView.total === 0 && <TableRow><TableCell colSpan={isAdmin ? 7 : 6}>
                <Empty><EmptyHeader><EmptyTitle>{loadErr ? "数据加载失败" : projectView.hasFilters ? "没有符合条件的项目" : "暂无项目"}</EmptyTitle><EmptyDescription>{loadErr ? "请点击上方重试，重新获取数据。" : projectView.hasFilters ? "请调整搜索词或筛选条件。" : "新增项目后，可在这里维护负责人与跨团队的成员名单。"}</EmptyDescription></EmptyHeader>
                  {projectView.hasFilters && <Button variant="outline" size="sm" onClick={projectView.clear}>清空筛选</Button>}
                </Empty>
              </TableCell></TableRow>}

                {projectView.rows.map((p) => (
                  <TableRow key={p.id} className="hover:bg-slate-50">
                    <TableCell>{p.name}</TableCell>
                    <TableCell className="text-slate-700">
                      {p.leader ?? <span className="text-slate-400">未设置</span>}
                    </TableCell>
                    <TableCell className="relative p-0">
                      {p.members > 0 || p.can_manage ? (
                        <button
                          type="button"
                          title="查看成员"
                          onClick={() => openProjectMembers(p)}
                          className="absolute inset-0 flex items-center gap-1.5 px-3 text-left text-slate-600 transition-colors hover:bg-slate-100 hover:text-slate-900"
                        >
                          <Users className="h-3 w-3 shrink-0 text-slate-400" />
                          {p.members}
                        </button>
                      ) : (
                        <div className="absolute inset-0 flex items-center gap-1.5 px-3 text-slate-400">
                          <Users className="h-3 w-3 shrink-0 text-slate-300" />
                          0
                        </div>
                      )}
                    </TableCell>
                    <TableCell className="directory-vm-count">{p.vm_count}</TableCell>
                    <TableCell>
                      <DirectoryStatus status={p.status} />
                    </TableCell>
                    <TableCell className="text-slate-600">
                      {p.note ? (
                        <div className="directory-team-note" title={p.note}>
                          {p.note}
                        </div>
                      ) : (
                        <span className="text-slate-300">—</span>
                      )}
                    </TableCell>
                    {isAdmin && (
                      <TableCell className="text-right">
                        <div className="flex justify-end gap-1">
                          <DirectoryAction variant="ghost" size="sm" className={actionBtn} disabled={busyKey === `project-${p.id}`} title="编辑" aria-label="编辑" onClick={() => openProject(p)}>
                            <SquarePen className="h-3.5 w-3.5" />
                          </DirectoryAction>
                          <DirectoryAction
                            variant="ghost"
                            size="sm"
                            className={actionBtn}
                            disabled={busyKey === `project-${p.id}`}
                            title={p.status === 1 ? "停用" : "启用"}
                            aria-label={p.status === 1 ? "停用" : "启用"}
                            onClick={() => run(() => setProjectStatus(p.id, p.status === 1 ? 0 : 1), `项目「${p.name}」已${p.status === 1 ? "停用" : "启用"}`, `project-${p.id}`)}
                          >
                            <StatusActionIcon enabled={p.status === 1} busy={busyKey === `project-${p.id}`} />
                          </DirectoryAction>
                          <DirectoryAction
                            variant="ghost"
                            size="sm"
                            className={`${actionBtn} text-rose-600 hover:bg-rose-50`}
                            disabled={busyKey === `project-${p.id}`}
                            title={p.members > 0 ? `删除后 ${p.members} 名成员将脱离该项目` : "删除项目"}
                            aria-label="删除"
                            onClick={() =>
                              setPending({
                                kind: "project",
                                id: p.id,
                                label: `项目「${p.name}」`,
                                hint: p.members > 0
                                  ? `删除后 ${p.members} 名成员将脱离该项目；成员的档案、团队归属与其他项目都不受影响。`
                                  : "该项目暂无成员，可安全删除。",
                              })
                            }
                          >
                            <Trash2 className="h-3 w-3" />
                          </DirectoryAction>
                        </div>
                      </TableCell>
                    )}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          {!loading && !loadErr && <DirectoryPagination {...projectView} />}
        </TabsContent>
      </Tabs>

      <Dialog open={teamDlg.open} onOpenChange={(o) => !o && setTeamDlg({ open: false, id: null })}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{teamDlg.id != null ? "编辑团队" : "新增团队"}</DialogTitle>
            <DialogDescription className="text-xs">团队信息变更将同步影响台账归属对象候选项</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label className="text-xs">团队名称 *</Label>
                <Input
                  className={cn("h-8 text-xs", errCls(teamErr("name")))}
                  value={teamDraft.name}
                  disabled={teamPinned}
                  onChange={(e) => {
                    setTeamDraft({ ...teamDraft, name: e.target.value });
                    // 改了就重新判，红框不该赖在字段上
                    if (srvErr?.form === "team") setSrvErr(null);
                  }}
                  onBlur={() => markTeam("name")}
                />
                <FieldError msg={teamErr("name")} />
                {teamPinned && <p className="text-[11px] text-slate-400">内置团队名称固定，可修改负责人和备注。</p>}
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs">负责人</Label>
                <EntityPicker
                  options={leaderOptions}
                  value={teamDraft.leaderUserId}
                  onChange={(v) => setTeamDraft({ ...teamDraft, leaderUserId: v })}
                  placeholder="选择用户"
                  searchPlaceholder="搜索姓名、账号或团队"
                  emptyText="没有匹配的用户"
                />
              </div>
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs">备注</Label>
              <Input
                className={cn("h-8 text-xs", errCls(teamErr("note")))}
                value={teamDraft.note}
                onChange={(e) => setTeamDraft({ ...teamDraft, note: e.target.value })}
                onBlur={() => markTeam("note")}
              />
              <FieldError msg={teamErr("note")} />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" size="sm" className="h-8 text-xs" onClick={() => setTeamDlg({ open: false, id: null })}>取消</Button>
            <Button size="sm" className="h-8 text-xs" disabled={busy} onClick={saveTeam}>保存</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={projectDlg.open} onOpenChange={(o) => !o && setProjectDlg({ open: false, id: null })}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{projectDlg.id != null ? "编辑项目" : "新增项目"}</DialogTitle>
            <DialogDescription className="text-xs">项目是跨团队的合作单位，同一个人可以加入多个项目</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label className="text-xs">项目名称 *</Label>
                <Input
                  className={cn("h-8 text-xs", errCls(projectErr("name")))}
                  value={projectDraft.name}
                  onChange={(e) => {
                    setProjectDraft({ ...projectDraft, name: e.target.value });
                    // 改了就重新判，红框不该赖在字段上
                    if (srvErr?.form === "project") setSrvErr(null);
                  }}
                  onBlur={() => markProject("name")}
                />
                <FieldError msg={projectErr("name")} />
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs">负责人</Label>
                <EntityPicker
                  options={projectLeaderOptions}
                  value={projectDraft.leaderUserId}
                  onChange={(v) => setProjectDraft({ ...projectDraft, leaderUserId: v })}
                  placeholder={editingProject ? "选择项目成员" : "添加成员后可设置"}
                  searchPlaceholder="搜索姓名、账号或项目"
                  emptyText={editingProject ? "没有匹配的用户" : "请先添加项目成员"}
                  className={errCls(projectErr("leaderUserId"))}
                />
                <FieldError msg={projectErr("leaderUserId")} />
              </div>
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs">备注</Label>
              <Input
                className={cn("h-8 text-xs", errCls(projectErr("note")))}
                value={projectDraft.note}
                onChange={(e) => setProjectDraft({ ...projectDraft, note: e.target.value })}
                onBlur={() => markProject("note")}
              />
              <FieldError msg={projectErr("note")} />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" size="sm" className="h-8 text-xs" onClick={() => setProjectDlg({ open: false, id: null })}>取消</Button>
            <Button size="sm" className="h-8 text-xs" disabled={busy} onClick={saveProject}>保存</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <MembersDialog
        open={membersDlg.open && membersTeam != null}
        onClose={closeMembers}
        title={membersTeam?.name ?? ""}
        members={members}
        candidates={addCandidates}
        canManage={canManageMembers}
        leaderId={membersTeam?.leader_user_id ?? null}
        memberQ={memberQ}
        onMemberQ={setMemberQ}
        candidateQ={candidateQ}
        onCandidateQ={setCandidateQ}
        adding={adding}
        onToggleAdding={() => setAdding((v) => !v)}
        busy={busy}
        busyKey={busyKey}
        emptyText="该团队暂无成员"
        noteOf={(u) => u.team_name ?? "未归属"}
        onAdd={addMember}
        onRemove={removeMember}
      />

      <MembersDialog
        open={projectMembersDlg.open && membersProject != null}
        onClose={closeProjectMembers}
        title={membersProject?.name ?? ""}
        members={projectMembers}
        candidates={projectAddCandidates}
        canManage={canManageProjectMembers}
        leaderId={membersProject?.leader_user_id ?? null}
        lockLeaderRemoval
        memberQ={projectMemberQ}
        onMemberQ={setProjectMemberQ}
        candidateQ={projectCandidateQ}
        onCandidateQ={setProjectCandidateQ}
        adding={addingProject}
        onToggleAdding={() => setAddingProject((v) => !v)}
        busy={busy}
        busyKey={busyKey}
        emptyText="该项目暂无成员"
        noteOf={(u) => projectNamesOf(u.id)}
        onAdd={addToProject}
        onRemove={removeFromProject}
      />

      <Dialog open={userDlg.open} onOpenChange={(o) => !o && setUserDlg({ open: false, id: null })}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{userDlg.id != null ? "编辑用户" : "新增用户"}</DialogTitle>
            <DialogDescription className="text-xs">邮箱为必填项，用于接收告警与到期提醒；新用户使用此处填写的初始密码登录</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label className="text-xs">姓名 *</Label>
                <Input
                  className={cn("h-8 text-xs", errCls(userErr("display_name")))}
                  value={userDraft.display_name}
                  onChange={(e) => setUserDraft({ ...userDraft, display_name: e.target.value })}
                  onBlur={() => markUser("display_name")}
                />
                <FieldError msg={userErr("display_name")} />
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs">登录账号 *</Label>
                <Input
                  className={cn("h-8 text-xs", errCls(userErr("username")))}
                  placeholder="zhangsan"
                  disabled={userDlg.id != null}
                  value={userDraft.username}
                  onChange={(e) => {
                    setUserDraft({ ...userDraft, username: e.target.value });
                    if (srvErr?.form === "user") setSrvErr(null);
                  }}
                  onBlur={() => markUser("username")}
                />
                <FieldError msg={userErr("username")} />
              </div>
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs">邮箱 *</Label>
              <Input
                type="email"
                placeholder="user@assetrealm.local"
                className={cn("h-8 text-xs", errCls(userErr("email")))}
                value={userDraft.email}
                onChange={(e) => setUserDraft({ ...userDraft, email: e.target.value })}
                onBlur={() => markUser("email")}
              />
              <FieldError msg={userErr("email")} />
            </div>
            {userDlg.id == null && (
              <div className="space-y-1.5">
                <Label className="text-xs">初始密码 *</Label>
                <PwdInput
                  placeholder="至少 6 位"
                  value={userDraft.password}
                  onChange={(v) => setUserDraft({ ...userDraft, password: v })}
                  onBlur={() => markUser("password")}
                  invalid={!!userErr("password")}
                />
                <FieldError msg={userErr("password")} />
              </div>
            )}
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label className="text-xs">角色</Label>
                <Select value={userDraft.role} disabled={userPinned} onValueChange={(v) => setUserDraft({ ...userDraft, role: v })}>
                  <SelectTrigger className="h-8 text-xs"><SelectValue /></SelectTrigger>
                  <SelectContent>{ROLES.map((r) => <SelectItem key={r.value} value={r.value}>{r.label}</SelectItem>)}</SelectContent>
                </Select>
                {userPinned && <p className="text-[11px] text-slate-400">内置初始化账号固定为系统管理员且不可禁用，可修改姓名、邮箱和所属团队。</p>}
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs">所属团队</Label>
                <EntityPicker
                  options={teamOptions}
                  value={userDraft.team_id}
                  onChange={(v) => setUserDraft({ ...userDraft, team_id: v })}
                  placeholder="选择团队"
                  searchPlaceholder="搜索团队名称或负责人"
                  emptyText="没有匹配的团队"
                />
              </div>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" size="sm" className="h-8 text-xs" onClick={() => setUserDlg({ open: false, id: null })}>取消</Button>
            <Button size="sm" className="h-8 text-xs" disabled={busy} onClick={saveUser}>保存</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 批量导入：与新增用户同一只 Dialog 骨架、同样的栅格与按钮尺寸，只是内容换成清单 */}
      <Dialog open={importOpen} onOpenChange={(o) => (o ? setImportOpen(true) : closeImport())}>
        <DialogContent
          className="scroll-slim max-h-[calc(100vh-3rem)] overflow-y-auto sm:max-w-md"
          onEscapeKeyDown={(e) => {
            // 写入途中不许关：Esc 与点遮罩都拦下，免得人以为没成又重发一遍
            if (writing) e.preventDefault();
          }}
          onPointerDownOutside={(e) => {
            if (writing) e.preventDefault();
          }}
        >
          <DialogHeader>
            <DialogTitle>批量导入用户</DialogTitle>
            <DialogDescription className="text-xs">
              一行一个人；口令整批共用一份，不在表格里
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label className="text-xs">Excel 文件 *</Label>
              <div className="flex items-center gap-2">
                <input
                  ref={fileInput}
                  type="file"
                  accept=".xlsx"
                  className="hidden"
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    // 清空 value：同一份文件改完再选也要能触发 onChange
                    e.target.value = "";
                    if (f) void pickFile(f);
                  }}
                />
                <Button
                  variant="outline"
                  size="sm"
                  className="h-8 shrink-0 text-xs"
                  disabled={checking || writing}
                  onClick={() => fileInput.current?.click()}
                >
                  选择文件
                </Button>
                <span className="min-w-0 flex-1 truncate text-xs text-slate-600" title={importFile?.name}>
                  {importFile?.name ?? "未选择文件"}
                </span>
                {checking && (
                  <span className="flex shrink-0 items-center gap-1 text-[11px] text-slate-500">
                    <Loader2 className="h-3 w-3 animate-spin" /> 校验中
                  </span>
                )}
              </div>
            </div>

            <div className="space-y-1.5">
              <Label className="text-xs">整批初始密码 *</Label>
              <div className="flex items-center gap-2">
                <div className="min-w-0 flex-1">
                  <PwdInput
                    placeholder="至少 6 位"
                    value={batchPwd}
                    onChange={setBatchPwd}
                    onBlur={() => undefined}
                    invalid={batchPwd.length > 0 && batchPwd.length < 6}
                  />
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  className="h-8 shrink-0 text-xs"
                  disabled={writing}
                  onClick={() => setBatchPwd(randomPassword())}
                >
                  <RefreshCw className="mr-1 h-3 w-3" /> 随机生成
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  className="h-8 shrink-0 text-xs"
                  disabled={!batchPwd}
                  onClick={() => void copyBatchPwd()}
                >
                  {pwdCopied ? <Check className="mr-1 h-3 w-3" /> : <Copy className="mr-1 h-3 w-3" />}
                  {pwdCopied ? "已复制" : "复制"}
                </Button>
              </div>
              <FieldError msg={batchPwd.length > 0 && batchPwd.length < 6 ? "初始密码至少 6 位" : ""} />
            </div>

            {importErr && <FieldError msg={importErr} />}

            {importReport && importReport.errors.length > 0 && (
              <div className="space-y-1.5">
                <Label className="text-xs">逐行结果（{importReport.errors.length} 行未通过）</Label>
                <ul className="space-y-1 rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
                  {importReport.errors.map((e) => (
                    <li key={e.line}>第 {e.line} 行：{e.message}</li>
                  ))}
                </ul>
              </div>
            )}

            {importReport?.ok && (
              <div className="rounded-md border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs text-emerald-700">
                校验通过，共 {importReport.count} 人可新建
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" size="sm" className="h-8 text-xs" disabled={writing} onClick={closeImport}>
              取消
            </Button>
            <Button
              size="sm"
              className="h-8 text-xs"
              disabled={!importReport?.ok || batchPwd.length < 6 || checking || writing}
              onClick={() => void submitImport()}
            >
              {writing ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : null}
              {writing ? "正在写入" : "确认批量新建"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={pwdDlg.open} onOpenChange={(o) => !o && setPwdDlg({ open: false, user: null })}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>重置密码</DialogTitle>
            <DialogDescription className="text-xs">
              为「{pwdDlg.user?.display_name}（{pwdDlg.user?.username}）」设置新密码，新密码立即生效，请把结果当面告知使用者。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label className="text-xs">新密码 *</Label>
              <PwdInput
                placeholder="至少 6 位"
                value={pwd1}
                onChange={setPwd1}
                onBlur={() => markPwd("password")}
                invalid={!!pwdErr("password")}
              />
              <FieldError msg={pwdErr("password")} />
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs">确认新密码 *</Label>
              <PwdInput
                value={pwd2}
                onChange={setPwd2}
                onBlur={() => markPwd("confirm")}
                invalid={!!pwdErr("confirm")}
              />
              <FieldError msg={pwdErr("confirm")} />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" size="sm" className="h-8 text-xs" onClick={() => setPwdDlg({ open: false, user: null })}>取消</Button>
            <Button size="sm" className="h-8 text-xs" disabled={busy} onClick={savePwd}>确认重置</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={pending != null} onOpenChange={(o) => !o && !busy && setPending(null)}>
        <AlertDialogContent className="sm:max-w-md">
          <AlertDialogHeader>
            <AlertDialogTitle className="text-sm">确认删除{pending?.label}？</AlertDialogTitle>
            <AlertDialogDescription className="text-xs">{pending?.hint}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel className="h-8 text-xs">取消</AlertDialogCancel>
            <AlertDialogAction
              className="h-8 bg-rose-600 text-xs text-white hover:bg-rose-700"
              disabled={busy}
              onClick={(e) => {
                e.preventDefault();
                confirmDelete();
              }}
            >
              删除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
