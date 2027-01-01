-- ============================================================
-- 资界 AssetRealm 初始化数据 V1.0
-- 菜单结构与当前前端 AppShell NAV_GROUPS 完全一致（含「合规」组）。
-- 显式 ID 保证分组引用稳定，重复执行安全（INSERT IGNORE）。
-- ============================================================

-- 分组（parent_id = NULL）
INSERT IGNORE INTO nav_menus (id, parent_id, menu_key, label, icon, route_path, desc_text, sort_order) VALUES
  (1, NULL, 'assets',     '资产',   NULL, NULL, NULL, 10),
  (2, NULL, 'datasource', '数据源', NULL, NULL, NULL, 20),
  (3, NULL, 'network',    '网络',   NULL, NULL, NULL, 30),
  (4, NULL, 'compliance', '合规',   NULL, NULL, NULL, 40),
  (5, NULL, 'lifecycle',  '生命周期', NULL, NULL, NULL, 50),
  (6, NULL, 'system',     '系统',   NULL, NULL, NULL, 60);

-- 菜单项
-- route_path 一律写前端的标准页面地址（第一百轮，见 frontend-v2/docs/frontend-routing.md）。
-- 路由表本身归前端 `lib/routes.ts` 一份，这一栏只当页面上的回链与旧地址别名：
-- 它不等于标准地址时，前端会把它登记成一条跳转别名——所以新装的库不该留旧路径。
INSERT IGNORE INTO nav_menus (id, parent_id, menu_key, label, icon, route_path, desc_text, sort_order) VALUES
  (101, 1, 'dashboard',     '总览',       'LayoutDashboard', '/overview',                 'PVE 资产概况与节点统一视图', 10),
  (102, 1, 'physicalhosts', '物理机面板', 'Cpu',             '/assets/physical-hosts',    '接入 PVE 物理机的 CPU / 内存 / 磁盘 / 网络实时用量与硬件详情，10 分钟轮询采集', 20),
  (103, 1, 'ledger',        '虚拟机台账', 'Server',          '/assets/virtual-machines',  '自动采集技术字段 + 人工登记业务属性；Root 密码加密存储、掩码展示、访问留痕，定时 SSH 认证探测', 30),
  (201, 2, 'pvehosts',      '主机接入',   'Plug',            '/integrations/pve-hosts',   '以 PVE 账户密码获取 API Token，后端只读拉取节点与虚拟机信息，不做任何写操作', 10),
  (301, 3, 'ipscan',        '地址探测',   'Radar',           '/network/discovery',        '只读扫描网段占用，交叉比对台账识别冲突与僵尸 IP，输出可直接分配的可用 IP', 10),
  (302, 3, 'segments',      '网段规划',   'Map',             '/network/segments',         'CIDR / VLAN / 网关 / 可分配范围，由管理员统一维护', 20),
  (401, 4, 'audit',         '审计日志',   'ScrollText',      '/operations/audit',         '虚拟机全量变更留痕：采集差异 / 人工登记 / 状态跃迁 / 密码访问，仅记录不处置', 10),
  (402, 4, 'liveness',      '存活检测',   'Activity',        '/operations/liveness',      '多信号综合判定与状态留痕，仅记录不处置', 20),
  (501, 5, 'recycle',       '回收清单',   'Recycle',         '/lifecycle/recycle',        '到期与无主资产，记录层闭环，处置由运维在 PVE 侧执行', 10),
  (502, 5, 'notifications', '通知中心',   'Bell',            '/notifications',            '站内用户级通知 + 邮件告警双通道', 20),
  (601, 6, 'masterdata',    '用户管理',   'Users',           '/system/directory',         '团队清单、用户档案与录入责任人；成员由各团队负责人自助维护', 10),
  (602, 6, 'settings',      '系统设置',   'Settings',        '/system/settings',          '存活探测定时与到期提醒的可视化配置', 20);

