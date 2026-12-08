// 前端会话与登录：真实调用后端 /api/auth，token 存 localStorage。
export interface SessionUser {
  username: string;
  display_name: string;
  role: string;
  role_label: string;
}

const TOKEN_KEY = "assetrealm_token";
const USER_KEY = "assetrealm_user";

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function loadSession(): SessionUser | null {
  const token = localStorage.getItem(TOKEN_KEY);
  const raw = localStorage.getItem(USER_KEY);
  if (!token || !raw) return null;
  try {
    return JSON.parse(raw) as SessionUser;
  } catch {
    return null;
  }
}

export function saveSession(token: string, user: SessionUser) {
  localStorage.setItem(TOKEN_KEY, token);
  localStorage.setItem(USER_KEY, JSON.stringify(user));
}

export function clearSession() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
}

export const SESSION_EXPIRED = "assetrealm:session-expired";
export function expireSession() {
  clearSession();
  window.dispatchEvent(new Event(SESSION_EXPIRED));
}

export class LoginError extends Error {}

export async function login(account: string, password: string): Promise<SessionUser> {
  let res: Response;
  try {
    res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ account, password }),
    });
  } catch {
    throw new LoginError("无法连接服务器，请确认后端已启动");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new LoginError((data as { detail?: string }).detail || "账号或密码错误，请核对后重试");
  }
  const { token, user } = data as { token: string; user: SessionUser };
  saveSession(token, user);
  return user;
}

// 校验 token 是否仍有效；返回 true=有效，false=已失效(需登出)，null=后端不可达(保持现状)。
export async function verifySession(): Promise<boolean | null> {
  const token = getToken();
  if (!token) return false;
  let res: Response;
  try {
    res = await fetch("/api/auth/me", { headers: { Authorization: `Bearer ${token}` } });
  } catch {
    return null;
  }
  if (res.ok) return true;
  if (res.status === 401) {
    clearSession();
    return false;
  }
  return null;
}
