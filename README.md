# 资界 AssetRealm

**中文** · [English](README.en.md)

AssetRealm 是面向企业的资产管理平台，围绕 Proxmox VE 虚拟机和物理节点，汇集资产台账、资源观察、网络地址管理、通知、回收处置和审计记录，让资产状态与责任信息更容易查询和追踪。

[Docker Hub](https://hub.docker.com/r/alrexone/assetrealm) · [版本发布](https://github.com/SmallFlames/AssetRealm/releases) · [问题反馈](https://github.com/SmallFlames/AssetRealm/issues)

## 功能概览

- **资产台账**：同步 PVE 虚拟机信息，支持手动登记、责任人、资产标签及到期时间管理。
- **资源与存活状态**：查看物理节点资源、虚拟机电源和存活状态，追踪探测结果。
- **网络管理**：规划网段与地址，探测地址使用情况，辅助发现冲突和未登记地址。
- **通知与处置**：通过站内通知和邮件跟踪异常、到期与回收事项，支持认领及催办。
- **审计与权限**：记录资产变更和操作，按用户与团队管理平台访问。

## 界面预览

以下画面来自当前开发界面，台账使用隔离环境中的虚构示例资产。实际界面可能随版本变化。

<details open>
<summary>登录</summary>

![AssetRealm 登录界面](docs/images/login.png)

</details>

<details open>
<summary>虚拟机台账</summary>

![AssetRealm 虚拟机台账示例](docs/images/inventory.png)

</details>

## 产品架构

```mermaid
flowchart LR
    User["用户浏览器"] --> Web
    subgraph Platform["AssetRealm"]
        Web["Nginx · Web 界面"] --> API["FastAPI · 业务接口"]
        Scheduler["排程进程"]
    end
    Scheduler <--> DB[("MySQL 数据库")]
    API <--> DB
    API --> PVE["Proxmox VE API"]
    Scheduler --> PVE
    Scheduler --> Probe["网络与 SSH 探测"]
    Scheduler --> Mail["SMTP 邮件服务"]
    API -. "检查正式版本" .-> GitHub["GitHub Releases"]
```

完整版将 MySQL 运行在同一容器中，轻量版连接外部 MySQL。排程负责周期采集、探测和通知投递。邮件与版本检查需要相应配置或网络访问。

## Docker 快速开始

镜像仓库为 [alrexone/assetrealm](https://hub.docker.com/r/alrexone/assetrealm)。**下列 `1.0.1` 和 `1.0.1-slim` 镜像尚待发布到 Docker Hub**，发布后即可使用。示例使用 Docker 和 POSIX shell，执行前请替换密码、邮箱和数据库连接信息。

### 完整版：内置 MySQL

```sh
docker run -d \
  --name assetrealm \
  --restart unless-stopped \
  -p 127.0.0.1:8088:80 \
  -v assetrealm-data:/data \
  -e ADMIN_PASSWORD='replace-with-a-strong-password' \
  -e ADMIN_EMAIL='admin@example.com' \
  alrexone/assetrealm:1.0.1
```

### 轻量版：连接外部 MySQL

先准备 MySQL 8.4 数据库及具备初始化和迁移权限的账号，再替换连接参数。

```sh
docker run -d \
  --name assetrealm-slim \
  --restart unless-stopped \
  -p 127.0.0.1:8089:80 \
  -v assetrealm-slim-data:/data \
  -e ADMIN_PASSWORD='replace-with-a-strong-password' \
  -e ADMIN_EMAIL='admin@example.com' \
  -e DB_HOST='your-mysql-host' \
  -e DB_PORT='3306' \
  -e DB_NAME='assetrealm' \
  -e DB_USER='assetrealm' \
  -e DB_PASSWORD='replace-with-a-database-password' \
  alrexone/assetrealm:1.0.1-slim
```

启动后分别访问 [localhost:8088](http://localhost:8088) 或 [localhost:8089](http://localhost:8089)。默认管理员账号为 `admin`，密码在首次创建账号时由 `ADMIN_PASSWORD` 指定。首次初始化可能需要一些时间，可通过 `docker logs -f assetrealm` 或 `docker logs -f assetrealm-slim` 查看进度。示例仅监听本机，如需远程访问，请按环境调整端口绑定和访问控制。

完整版的 `/data` 卷保存数据库、访问凭据和应用密钥，需整体备份。轻量版的卷保存应用密钥，外部数据库需要单独备份。连接已有数据库前，请先备份数据库和密钥，并检查迁移、排程及邮件配置。修改环境变量不会重置已创建的管理员密码。

## 版本检查

包含版本检查功能的构建在登录后会检查 [GitHub 正式版本](https://github.com/SmallFlames/AssetRealm/releases/latest)，发现新版本时在侧边栏提示。本地现有的 1.0.1 镜像构建于此功能加入之前，需要重新构建镜像才能包含它。检查结果在 API 进程内缓存 6 小时，网络异常后 15 分钟重试。仅识别 `1.2.3` 或 `v1.2.3` 格式的正式 Release，不会自动安装更新。设置 `ASSETREALM_UPDATE_CHECK=0` 并重启 API 可以关闭检查。

## 开发与测试

使用 Python 3.12 和 MySQL 8.4，先准备独立数据库，再运行：

```sh
cd backend
python -m venv .venv
# 激活虚拟环境
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env，配置数据库、ADMIN_PASSWORD、JWT_SECRET 和 PVE_ENC_KEY
python -m app.main
```

在另一个终端的 `backend` 目录启动排程：`python -m app.scheduler`。接口默认监听 `127.0.0.1:8000`，健康检查地址为 `/api/health`。首次初始化会创建数据库结构。密钥需要持久化，并与数据库分别妥善备份。生成 PVE 加密密钥可使用 `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`。

在 `backend` 目录执行 `python -m unittest discover -s tools -p 'test_*.py'` 运行测试。