-- 服务管理按既有分组编号约定登记；排序独立于 ID，位于资产和数据源之间。
INSERT IGNORE INTO nav_menus (id, parent_id, menu_key, label, sort_order)
VALUES (7, NULL, 'services', '服务管理', 15);
INSERT IGNORE INTO nav_menus (id, parent_id, menu_key, label, icon, route_path, desc_text, sort_order)
SELECT 701, id, 'catalog', '服务目录', 'LayoutGrid', '/services/catalog', '选择所需服务，提交申请并跟踪资源交付', 10 FROM nav_menus WHERE menu_key = 'services' AND parent_id IS NULL;
INSERT IGNORE INTO nav_menus (id, parent_id, menu_key, label, icon, route_path, desc_text, sort_order)
SELECT 702, id, 'tickets', '工单中心', 'Tickets', '/services/tickets', '连接资产，自动化交付 · 让资产管理更高效', 20 FROM nav_menus WHERE menu_key = 'services' AND parent_id IS NULL;
INSERT IGNORE INTO nav_menus (id, parent_id, menu_key, label, icon, route_path, desc_text, sort_order)
SELECT 703, id, 'workflows', '流程配置', 'Workflow', '/services/workflows', '灵活配置工单审批与执行流程，满足不同业务场景需求', 30 FROM nav_menus WHERE menu_key = 'services' AND parent_id IS NULL;

-- 系统设置默认值：只摆代码里真有读者的那几条，一条一读者，谁读写在括号里。
-- 第八十四轮曾把前四条（连同 notify.email.* 两条）删净——那一轮删的是"页面摆着输入框、
-- 代码里没人 SELECT"；第八十五轮按用户「做成真实的」重新补回来，读者换成了排程进程
-- 每个心跳现读的那三个数（`jobs.int_settings`）。
-- 探测定时不住在 scheduled_jobs 了：cron 那套已由用户取消，周期就是这里的秒数。
INSERT IGNORE INTO system_settings (setting_key, value_json, description, updated_by) VALUES
  ('sync.pve_interval_minutes',   '10',   'PVE 台账同步周期（分钟）', 'system'),   -- 排程进程：ledger_sync
  ('liveness.probe_interval_sec', '60',   '存活探测周期（秒）', 'system'),         -- 排程进程：liveness_probe
  ('liveness.connect_timeout_sec','10',   '探测超时阈值（秒）', 'system'),         -- liveness._probe_round 那份预算
  ('recycle.remind_days_before',  '30',   '到期前提醒天数', 'system'),
  -- 进入回收清单后的处置期限（recycle.deadline_days）已由迁移 0045 删掉：设置页没有这一栏，
  -- 留着就是"库里看得见一个数、页面上找不到它"。回收清单的期限那一栏读不到就是「未配置」。
  -- 站内通知开关：页面「通知渠道」那一枚开关的真值（读者：app/settings.py 的提醒名单）。
  ('notify.station.enabled',      'true', '站内用户级通知开关', 'system'),
  ('notify.inbox.cutover_done',   'false','事件型通知收件箱切换基线是否已建立', 'system'),
  -- 邮件通道（第八十八轮）：只有开关进种子，且默认 false——这是一条会往平台外发东西的通道。
  -- 服务器/端口/发件人/凭证四条没有"默认值"这回事，人工没填就是没填（读侧给 None）。
  ('notify.email.enabled',        'false','邮件通知总开关', 'system');

-- 服务流程配置：新库的默认流程与规则。
INSERT IGNORE INTO service_workflow_config (id, config_json) VALUES (1, '{"workflows": [{"id": "create", "kind": "create", "name": "虚拟机创建流程", "description": "用户申请创建虚拟机，系统自动执行并完成资产登记", "note": "", "automatic": true, "status": "enabled", "approval": "single", "approvers": "系统管理员"}, {"id": "change", "kind": "change", "name": "虚拟机变更流程", "description": "审核虚拟机规格变更，调整配置并更新资产台账", "note": "", "automatic": false, "status": "draft", "approval": "single", "approvers": "系统管理员"}, {"id": "renew", "kind": "renew", "name": "虚拟机续期流程", "description": "审核虚拟机续期申请，更新资产到期日期", "note": "", "automatic": true, "status": "draft", "approval": "single", "approvers": "系统管理员"}, {"id": "recycle", "kind": "recycle", "name": "虚拟机回收流程", "description": "核实已停用的虚拟机，完成回收处置并记录结果", "note": "", "automatic": false, "status": "draft", "approval": "single", "approvers": "系统管理员"}, {"id": "address", "kind": "address", "name": "IP 地址申请流程", "description": "审核网络使用需求，分配可用 IP 地址并登记用途", "note": "", "automatic": true, "status": "draft", "approval": "single", "approvers": "系统管理员"}, {"id": "support", "kind": "support", "name": "运维支持流程", "description": "系统管理组受理运维需求，记录处理过程并反馈结果", "note": "", "automatic": false, "status": "draft", "approval": "single", "approvers": "系统管理员"}], "terms": [7, 30, 90, 180, 365], "timeout": 1}');
