import { fileURLToPath, URL } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 与旧前端并行：新工程独占 5180，代理照旧指向 8000 后端，互不干扰
// 验收时可用 ASSETREALM_API_PROXY 指向隔离后端，不触碰正在运行的默认 8000 服务。
const apiProxy = process.env.ASSETREALM_API_PROXY ?? "http://127.0.0.1:8000";
const proxy = { "/functions/v1/app": apiProxy, "/api": apiProxy };

export default defineConfig({
  plugins: [react()],
  resolve: { alias: { "@": fileURLToPath(new URL(".", import.meta.url)) } },
  server: { host: "127.0.0.1", port: 5180, proxy },
  preview: { host: "127.0.0.1", port: 5180, proxy },
  build: { outDir: "dist" },
});
