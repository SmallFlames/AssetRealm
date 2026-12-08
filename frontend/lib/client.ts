// 统一的接口封装：带 token、401 清会话回登录、后端 detail 转成可直接展示的 ApiError。
import { expireSession, getToken } from "@/lib/auth";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function req<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getToken();
  let res: Response;
  try {
    res = await fetch(`/api${path}`, {
      ...init,
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...init.headers,
      },
    });
  } catch {
    throw new ApiError(0, "无法连接服务器，请确认后端已启动");
  }
  if (res.status === 401) {
    expireSession();
    throw new ApiError(401, "登录已过期，请重新登录");
  }
  const text = await res.text();
  // 解析失败也要报成 ApiError：开发代理超时/后端重启时返回的是非 JSON，
  // 让它抛 SyntaxError 的话，调用方只能显示一句"加载失败"，真实原因就丢了
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    throw new ApiError(res.status, `服务返回了无法解析的内容（HTTP ${res.status}），请稍后重试`);
  }
  if (!res.ok) {
    const detail = (data as { detail?: unknown } | null)?.detail;
    throw new ApiError(res.status, typeof detail === "string" ? detail : `请求失败（${res.status}）`);
  }
  return data as T;
}

// 二进制下载走同一套鉴权与过期处理，但不按 JSON 解析、不涂 Content-Type
export async function downloadBlob(path: string, fallbackName: string): Promise<void> {
  const token = getToken();
  let res: Response;
  try {
    res = await fetch(`/api${path}`, { headers: token ? { Authorization: `Bearer ${token}` } : {} });
  } catch {
    throw new ApiError(0, "无法连接服务器，请确认后端已启动");
  }
  if (res.status === 401) {
    expireSession();
    throw new ApiError(401, "登录已过期，请重新登录");
  }
  if (!res.ok) {
    let detail = "";
    try {
      const body: unknown = await res.json();
      const raw = (body as { detail?: unknown } | null)?.detail;
      detail = typeof raw === "string" ? raw : "";
    } catch {
      detail = "";
    }
    throw new ApiError(res.status, detail || `请求失败（${res.status}）`);
  }
  const name = fileNameFrom(res.headers.get("Content-Disposition"), fallbackName);
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  // 立刻 revoke 会让部分浏览器还没开始下载就拿到空文件
  setTimeout(() => URL.revokeObjectURL(url), 30_000);
}

function fileNameFrom(header: string | null, fallback: string): string {
  const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(header ?? "")?.[1];
  if (utf8) {
    try {
      return decodeURIComponent(utf8.trim());
    } catch {
      return fallback;
    }
  }
  return /filename="([^"]+)"/i.exec(header ?? "")?.[1] || fallback;
}
