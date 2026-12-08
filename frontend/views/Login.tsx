import { useState } from "react";
import { Eye, EyeOff, Loader2, Lock, LogIn, ShieldCheck, Target, User, Zap } from "lucide-react";
import { login, type SessionUser } from "@/lib/auth";

interface LoginProps {
  onLogin: (user: SessionUser) => void;
}

const FEATURES = [
  { icon: Zap, title: "自动化采集", desc: "对接 PVE API，拒绝手工记账，秒级同步集群状态" },
  { icon: Target, title: "僵尸机克星", desc: "多维度存活检测，快速定位离线与异常实例" },
  { icon: ShieldCheck, title: "归属权确权", desc: "明确团队/个人归属，杜绝资源滥用与流失" },
];

export default function Login({ onLogin }: LoginProps) {
  const [account, setAccount] = useState("");
  const [password, setPassword] = useState("");
  const [showPwd, setShowPwd] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (loading) return;
    setError(null);
    setLoading(true);
    try {
      const user = await login(account.trim(), password);
      onLogin(user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败，请重试");
      setLoading(false);
    }
  };

  return (
    <div className="relative flex min-h-dvh overflow-hidden bg-slate-50">
      {/* 浅色网格底纹：企业风的一级底噪，比纯色画布多一点层次 */}
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0"
        style={{
          backgroundImage:
            "linear-gradient(rgba(100,116,139,0.06) 1px, transparent 1px), linear-gradient(90deg, rgba(100,116,139,0.06) 1px, transparent 1px)",
          backgroundSize: "44px 44px",
          maskImage: "radial-gradient(70% 70% at 50% 40%, #000 30%, transparent 100%)",
          WebkitMaskImage: "radial-gradient(70% 70% at 50% 40%, #000 30%, transparent 100%)",
        }}
      />

      <section className="relative hidden flex-1 flex-col justify-center px-[8%] lg:flex">
        <div className="flex items-center gap-3.5">
          <img src="/logo-mark.svg" alt="资界 AssetRealm" className="h-12 w-12" />
          <h1 className="text-[28px] font-bold tracking-tight text-slate-900">资界 AssetRealm</h1>
        </div>
        <p className="mt-4 text-[15px] tracking-wide text-slate-500">
          让每一台虚拟机<span className="font-semibold text-[var(--brand)]">有据可查</span>
        </p>
        <ul className="mt-10 max-w-md space-y-5">
          {FEATURES.map(({ icon: Icon, title, desc }) => (
            <li key={title} className="flex items-start gap-3.5">
              <span className="grid h-10 w-10 shrink-0 place-items-center rounded-[calc(var(--radius)+2px)] bg-[var(--brand-soft)] text-[var(--brand)] transition-transform duration-150 ease-out hover:scale-110">
                <Icon className="h-4.5 w-4.5" />
              </span>
              <div>
                <div className="text-[13px] font-semibold text-slate-900">{title}</div>
                <div className="mt-0.5 text-[13px] leading-relaxed text-slate-500">{desc}</div>
              </div>
            </li>
          ))}
        </ul>
      </section>

      <section className="relative flex flex-1 items-center justify-center p-6 lg:flex-none lg:basis-[480px]">
        <form
          onSubmit={submit}
          autoComplete="off"
          className="w-full max-w-[360px] rounded-[calc(var(--radius)+2px)] border border-slate-200 bg-white p-7 shadow-[0_1px_2px_rgba(15,23,42,0.06)]"
        >
          <div className="flex items-center gap-2.5 lg:hidden">
            <img src="/logo-mark.svg" alt="资界 AssetRealm" className="h-9 w-9" />
            <span className="text-[15px] font-semibold tracking-tight text-slate-900">资界 AssetRealm</span>
          </div>
          <div className="mt-4 text-[15px] font-semibold tracking-tight text-slate-900 lg:mt-0">登录控制台</div>
          <div className="mt-1 text-xs text-slate-500">请使用系统管理员分配的账号登录</div>

          <label className="mt-6 block">
            <span className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-slate-500">账号</span>
            <div data-input-frame className="flex items-center gap-2 rounded-md border border-slate-300 bg-white px-3 transition-shadow duration-150">
              <User className="h-4 w-4 shrink-0 text-slate-400" />
              <input
                value={account}
                onChange={(e) => setAccount(e.target.value)}
                placeholder="请输入账号"
                className="h-10 w-full bg-transparent text-sm text-slate-900 outline-none placeholder:text-slate-400"
              />
            </div>
          </label>

          <label className="mt-4 block">
            <span className="mb-1.5 block text-[11px] font-semibold uppercase tracking-wider text-slate-500">密码</span>
            <div data-input-frame className="flex items-center gap-2 rounded-md border border-slate-300 bg-white px-3 transition-shadow duration-150">
              <Lock className="h-4 w-4 shrink-0 text-slate-400" />
              <input
                type={showPwd ? "text" : "password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="请输入密码"
                className="h-10 w-full bg-transparent text-sm text-slate-900 outline-none placeholder:text-slate-400"
              />
              <button type="button" tabIndex={-1} onClick={() => setShowPwd((v) => !v)} className="text-slate-400 transition hover:text-slate-600">
                {showPwd ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </label>

          {error && (
            <div className="mt-4 flex items-center gap-2 rounded-md border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {error}
            </div>
          )}

          <button
            type="submit"
            disabled={loading}
            className="mt-6 flex h-10 w-full items-center justify-center gap-2 rounded-md bg-[var(--brand)] text-sm font-medium text-white shadow-[0_1px_2px_rgba(15,23,42,0.06)] transition-all duration-150 ease-out hover:-translate-y-0.5 hover:bg-[var(--brand-strong)] hover:shadow-[0_4px_12px_rgba(15,23,42,0.08)] active:translate-y-0 active:scale-[0.98] disabled:pointer-events-none disabled:opacity-70"
          >
            {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <LogIn className="h-4 w-4" />}
            {loading ? "验证中…" : "登 录"}
          </button>
        </form>
      </section>
    </div>
  );
}
