-- ============================================================
-- 资界 AssetRealm 数据库结构 V1.0（MySQL 8.0 / InnoDB / utf8mb4）
-- 共 30 张表。仅在空库上由 app/init_db.py 执行。
-- 约定：VM 唯一键 = (node, vmid)；审计/回收表带 VM 快照列，
--       VM 删除后记录保留（外键 ON DELETE SET NULL）。
-- ============================================================

-- 1. 团队
CREATE TABLE IF NOT EXISTS teams (
  id           BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  name         VARCHAR(64)  NOT NULL COMMENT '团队名称',
  leader       VARCHAR(64)  NULL COMMENT '历史遗留的负责人文本，接口不再写入，仅用于回填与兜底显示',
  leader_user_id BIGINT UNSIGNED NULL COMMENT '负责人，引用 users.id',
  note         VARCHAR(255) NULL,
  status       TINYINT NOT NULL DEFAULT 1 COMMENT '1=启用 0=停用',
  pinned       TINYINT NOT NULL DEFAULT 0 COMMENT '1=内置团队，不可停用/删除',
  created_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_teams_name (name),
  KEY idx_teams_leader (leader_user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='团队清单';

-- 2. 用户
CREATE TABLE IF NOT EXISTS users (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  username      VARCHAR(64)  NOT NULL COMMENT '登录名',
  display_name  VARCHAR(64)  NOT NULL,
  email         VARCHAR(128) NULL COMMENT '邮箱，用于告警与到期提醒',
  password_hash VARCHAR(255) NOT NULL COMMENT 'bcrypt',
  role          ENUM('admin','editor','viewer') NOT NULL DEFAULT 'viewer',
  team_id       BIGINT UNSIGNED NULL,
  status        TINYINT NOT NULL DEFAULT 1 COMMENT '1=启用 0=禁用',
  pinned        TINYINT NOT NULL DEFAULT 0 COMMENT '1=内置初始化账号，不可禁用/删除/降权',
  last_login_at DATETIME NULL,
  last_login_ip VARCHAR(45) NULL COMMENT '最近一次成功登录来源 IP',
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_users_username (username),
  KEY idx_users_team (team_id),
  CONSTRAINT fk_users_team FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='系统用户';

-- 2b. 项目（第一百一十一轮）：字段与 teams 基本一致，唯一的差别是**一个用户可加入多个项目**，
--     所以成员不挂在 users 上的一栏外键，而是单独一张关联表（users.team_id 那种一行一个归属
--     在物理上就装不下"多对多"）。没有 pinned：现场没有必须常驻的内置项目。
--     与台账的关系本轮故意留白：vms.owner_object 在「资产类型=项目」下存的仍是团队名
--     （第一百一十轮的口径），这两件事要接起来得用户点头，见迁移 0054 的说明。
CREATE TABLE IF NOT EXISTS projects (
  id           BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  name         VARCHAR(64)  NOT NULL COMMENT '项目名称',
  leader_user_id BIGINT UNSIGNED NULL COMMENT '负责人，引用 users.id',
  note         VARCHAR(255) NULL,
  status       TINYINT NOT NULL DEFAULT 1 COMMENT '1=启用 0=停用',
  created_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_projects_name (name),
  KEY idx_projects_leader (leader_user_id),
  CONSTRAINT fk_projects_leader FOREIGN KEY (leader_user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='项目清单';

-- 2c. 项目成员：一个用户可出现在多个项目里，所以（项目, 用户）做主键。
--     两边都 ON DELETE CASCADE：项目注销了这层关系就没有载体，账号删了同理——
--     这与 users.team_id 的 SET NULL 不同，那一栏是"这个人现在归谁"，这一行只是"两者之间的一次加入"。
CREATE TABLE IF NOT EXISTS project_members (
  project_id   BIGINT UNSIGNED NOT NULL,
  user_id      BIGINT UNSIGNED NOT NULL,
  created_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '加入时刻',
  PRIMARY KEY (project_id, user_id),
  KEY idx_pm_user (user_id),
  CONSTRAINT fk_pm_project FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
  CONSTRAINT fk_pm_user    FOREIGN KEY (user_id)    REFERENCES users(id)    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='项目成员（多对多）';

-- 3. PVE 主机接入
CREATE TABLE IF NOT EXISTS pve_hosts (
  id           BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  name         VARCHAR(64)  NOT NULL COMMENT '节点名，如 pve-node-01',
  api_addr     VARCHAR(128) NOT NULL,
  port         INT NOT NULL DEFAULT 8006,
  realm        VARCHAR(32) NOT NULL DEFAULT 'pam',
  account      VARCHAR(64) NOT NULL COMMENT '只读账户',
  ssh_host_key_fp VARCHAR(64) NULL COMMENT '主机密钥指纹（MD5 十六进制）：接入数据源时只握手不发口令读回，之后每次硬件采集比对，对不上就在发口令之前断开。迁移 0052 把老库里 .env 那份原样种进来，新库以这一栏为准',
  password_enc TEXT NOT NULL COMMENT 'Fernet 密文，禁止明文',
  status       ENUM('connected','failed','unverified','disabled') NOT NULL DEFAULT 'unverified',
  pve_version  VARCHAR(32)  NULL COMMENT '最近一次连接测试拿到的 PVE 版本',
  last_sync_at DATETIME NULL,
  last_probe_at DATETIME NULL COMMENT '最近一次连接测试时间',
  last_error   VARCHAR(255) NULL,
  vm_count     INT NOT NULL DEFAULT 0,
  note         VARCHAR(255) NULL,
  created_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_hosts_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='PVE 主机接入（只读账户）';

-- 已登记的系统模板；只保存引用信息，不创建或删除 PVE 中的虚拟机。
CREATE TABLE IF NOT EXISTS system_templates (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  source_host_id BIGINT UNSIGNED NOT NULL,
  os VARCHAR(50) NOT NULL,
  vmid INT UNSIGNED NOT NULL,
  size INT UNSIGNED NOT NULL COMMENT '系统盘下限 GB',
  enabled TINYINT NOT NULL DEFAULT 1,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_system_template_source_os (source_host_id, os),
  UNIQUE KEY uk_system_template_source_vmid (source_host_id, vmid),
  CONSTRAINT fk_system_template_host FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='虚拟机系统模板登记';

-- 4. 虚拟机台账主表
CREATE TABLE IF NOT EXISTS vms (
  id               BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  vmid             INT NOT NULL COMMENT 'PVE 虚拟机 ID，独立集群之间会重复',
  node             VARCHAR(64) NOT NULL COMMENT '所属 PVE 节点名（集群内唯一，跨集群可能重名）',
  source_host_id   BIGINT UNSIGNED NULL COMMENT '数据源：哪条 PVE 主机接入记录同步而来',
  record_source    ENUM('sync','manual') NOT NULL DEFAULT 'sync'
                   COMMENT '建档来源：sync=同步从数据源发现，manual=人工手动登记（不在任何数据源里）',
  name             VARCHAR(128) NOT NULL,
  cpu              INT NOT NULL DEFAULT 0 COMMENT '核数，取数据源的 cpus',
  memory_mb        INT NOT NULL DEFAULT 0 COMMENT '内存上限 MB，取数据源的 maxmem',
  disk_gb          INT NOT NULL DEFAULT 0 COMMENT '磁盘总量 GB：全部数据盘相加，不含 CD-ROM 挂载的镜像',
  power_state      ENUM('running','stopped') NOT NULL DEFAULT 'stopped',
  ip               VARCHAR(45) NULL,
  mac              VARCHAR(17) NULL COMMENT '主网卡 MAC：同步读虚拟机配置的 net0 得到，大写冒号分隔',
  ip_source        ENUM('pve_config','dhcp','manual','agent') NULL,
  created_at_pve   DATETIME NULL COMMENT 'PVE 侧创建时间：同步读虚拟机配置得到，空=数据源没记这个字段',
  owner_type       ENUM('team','personal','project') NULL,
  owner_object     VARCHAR(64) NULL COMMENT '归属团队名或个人名',
  owner_user_id    BIGINT UNSIGNED NULL,
  env              ENUM('prod','test','dev','demo') NULL,
  importance       ENUM('core','important','normal') NULL,
  purpose          VARCHAR(500) NULL COMMENT '用途',
  remark           VARCHAR(255) NULL,
  plan_duration    VARCHAR(32) NULL COMMENT '计划使用时长',
  expiry_date      DATE NULL COMMENT '到期日',
  asset_status     ENUM('pending','in_use','stopped','to_recycle','recycled') NOT NULL DEFAULT 'pending'
                   COMMENT '待补录/在用/停用/待回收/已回收',
  registrar_id     BIGINT UNSIGNED NULL COMMENT '录入责任人',
  last_seen_sync_at DATETIME NULL COMMENT '最近一次同步确认存在',
  first_seen_sync_at DATETIME NULL COMMENT '首次由同步发现的时间',
  missing_since  DATETIME NULL COMMENT '数据源上最后一次可见之后的同步时间；NULL 表示最近一次同步仍能看到',
  superseded_at    DATETIME NULL COMMENT '被同 VMID 的另一台机器取代的时间；非空表示这行是历史记录，不再参与同步',
  created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  active_vmid      INT GENERATED ALWAYS AS (IF(asset_status = 'recycled' OR superseded_at IS NOT NULL, NULL, vmid)) VIRTUAL
                   COMMENT '占用 VMID 的那一行才有值；已回收或已被取代时为 NULL，唯一键因此放行同号新机器',
  UNIQUE KEY uk_vms_source_node_active_vmid (source_host_id, node, active_vmid),
  KEY idx_vms_node (node),
  KEY idx_vms_ip (ip),
  KEY idx_vms_name (name),
  KEY idx_vms_status (asset_status),
  KEY idx_vms_expiry (expiry_date),
  CONSTRAINT fk_vms_source   FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE RESTRICT,
  CONSTRAINT fk_vms_owner    FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE SET NULL,
  CONSTRAINT fk_vms_registrar FOREIGN KEY (registrar_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='虚拟机台账：技术字段仅同步任务写，业务字段仅 API 写';

-- 4b. 虚拟机附加 IP（一台机器多网卡是常态：主 IP 仍走 vms.ip，其余地址一条一行）
--     拆表而不是往 vms.ip 里塞分隔符：网段占用统计、搜索、CSV、审计定位都按单个地址消费，
--     多值文本会把这四处都变成"先 split 再猜"，而且没地方表达"哪个是主地址"
CREATE TABLE IF NOT EXISTS vm_ips (
  id         BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  vm_id      BIGINT UNSIGNED NOT NULL,
  ip         VARCHAR(45) NOT NULL,
  label      VARCHAR(16) NULL COMMENT '地址标签，NULL=未标注',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uk_vip_vm_ip (vm_id, ip),
  KEY idx_vip_ip (ip),
  CONSTRAINT fk_vip_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='虚拟机附加 IP 地址';

-- 5. Root 凭据（敏感，独立表）
CREATE TABLE IF NOT EXISTS vm_credentials (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  vm_id         BIGINT UNSIGNED NOT NULL,
  root_user     VARCHAR(64) NOT NULL DEFAULT 'root',
  password_enc  TEXT NULL COMMENT 'Fernet 密文',
  pwd_check     ENUM('ok','wrong','conn_fail','unchecked') NOT NULL DEFAULT 'unchecked',
  pwd_checked_at DATETIME NULL,
  host_key_fp  VARCHAR(64) NULL COMMENT '首次连上这台机器时记下的主机密钥指纹（十六进制）；之后对不上就断开',
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_cred_vm (vm_id),
  CONSTRAINT fk_cred_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='VM Root 凭据与探测状态';

-- 6. 审计日志（核心：四类事件流）
CREATE TABLE IF NOT EXISTS service_tickets (
        id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        kind VARCHAR(24) NOT NULL DEFAULT 'create',
        ticket_no VARCHAR(36) NOT NULL,
        request_key VARCHAR(64) NOT NULL,
        applicant_id BIGINT UNSIGNED NULL,
        applicant_username VARCHAR(64) NOT NULL,
        applicant_name VARCHAR(64) NOT NULL,
        status VARCHAR(24) NOT NULL,
        revision INT UNSIGNED NOT NULL DEFAULT 1,
        attempt INT UNSIGNED NOT NULL DEFAULT 1,
        request_json JSON NOT NULL,
        workflow_json JSON NOT NULL,
        approver_kind VARCHAR(8) NOT NULL,
        approver_id BIGINT UNSIGNED NOT NULL,
        current_step VARCHAR(32) NOT NULL,
        progress TINYINT UNSIGNED NOT NULL DEFAULT 0,
        decision_json JSON NULL,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
        UNIQUE KEY uk_ticket_number (ticket_no),
        UNIQUE KEY uk_ticket_request (applicant_username, request_key),
        KEY idx_ticket_owner (applicant_id, created_at, id),
        KEY idx_ticket_approver (approver_kind, approver_id, status, created_at),
        KEY idx_ticket_status (status, created_at),
        CONSTRAINT fk_ticket_applicant FOREIGN KEY (applicant_id) REFERENCES users(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='服务工单';

CREATE TABLE IF NOT EXISTS service_recycle_runs (
        ticket_id BIGINT UNSIGNED PRIMARY KEY,
        vm_id BIGINT UNSIGNED NOT NULL COMMENT '申请时的台账 ID，归档后仍使用同一 ID',
        source_host_id BIGINT UNSIGNED NOT NULL,
        vmid INT UNSIGNED NOT NULL,
        owner_user_id BIGINT UNSIGNED NULL,
        state ENUM('review','returned','active','manual','completed','cancelled') NOT NULL,
        active_vm_id BIGINT UNSIGNED GENERATED ALWAYS AS
            (IF(state IN ('completed','cancelled'), NULL, vm_id)) STORED,
        step_key VARCHAR(24) NOT NULL,
        phase ENUM('ready','submitting','polling') NOT NULL DEFAULT 'ready',
        instance_uuid VARCHAR(64) NULL,
        actual_node VARCHAR(64) NULL,
        upid VARCHAR(256) NULL,
        due_at DATETIME(6) NULL,
        claim_seq BIGINT UNSIGNED NOT NULL DEFAULT 0,
        unknown_since DATETIME(6) NULL,
        shutdown_deadline DATETIME(6) NULL,
        reviewer_id BIGINT UNSIGNED NULL,
        failure_step VARCHAR(24) NULL,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
        UNIQUE KEY uk_recycle_active_vm (active_vm_id),
        KEY idx_recycle_due (state,due_at,ticket_id),
        KEY idx_recycle_owner (owner_user_id,ticket_id),
        KEY idx_recycle_target (source_host_id,vmid,state),
        CONSTRAINT fk_recycle_ticket FOREIGN KEY (ticket_id) REFERENCES service_tickets(id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='虚拟机回收工单与 PVE 操作状态';

CREATE TABLE IF NOT EXISTS vm_archive (
        id BIGINT UNSIGNED PRIMARY KEY COMMENT '原台账主键，不复用',
        source_host_id BIGINT UNSIGNED NULL,
        node VARCHAR(64) NOT NULL,
        vmid INT UNSIGNED NOT NULL,
        name VARCHAR(128) NOT NULL,
        ip VARCHAR(45) NULL,
        owner_user_id BIGINT UNSIGNED NULL,
        ticket_id BIGINT UNSIGNED NULL,
        origin ENUM('ticket','manual','legacy') NOT NULL,
        recycled_at DATETIME(6) NOT NULL,
        archived_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        snapshot JSON NOT NULL COMMENT '回收时的台账、归属、网络与附加地址，不含凭据',
        UNIQUE KEY uk_archive_ticket (ticket_id),
        KEY idx_archive_time (recycled_at,id),
        KEY idx_archive_source (source_host_id,archived_at,vmid),
        KEY idx_archive_ip (ip),
        KEY idx_archive_owner (owner_user_id,recycled_at),
        CONSTRAINT fk_archive_ticket FOREIGN KEY (ticket_id) REFERENCES service_tickets(id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='已回收虚拟机只读台账';

CREATE TABLE IF NOT EXISTS vm_archive_history (
        vm_id BIGINT UNSIGNED PRIMARY KEY,
        checks_json JSON NOT NULL,
        reminder_reads_json JSON NOT NULL,
        CONSTRAINT fk_archive_history FOREIGN KEY (vm_id) REFERENCES vm_archive(id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='回收前的探测及提醒阅读历史';

CREATE TABLE IF NOT EXISTS vm_change_logs (
  id               BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  vm_id            BIGINT UNSIGNED NULL COMMENT 'VM 删除后置空，日志保留',
  archive_vm_id BIGINT UNSIGNED NULL,
  vm_snapshot_name VARCHAR(128) NULL,
  vm_snapshot_source_host_id BIGINT UNSIGNED NULL
                   COMMENT '变更发生时这条台账钉在哪个数据源上；手动登记的机器没有数据源，留空',
  vm_snapshot_node VARCHAR(64)  NULL,
  vm_snapshot_vmid INT          NULL,
  vm_snapshot_ip   VARCHAR(45) NULL
                   COMMENT '变更发生时台账上的主 IP，机器注销或日后改地址都不影响这条读得懂',
  event_type       ENUM('sync_change','manual_edit','liveness_change','pwd_access','job_run','platform_op','auth_event','page_view','email_delivery') NOT NULL
                   COMMENT '这一行是谁发的：sync_change=数据源采集、manual_edit=人工改台账、pwd_access=Root 凭据、job_run=平台任务、platform_op=平台侧的用户操作、auth_event=登录与会话、page_view=谁打开了哪一页；页面那几档分类由 app/audit.py 现算，不存这里',
  object_type      ENUM('vm','user','team','pve_host','segment','setting','job','platform','page') NULL
                   COMMENT '关联对象是哪一类。page 只有访问记录那些行用（对象是菜单那一页）。迁移 0047 之前的行为空，读侧退回老判据现算',
  object_ref       VARCHAR(64) NULL
                   COMMENT '对象的主键或配置键（users.id、system_settings.setting_key 这种）。虚拟机那些行不填：它的身份已经在快照六栏里，抄第二份就是两个真值',
  object_label     VARCHAR(255) NULL
                   COMMENT '对象当时叫什么名字。故意不挂外键：这张表要活过被记对象的死亡',
  action           VARCHAR(32) NULL
                   COMMENT '动作档位，取值与中文只在 app/oplog.ACTION_LABEL 有一份。不建 ENUM：动词表以后会长，多一档不该动一次 DDL',
  field            VARCHAR(64) NOT NULL,
  old_value        TEXT NULL,
  new_value        TEXT NULL,
  operator         VARCHAR(64) NOT NULL COMMENT '用户名或 asset-sync',
  batch_no         CHAR(32) NULL
                   COMMENT '同一次操作写下的多条留痕共用这一把号（一次请求一把）。0047 之前的行没有批次可言，留空而不是补一把假号',
  operator_ip      VARCHAR(45) NULL
                   COMMENT '操作来源 IP，取反代转发头的第一跳；采集与排程进程没有来源，留空',
  detail           JSON NULL COMMENT '扩展信息，如密码访问动作',
  occurred_at      DATETIME NOT NULL,
  created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_logs_vm_time (vm_id, occurred_at),
  KEY idx_logs_time (occurred_at),
  KEY idx_logs_type (event_type, occurred_at),
  KEY idx_logs_batch (batch_no),
  KEY idx_logs_object (object_type, occurred_at),
  KEY idx_logs_operator (operator, occurred_at),
  CONSTRAINT fk_logs_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE SET NULL,
  KEY idx_vm_change_logs_archive (archive_vm_id),
  CONSTRAINT fk_vm_change_logs_archive FOREIGN KEY (archive_vm_id) REFERENCES vm_archive(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='审计日志：仅插入，禁止 UPDATE/DELETE';

-- 7. 存活检测留痕
CREATE TABLE IF NOT EXISTS liveness_checks (
  id         BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  vm_id      BIGINT UNSIGNED NOT NULL,
  status     ENUM('up','powered_off','offline','unreachable','abnormal') NOT NULL,
  signals    JSON NULL COMMENT 'ping / agent / pve 电源等各信号原始值',
  checked_at DATETIME NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_live_vm_time (vm_id, checked_at),
  KEY idx_live_time (checked_at),
  CONSTRAINT fk_live_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='存活探测历史，只插不改';

-- 8. 网段规划
CREATE TABLE IF NOT EXISTS network_segments (
  id          BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  cidr        VARCHAR(64) NOT NULL,
  vlan_id     INT NULL,
  gateway     VARCHAR(45) NULL,
  alloc_start VARCHAR(45) NULL COMMENT '可分配起始',
  alloc_end   VARCHAR(45) NULL,
  purpose     VARCHAR(128) NULL,
  color       VARCHAR(16)  NULL COMMENT '标签配色 #rrggbb（旧记录可能是色板 key），NULL=未挑过、前端落默认色',
  node_hint   VARCHAR(64)  NULL COMMENT '主要服务节点',
  status      TINYINT NOT NULL DEFAULT 1 COMMENT '1=启用 0=停用',
  note        VARCHAR(255) NULL,
  created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_seg_pool (cidr, alloc_start, alloc_end),
  UNIQUE KEY uk_seg_purpose (purpose)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='网段规划（管理员维护）';

-- 8b. 网段规划的特殊 IP（一行一枚；kind 分补录与移除）
--      为什么是子表而不是 network_segments 加一栏字符串：可分配起止是一对边界、一行装得下，
--      特殊 IP 是不定长清单，塞进一栏就得由存储替它定长度上限。
--      主键 (segment_id, ip) 顺带保证同一枚地址不会在这条规划下既补录又移除；
--      跨规划的重复（从 A 移除、补进 B）是合法用法，所以 ip 上只建普通索引，判重交给写入校验。
--      可分配 = (alloc_start~alloc_end ∪ added) − removed，判据只有一份（app/segments.py::IpPool）。
CREATE TABLE IF NOT EXISTS segment_ip_overrides (
  segment_id BIGINT UNSIGNED NOT NULL COMMENT '哪条网段规划（删规划时这一行跟着走）',
  ip         VARCHAR(45) NOT NULL COMMENT '一枚手工指定或手工除外的地址',
  kind       ENUM('added','removed') NOT NULL COMMENT 'added=区间外补进来 removed=区间内除出去',
  PRIMARY KEY (segment_id, ip),
  KEY idx_ipov_ip (ip),
  CONSTRAINT fk_ipov_seg FOREIGN KEY (segment_id) REFERENCES network_segments(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='网段规划的特殊 IP：补录与移除，一行一枚';

-- 9. 地址探测结果（每 IP 保留最新态，批次可追溯）
CREATE TABLE IF NOT EXISTS ip_scan_results (
  id            BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  segment_id    BIGINT UNSIGNED NOT NULL,
  ip            VARCHAR(45) NOT NULL,
  mac           VARCHAR(17)  NULL,
  hostname      VARCHAR(128) NULL,
  state         ENUM('free','occupied','conflict','zombie') NOT NULL,
  scan_batch_id VARCHAR(64) NOT NULL COMMENT '最近一次命中的批次号',
  last_seen_at  DATETIME NULL,
  created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_scan_seg_ip (segment_id, ip),
  KEY idx_scan_batch (scan_batch_id),
  KEY idx_scan_state (state),
  CONSTRAINT fk_scan_seg FOREIGN KEY (segment_id) REFERENCES network_segments(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='IP 占用探测结果';

-- 10. 回收清单（处置生命周期）
CREATE TABLE IF NOT EXISTS recycle_items (
  id               BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  vm_id            BIGINT UNSIGNED NULL,
  archive_vm_id BIGINT UNSIGNED NULL,
  vm_snapshot_name VARCHAR(128) NULL,
  vm_snapshot_node VARCHAR(64)  NULL,
  vm_snapshot_vmid INT          NULL,
  reason           ENUM('expired','ownerless','manual') NOT NULL COMMENT '到期/无主/手动',
  application_reason VARCHAR(255) NULL COMMENT '人工回收申请原因',
  marked_by        BIGINT UNSIGNED NULL,
  marked_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  deadline         DATE NULL COMMENT '处置期限',
  dispose_state    ENUM('pending','disposed','cancelled') NOT NULL DEFAULT 'pending',
  disposed_by      BIGINT UNSIGNED NULL,
  disposed_at      DATETIME NULL,
  dispose_note     VARCHAR(255) NULL,
  created_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY idx_recycle_state (dispose_state),
  KEY idx_recycle_vm (vm_id),
  CONSTRAINT fk_recycle_vm      FOREIGN KEY (vm_id)      REFERENCES vms(id)   ON DELETE SET NULL,
  CONSTRAINT fk_recycle_marked  FOREIGN KEY (marked_by)  REFERENCES users(id) ON DELETE SET NULL,
  CONSTRAINT fk_recycle_dispose FOREIGN KEY (disposed_by) REFERENCES users(id) ON DELETE SET NULL,
  KEY idx_recycle_items_archive (archive_vm_id),
  CONSTRAINT fk_recycle_items_archive FOREIGN KEY (archive_vm_id) REFERENCES vm_archive(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='回收处置记录，实际删除在 PVE 侧执行';

-- 11. 通知中心
--     这张表此刻没有任何写入者。第八十四轮把到期提醒做成真的时选了「读时现算」：
--     一条提醒只是"这台机器的到期日进入了窗口"，把它 INSERT 进来就凭空多出第二份真值——
--     窗口改小、机器续期、台账注销之后，那行旧记录还在讲一件已经不是事实的事。
--     留着它，等真有"必须落库的历史型通知"（比如谁在什么时候被谁加进了某个团队）再接。
--     已读这件事反过来：它是既成事实，所以另有 11b 那张表。
CREATE TABLE IF NOT EXISTS notifications (
  id         BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id    BIGINT UNSIGNED NOT NULL,
  level      ENUM('info','warn','error') NOT NULL DEFAULT 'info',
  title      VARCHAR(128) NOT NULL,
  content    VARCHAR(512) NULL,
  ref_type   VARCHAR(32) NULL COMMENT '关联对象类型，如 vm/segment',
  ref_id     VARCHAR(64) NULL,
  read_at    DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_notif_user (user_id, read_at),
  CONSTRAINT fk_notif_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='站内用户级通知';

-- 11b. 到期提醒的已读（第八十四轮，迁移 0040）
--      提醒本体不落库（见 11 那张表上面的话），名单每次由 app/settings.py 现算；
--      这里只存"谁读过哪一次到期"，一行一个既成事实。
--      主键里带 expiry_date 而不是只 (user_id, vm_id)：机器续期之后到期日变了，
--      那是新的一次提醒，旧的已读不许把它按掉——否则一次误点就再也看不见这台机器，
--      直到有人去查库。
CREATE TABLE IF NOT EXISTS reminder_reads (
  user_id     BIGINT UNSIGNED NOT NULL COMMENT '谁读的',
  vm_id       BIGINT UNSIGNED NOT NULL COMMENT '哪台机器的到期提醒',
  expiry_date DATE NOT NULL COMMENT '读的是哪一次到期；到期日一变这一行就不再压住新的提醒',
  read_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '读的时刻',
  PRIMARY KEY (user_id, vm_id, expiry_date),
  CONSTRAINT fk_reminder_read_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
  CONSTRAINT fk_reminder_read_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='到期提醒的已读：提醒读时现算，这里只存谁读过哪一次到期';

-- 11c. 通知中心的已读（第九十五轮，迁移 0049）
--      四类通知（告警 / 到期提醒 / 回收提醒 / 待办）本体一行都不落库：每一类说的都只是
--      "某个判据此刻成立"，存下来就是第二份真值，事实变了没人纠正它（见 app/notify.py 顶上那段）。
--      这里只存"谁看过哪一条的哪一次"。`note_key` 是**发生签名**而不是内容：
--      签名怎么拼只由 app/notify.py 说了算，标题正文都是判据的派生值，抄进库里就会过期。
--      `kind` 里没有 due：到期那一类的已读住在 11b，系统设置页与通知中心点的是同一件事，
--      动的是同一张表——两处各记一份迟早打脸。故意不给对象建外键：签名里的机器可能哪天就注销，
--      一行已读比它的对象活得久不是异常，是常态。
CREATE TABLE IF NOT EXISTS notification_reads (
  user_id  BIGINT UNSIGNED NOT NULL COMMENT '谁读的',
  kind     ENUM('alert','recycle','todo') NOT NULL COMMENT '哪一类通知的已读：告警 / 回收提醒 / 待办',
  note_key VARCHAR(96) NOT NULL COMMENT '发生签名（<对象>:<让它成为新事实的那一天>），构造唯一出处在 app/notify.py',
  read_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '读的时刻',
  PRIMARY KEY (user_id, kind, note_key),
  KEY idx_note_reads_time (user_id, read_at),
  CONSTRAINT fk_note_reads_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知中心的已读：四类通知读时现算，这里只存谁看过哪一条的哪一次';

-- 11d. 可审计通知收件箱。旧表保留给历史功能与回退；这一组记录的是不可丢失的事件事实。
CREATE TABLE IF NOT EXISTS notification_events (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  open_key VARCHAR(191) NULL COMMENT '开放态事实的幂等键；解决后置空，复发才会新建',
  kind VARCHAR(32) NOT NULL COMMENT 'alert / due / recycle / todo',
  severity ENUM('critical','high','medium','low') NOT NULL DEFAULT 'medium',
  title VARCHAR(255) NOT NULL,
  detail TEXT NULL,
  resource_type VARCHAR(32) NULL,
  resource_id VARCHAR(64) NULL,
  resource_label VARCHAR(255) NULL,
  vm_id BIGINT UNSIGNED NULL,
  archive_vm_id BIGINT UNSIGNED NULL,
  source_host_id BIGINT UNSIGNED NULL,
  observed_at DATETIME NULL COMMENT '源事实的观测时刻；切换基线可早于事件创建时刻',
  origin ENUM('live','cutover') NOT NULL DEFAULT 'live',
  state ENUM('open','claimed','resolved','closed') NOT NULL DEFAULT 'open',
  claimed_by BIGINT UNSIGNED NULL,
  claimed_at DATETIME NULL,
  resolved_at DATETIME NULL,
  closed_at DATETIME NULL,
  resolution_note VARCHAR(1000) NULL,
  payload JSON NULL COMMENT '对象与判据的不可变快照；不得存储凭据',
  next_remind_at DATETIME NULL,
  last_reminded_at DATETIME NULL,
  remind_cycle INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '当前催办周期号，认领超时自动退回 open 时 +1',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_notification_open_key (open_key),
  KEY idx_notification_events_state (state, created_at),
  KEY idx_notification_events_kind (kind, created_at),
  KEY idx_notification_events_remind (state, next_remind_at),
  KEY idx_notification_events_vm (vm_id, created_at),
  CONSTRAINT fk_notification_events_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE SET NULL,
  CONSTRAINT fk_notification_events_source FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE SET NULL,
  CONSTRAINT fk_notification_events_claimed FOREIGN KEY (claimed_by) REFERENCES users(id) ON DELETE SET NULL,
  KEY idx_notification_events_archive (archive_vm_id),
  CONSTRAINT fk_notification_events_archive FOREIGN KEY (archive_vm_id) REFERENCES vm_archive(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知事件：一件可追溯事实一行';

CREATE TABLE IF NOT EXISTS notification_recipients (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  event_id BIGINT UNSIGNED NOT NULL,
  user_id BIGINT UNSIGNED NULL,
  recipient_name VARCHAR(128) NOT NULL COMMENT '投递时冻结的显示名',
  recipient_email VARCHAR(128) NULL COMMENT '投递时冻结的邮箱',
  recipient_role ENUM('system_group','owner') NOT NULL,
  in_app_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  read_at DATETIME NULL,
  acknowledged_at DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uk_notification_recipient (event_id, user_id),
  KEY idx_notification_recipient_inbox (user_id, read_at, created_at),
  CONSTRAINT fk_notification_recipients_event FOREIGN KEY (event_id) REFERENCES notification_events(id) ON DELETE CASCADE,
  CONSTRAINT fk_notification_recipients_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知收件人与阅读事实';

CREATE TABLE IF NOT EXISTS notification_deliveries (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  delivery_key VARCHAR(191) NOT NULL COMMENT '事件、收件人、渠道、用途、序号的幂等键',
  event_id BIGINT UNSIGNED NOT NULL,
  recipient_id BIGINT UNSIGNED NOT NULL,
  batch_id VARCHAR(64) NULL COMMENT '同一封汇总邮件对应的投递批次',
  delivery_email VARCHAR(128) NULL COMMENT '手动投递时的收件邮箱快照',
  channel ENUM('station','email') NOT NULL,
  purpose ENUM('initial','reminder','manual') NOT NULL,
  status ENUM('queued','sending','sent','failed','blocked','skipped') NOT NULL DEFAULT 'queued',
  attempts SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  available_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  locked_at DATETIME NULL,
  sent_at DATETIME NULL,
  error VARCHAR(255) NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_notification_delivery_key (delivery_key),
  KEY idx_notification_deliveries_queue (channel, status, available_at),
  KEY idx_notification_deliveries_event (event_id, created_at),
  KEY idx_notification_deliveries_batch (batch_id),
  CONSTRAINT fk_notification_deliveries_event FOREIGN KEY (event_id) REFERENCES notification_events(id) ON DELETE CASCADE,
  CONSTRAINT fk_notification_deliveries_recipient FOREIGN KEY (recipient_id) REFERENCES notification_recipients(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知投递结果';

CREATE TABLE IF NOT EXISTS notification_actions (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  event_id BIGINT UNSIGNED NOT NULL,
  actor_id BIGINT UNSIGNED NULL,
  actor_name VARCHAR(128) NOT NULL COMMENT '操作人显示名快照',
  action ENUM('created','read','acknowledged','claimed','resolved','closed','comment','reminded','condition_cleared','unclaimed','recipient_synced','manual_delivery') NOT NULL COMMENT '通知操作记录',
  remind_cycle INT UNSIGNED NULL COMMENT '只有 action=reminded 才写：这一次催办发生在事件的第几个周期，其余动作留 NULL',
  note VARCHAR(1000) NULL,
  detail JSON NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_notification_actions_event (event_id, created_at),
  CONSTRAINT fk_notification_actions_event FOREIGN KEY (event_id) REFERENCES notification_events(id) ON DELETE CASCADE,
  CONSTRAINT fk_notification_actions_actor FOREIGN KEY (actor_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知操作时间线';

-- 12. 系统设置
CREATE TABLE IF NOT EXISTS system_settings (
  id          BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  setting_key VARCHAR(64) NOT NULL,
  value_json  JSON NOT NULL,
  description VARCHAR(255) NULL,
  updated_by  VARCHAR(64) NULL,
  created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_setting_key (setting_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='可视化配置项';

CREATE TABLE IF NOT EXISTS service_workflow_config (
  id TINYINT UNSIGNED PRIMARY KEY,
  config_json JSON NOT NULL,
  revision INT UNSIGNED NOT NULL DEFAULT 0,
  updated_by VARCHAR(64) NULL,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='服务流程配置';

-- 13. 前端导航菜单（两级：分组 + 菜单项）
CREATE TABLE IF NOT EXISTS nav_menus (
  id         BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  parent_id  BIGINT UNSIGNED NULL COMMENT 'NULL=分组；否则指向所属分组',
  menu_key   VARCHAR(64) NOT NULL COMMENT '与前端 ViewKey 对齐，分组用独立 key',
  label      VARCHAR(64) NOT NULL COMMENT '菜单显示名',
  icon       VARCHAR(64) NULL COMMENT 'lucide 图标名，分组可为空',
  route_path VARCHAR(128) NULL COMMENT '如 /overview，分组为空',
  desc_text  VARCHAR(255) NULL COMMENT '页头副标题',
  sort_order INT NOT NULL DEFAULT 0,
  visible    TINYINT NOT NULL DEFAULT 1 COMMENT '0=隐藏入口，不删数据',
  roles      VARCHAR(127) NULL COMMENT '允许角色逗号分隔，NULL=全部',
  updated_by VARCHAR(64) NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_menu_key (menu_key),
  KEY idx_menu_parent (parent_id, sort_order),
  CONSTRAINT fk_menu_parent FOREIGN KEY (parent_id) REFERENCES nav_menus(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='前端菜单树：显示属性 DB 可控，组件映射在前端';

-- 13b. 用户偏好（只影响本人的界面，与 system_settings 的全局配置分开：
--      往全局表里塞 user:12:xxx 这种键，以后没人分得清哪些是每用户的）
--      值里存栏位的内部 id 而不是中文栏名——栏名改名（本项目有先例）不该把用户的勾选冲掉
CREATE TABLE IF NOT EXISTS user_preferences (
  id         BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  user_id    BIGINT UNSIGNED NOT NULL,
  pref_key   VARCHAR(64) NOT NULL COMMENT '偏好维度，如 ledger.columns',
  value_json JSON NOT NULL COMMENT '偏好内容，存栏位的内部 id 而不是中文栏名',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_pref_user_key (user_id, pref_key),
  CONSTRAINT fk_pref_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='用户偏好：只影响本人界面，不写审计';

-- 13c. 物理机 SSH 硬件采集留痕
--      面板用数据源登记的账户登录主机读 sysfs（整机型号、网卡速率），这是真实环境，
--      每次登录都要说得出是谁触发的、连的哪个地址、读到还是失败。detail 里只有链路
--      结论或失败原因，口令从不入库。
CREATE TABLE IF NOT EXISTS hw_probe_logs (
  id             BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  source_host_id BIGINT UNSIGNED NOT NULL,
  api_addr       VARCHAR(128) NOT NULL COMMENT '本次连接的主机地址（取自 pve_hosts，不接受外部输入）',
  account        VARCHAR(64)  NOT NULL COMMENT '登录用的系统账户名，只存名字',
  operator       VARCHAR(64)  NOT NULL COMMENT '点刷新的那个人',
  ok             TINYINT      NOT NULL COMMENT '1=读到 0=没读到',
  model          VARCHAR(128) NULL COMMENT '厂商 + 机型名',
  detail         JSON         NULL COMMENT '逐网口链路结论或失败原因',
  occurred_at    DATETIME     NOT NULL,
  KEY idx_hwprobe_host_time (source_host_id, occurred_at),
  KEY idx_hwprobe_time (occurred_at),
  CONSTRAINT fk_hwprobe_host FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='物理机 SSH 硬件采集留痕：只插入，禁止 UPDATE/DELETE';

-- 13d. 定时扫描配置（只此一行，id 固定为 1）
--      本期只把配置存下来：没有排程器，没有任何东西到点自己扫。
--      间隔存档位键而不是汉字——将来真要排程得按间隔算下一次的时间，读 "每小时" 算不出来。
--      扫描目标在 13e 那张子表里，这里不再有 segment_id：一条目标时那一栏够用，
--      多条目标时它是"一栏装一个列表"，那是把引用塞进标量，删一条规划只能整栏清空。
CREATE TABLE IF NOT EXISTS scan_schedules (
  id           TINYINT UNSIGNED NOT NULL PRIMARY KEY,
  enabled      TINYINT      NOT NULL DEFAULT 0,
  cron_expr    VARCHAR(32)  NULL COMMENT 'crontab 五段：分 时 日 月 周（本机时区），NULL=没有可用时刻表',
  updated_by   VARCHAR(64)  NULL COMMENT '最后一次改配置的人',
  created_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='定时扫描配置：只存不跑，本期无排程器';

-- 13e. 定时扫描的网段目标（一行一条；一张子表而不是 JSON 数组列，因为这是引用）
--      删掉一条网段规划时这一行跟着 CASCADE 消失，剩下的目标照样有效——
--      老写法（scan_schedules.segment_id + ON DELETE SET NULL）在多条目标时会把没被删的那几条一起清空。
--      存编号不存标签文字：标签能改名，改名后配置要还指着同一条规划（第四十六轮定的口径）。
--      这一张表一行都没有 = 全部启用网段，与老配置里 segment_id IS NULL 同义。
CREATE TABLE IF NOT EXISTS scan_schedule_segments (
  schedule_id  TINYINT UNSIGNED NOT NULL COMMENT '哪一份定时配置，本期只有 id=1 这一行',
  segment_id   BIGINT UNSIGNED NOT NULL COMMENT '一条扫描目标（网段规划的内部编号，标签不入库）',
  PRIMARY KEY (schedule_id, segment_id),
  CONSTRAINT fk_scan_tgt_sched FOREIGN KEY (schedule_id) REFERENCES scan_schedules(id) ON DELETE CASCADE,
  CONSTRAINT fk_scan_tgt_seg FOREIGN KEY (segment_id) REFERENCES network_segments(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='定时扫描的网段目标：一行一条，空清单=全部启用网段';

-- 13f. 平台定时任务（第八十三轮起：这一张表既是配置，也带上一轮运行的快照）
--      13d/13e 那两张扫描专用表原地保留作归档，代码不再读写它们——一份配置两个真值就坏了。
--      按 job_key 认任务而不是"id 固定为 1 的那一行"：平台会有的任务不止一个。
--      params_json 只装标量参数（超时、阈值这类），引用型目标一律进 13g 那张子表。
--      id 只是自增壳子（每次保存都会吃掉一个号），代码从头到尾只认 job_key。
CREATE TABLE IF NOT EXISTS scheduled_jobs (
  id             INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  job_key        VARCHAR(32)  NOT NULL COMMENT '任务标识；有哪些任务是代码里 JOB_KEYS 说了算，这里只是它的配置行',
  enabled        TINYINT      NOT NULL DEFAULT 0 COMMENT '0=到点什么都不动，排程进程压根不登记它',
  cron_expr      VARCHAR(64)  NULL COMMENT 'crontab 五段：分 时 日 月 周，按 SCHEDULER_TZ 的墙上时钟（默认北京时间）；NULL=没有可用时刻表',
  params_json    JSON         NULL COMMENT '各任务自己的标量参数；引用型目标不进这里，走子表',
  updated_by     VARCHAR(64)  NULL COMMENT '最后一次改配置的人',
  created_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '这一行第一次存下来的时刻',
  updated_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最后一次改配置的时刻；迁移搬家也会碰它，不等于有人在页面上点过保存',
  last_run_at    DATETIME NULL COMMENT '上一轮开始发的时刻；没跑过就是 NULL',
  last_finish_at DATETIME NULL COMMENT '上一轮结束的时刻；还在跑就是 NULL',
  last_status    ENUM('running','ok','failed','skipped') NULL COMMENT '上一轮结果；skipped=没抢到锁，本轮归本轮，不补',
  last_error     VARCHAR(255) NULL COMMENT '上一轮为什么失败，一句话说清，不堆栈',
  UNIQUE KEY uk_job_key (job_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='平台定时任务：配置 + 上一轮运行的快照';

-- 13g. 定时任务的目标网段（仍是引用子表，一行一条）
--      为什么不塞进 params_json：删一条网段规划时这一行要跟着 CASCADE 消失，数组列没这层保护。
--      挂在 job_key 上：一个 key 一个任务，第三个任务不必抢那唯一一行。
--      这一张表对某个 key 一行都没有 = 全部启用网段，与老配置里 segment_id IS NULL 同义。
CREATE TABLE IF NOT EXISTS scheduled_job_segments (
  job_key    VARCHAR(32)       NOT NULL COMMENT '哪一份定时任务',
  segment_id BIGINT UNSIGNED   NOT NULL COMMENT '一条扫描目标（网段规划的内部编号，标签不入库）',
  PRIMARY KEY (job_key, segment_id),
  CONSTRAINT fk_job_seg_job FOREIGN KEY (job_key) REFERENCES scheduled_jobs(job_key) ON DELETE CASCADE,
  CONSTRAINT fk_job_seg_seg FOREIGN KEY (segment_id) REFERENCES network_segments(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='定时任务的网段目标：一行一条，空清单=全部启用网段';

-- 13h. 定时任务的运行留痕（第八十三轮）：一次运行一行，所有任务共用这一张。
--      各任务自己的留痕表记的是"每台机器/每个地址"，没有"这一轮整体成没成、跑了多久、谁点的"这一层；
--      没有它，系统设置页要说"上次成功是几点"就只能为每个任务各写一段 SQL。
--      `trigger` 是 MySQL 保留字，这一栏叫 fired_by。
--      这一张**不挂外键**：两张配置子表挂外键是为了"删掉规划时目标跟着消失"，留痕要的相反——
--      它要比配置活得久。而且 liveness_probe 此刻还没有配置行（没人保存过那份定时设置），
--      挂了外键的话页面上「探测」点一次就撞 1452 变 500，记痕的表把被记的动作打挂了。
--      key 的合法性由 jobs.start_run 按 JOB_KEYS 判。
CREATE TABLE IF NOT EXISTS job_runs (
  id           BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  job_key      VARCHAR(32) NOT NULL COMMENT '哪个任务；取值与代码里的 JOB_KEYS 同源，没有配置行的任务也要记下手点的那一轮',
  started_at   DATETIME NOT NULL COMMENT '这一轮开始的时刻',
  finished_at  DATETIME NULL COMMENT '结束的时刻；还在跑就是 NULL',
  duration_ms  INT UNSIGNED NULL COMMENT '跑了多久',
  fired_by     ENUM('schedule','manual') NOT NULL COMMENT '到点自己跑的还是人点的',
  actor        VARCHAR(64) NULL COMMENT '人点的是谁；排程固定写 scheduler',
  status       ENUM('running','ok','failed','skipped') NOT NULL COMMENT 'skipped=没抢到锁或表达式读不出，不算失败',
  rows_written INT UNSIGNED NULL COMMENT '这一轮往自己的留痕表里写了几行',
  error        VARCHAR(255) NULL COMMENT '失败原因一句话',
  KEY idx_job_runs_key_started (job_key, started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='定时任务运行留痕：一次运行一行，所有任务共用这张';

-- 13i. 邮件发送留痕（第八十八轮）：一封信一个收件人一行。
--      为什么要有这张表：SMTP 是平台唯一一条往自己外面发东西的通道，"发出去了没有"必须问得出，
--      否则将来到期提醒接进来，运维只能说"配置填好了"而拿不出一句"那天几点几分投给了谁"。
--      正文不落库：它是配置的派生值，存下来就多出第二份真值，改一次文案历史行全失真。
--      凭证不落这张表，也不落任何日志。
--      与 job_runs 同一口径**不挂外键**：收件人可以压根不是 users 里的某个人（测试发送就是如此），
--      而留痕要比配置行、比用户行都活得久。
CREATE TABLE IF NOT EXISTS email_logs (
  id         BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  sent_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '投递的时刻（会话时区）',
  kind       VARCHAR(32) NOT NULL COMMENT '哪条通道发的；取值与代码里的 MAIL_KINDS 同源（test / notification）',
  recipient  VARCHAR(254) NOT NULL COMMENT '收件人地址；一封一行，部分收件人被拒时只有那几行 ok=0',
  subject    VARCHAR(255) NOT NULL COMMENT '邮件主题；正文不落库',
  ok         TINYINT(1) NOT NULL COMMENT '1=服务器收下了这个收件人，不等于人已读到',
  smtp_code  SMALLINT UNSIGNED NULL COMMENT '失败时服务器回的那个数；发成功是 NULL（这版 smtplib 拿不到成功侧回码），没走到那一步也是 NULL',
  error      VARCHAR(255) NULL COMMENT '失败原因一句话，绝不含凭证',
  actor      VARCHAR(64) NULL COMMENT '人点的是谁；排程固定写 scheduler',
  KEY idx_email_logs_sent (sent_at),
  KEY idx_email_logs_recipient (recipient)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='邮件发送留痕：一封信一个收件人一行，发没发出去以这张表为准';

-- 13j. 排程进程心跳（第九十轮）：**只有一行**，说"此刻是哪个进程在排程、它还活着吗"。
--      为什么要它：那颗「运行正常」原来只能证明进程活着，而运维要的是"活着**并且**按点在拉任务"。
--      心跳挂在**独立的 job** 上（不挂在判到点那一跳上）——一轮任务同步跑三分半钟，那期间
--      判到点的那只 job 被 max_instances 跳过，若心跳跟着它一起停，页面就会在一切正常时报故障。
--      `started_at` 由库里 NOW() 落：它同时是"流水为空"时到点判据的起算基准，过去那一档用的是
--      进程自己的 time.monotonic()，与库里的时刻不同源，页面与发牌就会各算一套。
CREATE TABLE IF NOT EXISTS scheduler_state (
  id                 TINYINT UNSIGNED NOT NULL PRIMARY KEY COMMENT '恒为 1：这张表只有一行',
  pid                INT NOT NULL COMMENT '排程进程的进程号；两个进程抢着写这一行时它是对不上的那一个',
  hostname           VARCHAR(255) NOT NULL COMMENT '哪台机器上的进程在排程',
  started_at         DATETIME NOT NULL COMMENT '本进程启动时刻（库里 NOW() 落的），也是空流水时的起算基准',
  last_heartbeat_at  DATETIME NOT NULL COMMENT '最后一次心跳，与任务跑到哪一步无关',
  tick_seconds       SMALLINT UNSIGNED NOT NULL COMMENT '判到点的间隔',
  heartbeat_seconds  SMALLINT UNSIGNED NOT NULL COMMENT '心跳间隔',
  updated_at         DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='排程进程心跳：只有一行，说此刻是哪个进程在排程、它还活着吗';

-- 13k. 物理机面板「关注存储」（第一百零五轮）：**全站共用一份**，按（数据源, 节点）一行。
--      为什么进库而不住浏览器：用户原话「换个浏览器、清一下缓存，又得重新设置关注的存储」。
--      为什么不学 user_preferences 分用户：他点名「这个不用区分用户」——这是面板的展示口径
--      （拿哪几个池子做容量对比），不是某个人勾了哪几栏界面。
--      为什么一栏 JSON 数组而不是子表：存储池不是库里的引用（没有 storages 表，名字来自 PVE
--      现读），删一个池不该由外键来动这一行；与 user_preferences.value_json 同一做法。
CREATE TABLE IF NOT EXISTS node_storage_focus (
  source_host_id BIGINT UNSIGNED NOT NULL COMMENT '哪个数据源。节点名跨集群会重复（现场两个集群都叫 node-01），只按节点名会把两台并成一台',
  node           VARCHAR(64) NOT NULL COMMENT 'PVE 节点名。读不到节点清单的那一台不进这张表——它本轮也没有存储池可关注',
  storage_names  JSON NOT NULL COMMENT '关注哪几个存储池，存 PVE 的 storage id 而不是显示名。空数组 = 明确一个都不关注；没有这一行 = 自动选择',
  updated_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最后一次改的时刻；是谁改的去审计页查，这里不抄第二份',
  PRIMARY KEY (source_host_id, node),
  CONSTRAINT fk_focus_source FOREIGN KEY (source_host_id) REFERENCES pve_hosts(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='物理机面板关注存储：全站共用，按（数据源, 节点）一行';

-- 14. 库级元信息
CREATE TABLE IF NOT EXISTS db_meta (
  meta_key   VARCHAR(64) NOT NULL PRIMARY KEY,
  meta_value VARCHAR(255) NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='schema 版本与初始化时间';

CREATE TABLE IF NOT EXISTS resource_samples (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  source_host_id BIGINT UNSIGNED NOT NULL,
  sample_kind VARCHAR(16) NOT NULL,
  sampled_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  success TINYINT NOT NULL,
  payload JSON NULL,
  error VARCHAR(500) NULL,
  INDEX idx_resource_kind_time (sample_kind, sampled_at),
  INDEX idx_resource_source_kind_time (source_host_id, sample_kind, sampled_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='节点资源只读采样';

-- 团队负责人引用 users.id，但 teams 建表在 users 之前，只能建完再补外键。
ALTER TABLE teams
  ADD CONSTRAINT fk_teams_leader FOREIGN KEY (leader_user_id)
  REFERENCES users(id) ON DELETE SET NULL;

-- 服务工单及步骤


CREATE TABLE IF NOT EXISTS service_ticket_steps (
        id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        ticket_id BIGINT UNSIGNED NOT NULL,
        attempt INT UNSIGNED NOT NULL,
        step_key VARCHAR(32) NOT NULL,
        step_order SMALLINT UNSIGNED NOT NULL,
        label VARCHAR(64) NOT NULL,
        status VARCHAR(16) NOT NULL,
        detail VARCHAR(500) NULL,
        started_at DATETIME(6) NULL,
        finished_at DATETIME(6) NULL,
        UNIQUE KEY uk_ticket_step (ticket_id, attempt, step_key),
        KEY idx_ticket_step_order (ticket_id, attempt, step_order),
        CONSTRAINT fk_ticket_step FOREIGN KEY (ticket_id) REFERENCES service_tickets(id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='工单步骤及完成情况';

CREATE TABLE IF NOT EXISTS service_ticket_events (
        id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        ticket_id BIGINT UNSIGNED NOT NULL,
        attempt INT UNSIGNED NOT NULL,
        event_type VARCHAR(32) NOT NULL,
        actor_id BIGINT UNSIGNED NULL,
        actor_name VARCHAR(128) NOT NULL,
        detail TEXT NULL,
        payload JSON NULL,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        KEY idx_ticket_event (ticket_id, id),
        KEY idx_ticket_actor (actor_id, ticket_id),
        CONSTRAINT fk_ticket_event FOREIGN KEY (ticket_id) REFERENCES service_tickets(id) ON DELETE RESTRICT,
        CONSTRAINT fk_ticket_actor FOREIGN KEY (actor_id) REFERENCES users(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='工单不可覆盖的操作记录';

CREATE TABLE IF NOT EXISTS service_ticket_candidates (
        id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        ticket_id BIGINT UNSIGNED NOT NULL,
        attempt INT UNSIGNED NOT NULL,
        source_host_id BIGINT UNSIGNED NOT NULL,
        source_name VARCHAR(64) NOT NULL,
        node_name VARCHAR(64) NOT NULL,
        storage_name VARCHAR(128) NOT NULL,
        template_id BIGINT UNSIGNED NOT NULL,
        template_vmid INT UNSIGNED NOT NULL,
        rank_no INT UNSIGNED NOT NULL,
        collected_at VARCHAR(32) NOT NULL,
        UNIQUE KEY uk_ticket_candidate (ticket_id, attempt, source_host_id, node_name, storage_name),
        KEY idx_ticket_candidate_rank (ticket_id, attempt, rank_no),
        CONSTRAINT fk_ticket_candidate FOREIGN KEY (ticket_id) REFERENCES service_tickets(id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='工单资源候选快照';

CREATE TABLE IF NOT EXISTS service_ticket_reservations (
        id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        ticket_id BIGINT UNSIGNED NOT NULL,
        source_host_id BIGINT UNSIGNED NOT NULL,
        vmid INT UNSIGNED NOT NULL,
        ip VARCHAR(45) NOT NULL,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        UNIQUE KEY uk_reservation_ticket (ticket_id),
        UNIQUE KEY uk_reservation_ip (ip),
        UNIQUE KEY uk_reservation_vmid (source_host_id, vmid),
        CONSTRAINT fk_ticket_reservation FOREIGN KEY (ticket_id) REFERENCES service_tickets(id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='未释放的工单地址与虚拟机编号预留';

CREATE TABLE IF NOT EXISTS service_ticket_assessments (
        ticket_id BIGINT UNSIGNED PRIMARY KEY,
        due_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        runs INT UNSIGNED NOT NULL DEFAULT 0,
        KEY idx_assessment_due (due_at, ticket_id),
        CONSTRAINT fk_assessment_ticket FOREIGN KEY (ticket_id) REFERENCES service_tickets(id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='待评估工单、下次调度时间及领取次数';

CREATE TABLE IF NOT EXISTS service_instance_templates (
        revision INT UNSIGNED PRIMARY KEY,
        system_disk VARCHAR(8) NOT NULL,
        data_disk VARCHAR(8) NOT NULL,
        disk_format ENUM('qcow2','raw') NOT NULL,
        ssd BOOLEAN NOT NULL,
        discard BOOLEAN NOT NULL,
        iothread BOOLEAN NOT NULL,
        dns VARCHAR(45) NOT NULL,
        confirm_minutes SMALLINT UNSIGNED NOT NULL,
        created_by VARCHAR(64) NOT NULL,
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        CONSTRAINT chk_instance_disks CHECK (system_disk <> data_disk),
        CONSTRAINT chk_instance_timeout CHECK (confirm_minutes BETWEEN 1 AND 1440)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='虚拟机创建模板，按版本追加，最高版本生效';

INSERT IGNORE INTO service_instance_templates
        (revision,system_disk,data_disk,disk_format,ssd,discard,iothread,dns,confirm_minutes,created_by)
        VALUES (1,'scsi0','scsi1','qcow2',1,1,1,'114.114.114.114',30,'系统');

CREATE TABLE IF NOT EXISTS service_instance_runs (
        ticket_id BIGINT UNSIGNED PRIMARY KEY,
        template_revision INT UNSIGNED NOT NULL,
        generation INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '每次人工接续递增，保留全部历史步骤',
        state ENUM('active','manual','delivered') NOT NULL,
        step_key VARCHAR(24) NOT NULL,
        due_at DATETIME(6) NULL COMMENT '下次领取时间，暂停或完成时为空',
        claim_seq BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '阻止过期任务回写',
        unknown_since DATETIME(6) NULL COMMENT '连续无法确定结果的起点',
        started_vm_at DATETIME(6) NULL,
        verify_after DATETIME(6) NULL,
        vm_id BIGINT UNSIGNED NULL,
  archive_vm_id BIGINT UNSIGNED NULL,
        instance_uuid VARCHAR(64) NULL,
        source_node VARCHAR(64) NULL,
        password_enc TEXT NULL COMMENT '交付前的加密口令，交付时转存台账',
        approved_json JSON NOT NULL COMMENT '审批时目标、网络和执行参数快照，不含凭据',
        created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
        delivered_at DATETIME(6) NULL,
        KEY idx_instance_due (state,due_at,ticket_id),
        UNIQUE KEY uk_instance_vm (vm_id),
        CONSTRAINT fk_instance_ticket FOREIGN KEY (ticket_id) REFERENCES service_tickets(id) ON DELETE RESTRICT,
        CONSTRAINT fk_instance_template FOREIGN KEY (template_revision) REFERENCES service_instance_templates(revision) ON DELETE RESTRICT,
        CONSTRAINT fk_instance_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE SET NULL,
  KEY idx_service_instance_runs_archive (archive_vm_id),
  CONSTRAINT fk_service_instance_runs_archive FOREIGN KEY (archive_vm_id) REFERENCES vm_archive(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='每个已审批工单一条实例执行记录';

CREATE TABLE IF NOT EXISTS service_instance_steps (
        ticket_id BIGINT UNSIGNED NOT NULL,
        generation INT UNSIGNED NOT NULL,
        step_no TINYINT UNSIGNED NOT NULL,
        step_key VARCHAR(24) NOT NULL,
        label VARCHAR(48) NOT NULL,
        state ENUM('pending','checking','submitting','running','confirming','done','skipped','failed','manual') NOT NULL,
        upid VARCHAR(256) NULL COMMENT 'PVE 异步任务标识，含实际执行节点',
        detail VARCHAR(500) NULL,
        started_at DATETIME(6) NULL,
        finished_at DATETIME(6) NULL,
        PRIMARY KEY (ticket_id,generation,step_no),
        UNIQUE KEY uk_instance_step (ticket_id,generation,step_key),
        CONSTRAINT fk_instance_step_run FOREIGN KEY (ticket_id) REFERENCES service_instance_runs(ticket_id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='按执行轮次记录操作结果与任务标识';
