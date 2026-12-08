import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { loadSession } from "./lib/auth";
import { applyPrefs, loadPrefs } from "./lib/ui-prefs";
import "./globals.css";

// 首帧前同步应用当前账号的界面偏好，避免先画一帧默认档再跳
applyPrefs(loadPrefs(loadSession()?.username ?? null));

createRoot(document.getElementById("root")!).render(
  <StrictMode><App /></StrictMode>,
);
