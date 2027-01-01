"""建库和增量升级共用的实例创建表定义。"""

DDL = [
    """CREATE TABLE IF NOT EXISTS service_instance_templates (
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
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='虚拟机创建模板，按版本追加，最高版本生效'""",
    """INSERT IGNORE INTO service_instance_templates
        (revision,system_disk,data_disk,disk_format,ssd,discard,iothread,dns,confirm_minutes,created_by)
        VALUES (1,'scsi0','scsi1','qcow2',1,1,1,'114.114.114.114',30,'系统')""",
    """CREATE TABLE IF NOT EXISTS service_instance_runs (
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
        CONSTRAINT fk_instance_vm FOREIGN KEY (vm_id) REFERENCES vms(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='每个已审批工单一条实例执行记录'""",
    """CREATE TABLE IF NOT EXISTS service_instance_steps (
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
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='按执行轮次记录操作结果与任务标识'""",
]
