# 资界 AssetRealm 后端

企业资产管理平台的后端服务，提供资产台账、数据源、地址探测、通知中心、回收处置和审计接口。

仓库包含 FastAPI 服务、排程进程、数据库结构与初始化脚本、邮件模板及其所需图片。前端单独维护。

## 本地运行

使用 Python 3.12 和 MySQL 8.4。先准备独立数据库与具备建表和迁移权限的账号，再进入 `backend` 目录。

```sh
python -m venv .venv
# 激活虚拟环境后
pip install -r requirements.txt
cp .env.example .env
```

Windows PowerShell 可用 `Copy-Item .env.example .env`。编辑 `backend/.env`，填写数据库连接和 `ADMIN_PASSWORD`。首次创建管理员时必须指定密码，已存在的管理员密码不会被覆盖。

生成并持久化独立的 `JWT_SECRET` 和 `PVE_ENC_KEY`。PVE 密钥可用 `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` 生成。数据库与密钥应分别妥善备份。

在 `backend` 目录启动 API，并在另一个终端启动排程。

```sh
python -m app.main
python -m app.scheduler
```

默认 API 地址为 `http://127.0.0.1:8000`，健康检查为 `/api/health`。首次启动会初始化空数据库。连接已有数据库前请备份并检查迁移影响，邮件通道需要在系统中配置。

## 版本检查

登录后访问 `GET /api/version` 可获取当前版本和更新状态。API 进程按需查询 [GitHub 最新正式发布](https://github.com/SmallFlames/AssetRealm/releases/latest)，只接受 `1.2.3` 或 `v1.2.3` 格式的正式版本。仅推送 Git 标签不会触发提醒。

检查结果在同一 API 进程内缓存 6 小时，网络失败后 15 分钟可重试。检查只读取公开发布信息，不上传资产数据或账号信息，也不会自动安装更新。内网环境可以设置 `ASSETREALM_UPDATE_CHECK=0` 并重启 API，关闭外部请求。

## 容器构建

在仓库根目录执行 `docker build -f backend/Dockerfile -t assetrealm-backend:local .`。容器需要提供数据库连接和首次管理员密码，并将 `/data` 持久化以保存密钥。

## 测试

在 `backend` 目录执行 `python -m unittest discover -s tools -p "test_*.py"`。这些测试使用模拟数据，实际部署仍应验证数据库、PVE 连接、邮件和排程。
