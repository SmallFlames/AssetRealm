// crontab 五段表达式的形状检查——只在输入框这一侧挡明显写错的东西。
// 判据与措辞逐条抄自后端 `backend/app/cron.py`，改那边要同时改这里；
// 真正决定能不能存的是后端那一份，"接下来三次是几点"也只有它算。
const FIELDS = [
  { lo: 0, hi: 59, name: "分", hint: "" },
  { lo: 0, hi: 23, name: "时", hint: "" },
  { lo: 1, hi: 31, name: "日", hint: "" },
  { lo: 1, hi: 12, name: "月", hint: "" },
  { lo: 0, hi: 7, name: "周", hint: "（周日写 0 或 7）" },
] as const;

const SHAPE = "写法：* 或 数字 或 起始-结束 或 */步进 或 起始-结束/步进，逗号可并列";

const isDigits = (s: string) => s !== "" && /^\d+$/.test(s);

function parseItem(item: string, lo: number, hi: number, where: string, hint: string): string | null {
  const slash = item.indexOf("/");
  let body = item;
  let step = 1;
  if (slash >= 0) {
    body = item.slice(0, slash);
    const stepText = item.slice(slash + 1);
    if (!isDigits(stepText)) return `${where}的步进要写成正整数`;
    step = Number(stepText);
    if (step < 1) return `${where}的步进至少是 1`;
  }
  let start: number;
  let end: number;
  if (body === "*") {
    start = lo;
    end = hi;
  } else if (body.includes("-")) {
    const dash = body.indexOf("-");
    const head = body.slice(0, dash);
    const tail = body.slice(dash + 1);
    if (!isDigits(head) || !isDigits(tail)) return `${where}的 ${SHAPE}`;
    start = Number(head);
    end = Number(tail);
  } else if (isDigits(body)) {
    start = Number(body);
    end = start;
  } else {
    return `${where}的 ${SHAPE}`;
  }
  for (const value of [start, end]) {
    if (value < lo || value > hi) return `${where}的数值要在 ${lo}~${hi} 之间${hint}`;
  }
  if (start > end) return `${where}的起始要比结束小`;
  return null;
}

/** 写错了给一句中文（与后端措辞一致），没问题返回 null。 */
export function cronError(text: string): string | null {
  const raw = text.trim();
  if (!raw) return "定时表达式不能为空";
  const parts = raw.split(/\s+/);
  if (parts.length !== 5) return "定时表达式要五段：分 时 日 月 周，例如 0 2 * * *";
  for (let i = 0; i < 5; i += 1) {
    const f = FIELDS[i];
    const where = `第 ${i + 1} 段（${f.name}）`;
    if (!parts[i]) return `${where}是空的`;
    for (const item of parts[i].split(",")) {
      const trimmed = item.trim();
      if (!trimmed) return `${where}的逗号前后各要有一段`;
      const bad = parseItem(trimmed, f.lo, f.hi, where, f.hint);
      if (bad) return bad;
    }
  }
  return null;
}
