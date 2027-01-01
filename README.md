# 资界 AssetRealm

**中文** · [English](README.en.md)

AssetRealm 是面向 Proxmox VE 的基础设施资产与服务管理平台。它将服务目录、流程配置、工单协同、自动化交付与资产台账连接起来，帮助团队管理虚拟机从申请、创建和使用到回收归档的完整生命周期。

[Docker Hub](https://hub.docker.com/r/alrexone/assetrealm) · [版本发布](https://github.com/SmallFlames/AssetRealm/releases) · [问题反馈](https://github.com/SmallFlames/AssetRealm/issues)

## 平台亮点

- **自助服务目录** — 集中展示基础设施服务，用户可按业务需求提交虚拟机申请或回收申请，并在工单中心跟踪处理结果。
- **流程与审批** — 通过流程配置管理服务的启用状态、审批人和执行规则。内置服务与对应流程关联，流程启停会同步影响服务申请入口。
- **工单驱动的自动交付** — 虚拟机申请提交后，系统根据可用模板和节点资源进行评估，审批人确认数据源、节点、存储、IP 和 VMID 后，由平台执行创建并跟踪进度。
- **资产生命周期闭环** — 创建完成后同步台账并验证 SSH，回收时执行关机、销毁和结果核验，完成 IP 释放、台账归档和回收清单闭环。
- **过程可追溯** — 工单状态、处理步骤和操作记录持久化保存。自动执行遇到异常时转人工处理，处理结果与后续核验过程均可跟踪。
- **统一资源视图** — 在同一平台查看 PVE 节点资源、虚拟机台账、地址空间、存活状态、通知和审计记录。

## 界面预览

<details open>
<summary><strong>登录</strong></summary>

![AssetRealm 登录界面](docs/images/login.png)

</details>

<details open>
<summary><strong>资源总览与物理机面板</strong></summary>

![基础设施与资源运行态势](docs/images/overview.png)

![物理节点资源与关注存储](docs/images/physical-hosts.png)

</details>

<details>
<summary><strong>虚拟机台账</strong></summary>

![虚拟机资产台账](docs/images/inventory.png)

</details>

<details open>
<summary><strong>服务目录与自助申请</strong></summary>

集中浏览服务并按需填写虚拟机规格、操作系统、资产归属和使用信息，申请预览随填写内容更新。

![服务目录](docs/images/service-catalog.png)

![虚拟机申请与实时预览](docs/images/vm-application.png)

</details>

<details open>
<summary><strong>工单处理与实例交付</strong></summary>

在工单中心查看申请状态、执行进度与处理记录。交付详情汇总资源分配、台账同步和 SSH 验证结果。

![工单中心](docs/images/tickets.png)

![虚拟机创建完成后的交付详情](docs/images/delivery.png)

</details>

<details>
<summary><strong>流程配置</strong></summary>

![虚拟机创建流程配置](docs/images/workflows.png)

</details>

<details>
<summary><strong>地址探测与地址池</strong></summary>

![地址探测与可用 IP 池](docs/images/network.png)

</details>

<details>
<summary><strong>审计日志</strong></summary>

![审计日志](docs/images/audit.png)

</details>

<details>
<summary><strong>回收清单</strong></summary>

![待处置与已闭环的回收记录](docs/images/recycle.png)

</details>

<details>
<summary><strong>通知中心</strong></summary>

![通知中心](docs/images/notifications.png)

</details>

## Docker 快速开始

镜像仓库为 [alrexone/assetrealm](https://hub.docker.com/r/alrexone/assetrealm)。示例使用 Docker 和 POSIX shell，执行前请替换密码、邮箱和数据库连接信息。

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

平台在登录后会检查 [GitHub 正式版本](https://github.com/SmallFlames/AssetRealm/releases/latest)，发现新版本时在侧边栏提示。检查结果在 API 进程内缓存 6 小时，网络异常后 15 分钟重试。仅识别 `1.2.3` 或 `v1.2.3` 格式的正式 Release，不会自动安装更新。设置 `ASSETREALM_UPDATE_CHECK=0` 并重启 API 可以关闭检查。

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

## 下一步开发计划

1. **工作台** — 提供常用服务的快捷入口，方便用户访问服务和连接资产。
2. **权限管理** — 完善基于角色的访问控制（RBAC），增加数据范围管控，支持更精细的授权。

## 许可证

AssetRealm 自有源代码采用 [GNU Affero General Public License v3.0（仅第 3 版）](LICENSE) 授权。第三方组件仍适用各自的许可证；参见 [NOTICE](NOTICE)。

AGPL 允许商业使用。分发修改版，以及通过网络向用户提供修改版服务时，须遵守许可证中关于提供对应源码等要求。
