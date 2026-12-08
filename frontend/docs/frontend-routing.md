# 前端路由规范与后端配合清单

本轮已将手写 History 页面切换替换为 React Router（BrowserRouter）。路由定义集中在 `lib/routes.ts`，业务页面按需加载，后端业务接口不变。

## 标准页面地址

| 页面 | 标准地址 | 兼容的旧地址 |
| --- | --- | --- |
| 总览 | `/overview` | `/`、`/dashboard` |
| 物理机面板 | `/assets/physical-hosts` | `/hostpanel` |
| 虚拟机台账 | `/assets/virtual-machines` | `/inventory` |
| 主机接入 | `/integrations/pve-hosts` | `/hosts` |
| 网段规划 | `/network/segments` | `/segments` |
| 地址探测：IP 池 | `/network/discovery/pools` | `/ipscan`、`/network/discovery` |
| 地址探测：网段概览 | `/network/discovery/segments` | — |
| 审计日志 | `/operations/audit` | `/audit` |
| 存活检测：时间线 | `/operations/liveness/timeline` | `/liveness`、`/operations/liveness` |
| 存活检测：历史 | `/operations/liveness/history` | — |
| 回收清单 | `/lifecycle/recycle` | `/recycle` |
| 通知中心 | `/notifications` | 不变 |
| 用户档案 | `/system/directory/users` | `/userdata`、`/system/directory` |
| 团队管理 | `/system/directory/teams` | — |
| 设置：采集与探测 | `/system/settings/collection` | `/settings`、`/system/settings` |
| 设置：通知与告警 | `/system/settings/notifications` | — |
| 设置：主题与风格 | `/system/settings/appearance` | — |
| 登录 | `/login` | 不变 |

模块根路径 `/assets`、`/integrations`、`/network`、`/operations`、`/lifecycle`、`/system` 跳转到各模块默认页面。旧地址通过 replace 跳转并保留查询串和锚点，不额外增加一条浏览器历史。未知子路径显示 404，不把任意地址都当作一个有效菜单。

## 页面状态与 URL

页面子视图使用路径；列表搜索、筛选、分页使用查询参数。编辑弹窗、口令、未提交表单和扫描执行状态不写入 URL。

| 页面 | 已支持的查询参数 |
| --- | --- |
| 虚拟机台账 | `q`、`source`（来源名称）、`power`（running/stopped）、`status`、`page`、`pageSize`（20/50/100/200） |
| 物理机面板 | `q`、`source`（来源 ID）、`status`（online/abnormal）、`sort`（name/cpu/memory/storage） |
| 主机接入 | `q`、`status`（connected/failed/unverified/disabled） |
| 网段规划 | `q`、`status`（1/0） |
| 地址探测 | `q`（IP 池/网段检索） |
| 回收清单 | `status`（pending/expired/closed）、`q`、`owner`、`liveness`（online/offline）、`from`、`to`、`page`、`pageSize`（10/20/50/100） |
| 审计日志 | `category`、`q`、`type`、`operator`、`result`、`days`、`kind`、`target`、`source`、`ip`、`page`、`pageSize`（20/50/100） |
| 通知中心 | `filter`（all/unread/alert/due/recycle） |

审计查询参数仅保存现有 UI 状态，不扩展后端查询能力。例如现有高级筛选中的 `ip` 是否生效仍取决于审计页面原有接口支持，本轮不改变业务筛选判据。

搜索输入与筛选修改使用 replace，避免逐字输入污染历史；分页和子页面切换使用 push。前进/后退与刷新均从 URL 恢复已纳入路由的状态。当前未将每个业务页面的所有临时 UI 状态都持久化。

## 登录与鉴权

- 未登录访问页面会跳到 `/login?redirect=<编码后的原地址>`，保留原路径、查询串、锚点；刷新登录页也不会丢失目标。
- 登录成功后回到原地址；已登录访问登录页则进入有效回跳地址或总览。
- 401 通过会话失效事件交给路由守卫处理，不再在 API 客户端强制整页 reload。
- redirect 仅接受站内路径，阻止外站、协议相对地址、反斜线及登录循环。
- 前端登录守卫不是接口权限控制。后端应继续校验每个读取/写入接口权限；菜单隐藏不能替代授权。

## 后端/部署需要配合

### 1. 菜单数据迁移（建议）

保持 `GET /api/menus` 现有结构及 `key` 不变，将 `route_path` 更新为上表标准地址。菜单仍控制名称、排序、图标和分组；前端路由与组件的对应关系由前端统一维护。

旧的合法自定义 `route_path` 暂作为兼容别名，在菜单加载后跳转到标准地址。外站 URL、路由通配符、动态参数、登录/API 保留路径及冲突路径会被忽略。不要再通过修改菜单记录改变前端主路由。

### 2. SPA 深链回退（部署必需）

生产服务器访问 `/assets/virtual-machines`、`/system/settings/appearance` 等前端页面时必须返回前端 `index.html`。不能要求用户先打开 `/`，也不能让后端以 API 404 处理前端路由。

仓库 `nginx.conf` 已调整：

- 页面请求回退到 `index.html`；HTML 不使用 immutable 缓存。
- `/assets/` 同时是资产页面的前缀与 Vite 构建产物目录，因此只有 `/assets/` 下带静态文件扩展名的资源使用长期缓存；缺失静态资源返回 404。
- `/api/` 继续代理后端，不能回退到 HTML；`/api` 308 跳到 `/api/`。

若实际使用其他 Nginx、网关或后端静态托管，请同步同等规则。本机没有 Nginx/Docker 可执行程序，生产配置需部署方执行 `nginx -t` 和深链验收；Vite 开发模式已用于前端深链测试。

### 3. 邮件/通知/外部入口（建议）

后续生成链接时采用标准地址，例如 `/assets/virtual-machines?q=<URL 编码后的名称或 IP>`。既有旧地址可继续使用兼容跳转。不要携带密码、Token 或其他敏感字段。

### 4. 权限协议（如后续需要页面级授权）

当前 `/auth/me` 仅验证登录，前端没有猜测哪些角色能访问哪些页面。若需要页面级 403，请后端明确提供稳定的权限标识或可访问页面 key 列表，以及 401/403 语义；再在路由元数据统一接入。现有页面内的角色编辑限制仍保留。

## 验收入口

- `npm run test:routes`：路由表、兼容别名、登录回跳安全性、查询串与分页边界。
- `npm run build`：类型检查与生产打包。
- `npm run test:routing:e2e`：Playwright 浏览器回归；首次运行先执行 `npx playwright install chromium`。默认使用 5180 开发服务，设置 `ROUTING_TEST_URL` 可改测其他前端地址；也可用 `PLAYWRIGHT_CHROMIUM_EXECUTABLE` 指定现有 Chromium。测试在独立会话中拦截所有 API，登录也是模拟响应，不读写真实业务数据。
- 浏览器：直接打开各标准路径、旧地址跳转、刷新子页、前进后退、查询状态恢复、新标签页打开、未登录深链回跳、401 回跳、未知地址 404。
