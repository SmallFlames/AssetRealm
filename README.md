# 资界 AssetRealm

AssetRealm 是面向 PVE 环境的资产管理平台，包含虚拟机台账、存活检测、网络地址管理、回收清单、通知中心和审计日志。

- `frontend/`：React、TypeScript 和 Vite 前端。
- `backend/`：Python API、排程、数据库结构及测试。
- `mail_templates/`：通知邮件模板。
- `brand/`：品牌资源。

## 容器部署

参考 `.env.example` 配置环境变量，在项目根目录执行 `docker compose up -d --build`。首次使用时请配置安全的数据库和管理员密码；具体配置见 `.env.example` 与 `backend/.env.example`。

## 本地开发

后端依赖见 `backend/requirements.txt`，数据库配置见 `backend/.env.example`。前端在 `frontend/` 中执行 `npm ci` 和 `npm run dev`。后端 API 和排程分别使用 `python -m app.main` 与 `python -m app.scheduler` 启动。
