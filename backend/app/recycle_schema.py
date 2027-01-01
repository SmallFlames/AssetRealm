"""回收工单执行队列和不可变资产档案。"""
TABLES = [
    """CREATE TABLE IF NOT EXISTS service_recycle_runs (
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
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='虚拟机回收工单与 PVE 操作状态'""",
    """CREATE TABLE IF NOT EXISTS vm_archive (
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
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='已回收虚拟机只读台账'""",
    """CREATE TABLE IF NOT EXISTS vm_archive_history (
        vm_id BIGINT UNSIGNED PRIMARY KEY,
        checks_json JSON NOT NULL,
        reminder_reads_json JSON NOT NULL,
        CONSTRAINT fk_archive_history FOREIGN KEY (vm_id) REFERENCES vm_archive(id) ON DELETE RESTRICT
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='回收前的探测及提醒阅读历史'""",
]

LINKS = ("vm_change_logs", "recycle_items", "notification_events", "service_instance_runs")
ALTERS = {
    "service_tickets": "ALTER TABLE service_tickets ADD COLUMN kind VARCHAR(24) NOT NULL DEFAULT 'create' AFTER id",
    **{table: f"ALTER TABLE {table} ADD COLUMN archive_vm_id BIGINT UNSIGNED NULL AFTER vm_id, "
       f"ADD KEY idx_{table}_archive (archive_vm_id), "
       f"ADD CONSTRAINT fk_{table}_archive FOREIGN KEY (archive_vm_id) REFERENCES vm_archive(id)"
       for table in LINKS},
}


def migrate(cur):
    from .vm_archive import archive
    cur.execute("SELECT id FROM vms WHERE asset_status='recycled' FOR UPDATE")
    for row in cur.fetchall():
        archive(cur, row["id"], "legacy")
