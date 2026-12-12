-- ============================================================
-- Migration 0001: 初始 schema
-- 4 张业务表 (raw_event / merged_event / confirmed_event / failed_event)
-- + audit_log 审计表 + 索引 + 不可改/不可删触发器
-- ============================================================

-- 1) raw_event：HL7 MLLP 入站 + HIS 视图轮询 两源原始事件
CREATE TABLE IF NOT EXISTS raw_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    source_type TEXT NOT NULL CHECK (source_type IN ('HL7','HIS')),
    message_type TEXT,
    control_id  TEXT,

    patient_id  TEXT NOT NULL,
    order_id    TEXT,

    drug_code_atc TEXT,
    drug_name     TEXT,
    dose_value    REAL,
    dose_unit     TEXT,
    route_code    TEXT,
    effective_at  TEXT NOT NULL,
    order_start_at TEXT,
    order_end_at   TEXT,
    order_status   TEXT,

    raw_payload TEXT NOT NULL,
    parsing_failed INTEGER NOT NULL DEFAULT 0,
    parsing_error  TEXT,

    collected_at TEXT NOT NULL,

    state TEXT NOT NULL DEFAULT 'COLLECTED'
        CHECK (state IN ('COLLECTED','MERGED','PENDING_CONFIRM','CONFIRMED','WRITE_FAILED'))
);

CREATE INDEX IF NOT EXISTS idx_raw_patient       ON raw_event(patient_id, effective_at);
CREATE INDEX IF NOT EXISTS idx_raw_order         ON raw_event(order_id);
CREATE INDEX IF NOT EXISTS idx_raw_control       ON raw_event(control_id);
CREATE INDEX IF NOT EXISTS idx_raw_state         ON raw_event(state);
CREATE INDEX IF NOT EXISTS idx_raw_parsing_fail  ON raw_event(parsing_failed);


-- 2) merged_event：多源 UNION 汇聚（0001 版本暂不含 sequence_no / source_type；
--    这两列由 0002 追加以保证升级路径可重现）
CREATE TABLE IF NOT EXISTS merged_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    patient_id TEXT NOT NULL,
    order_id   TEXT NOT NULL,

    arrival_at  TEXT NOT NULL,
    effective_at TEXT NOT NULL,

    drug_code_atc TEXT,
    drug_name     TEXT,
    dose_value    REAL,
    dose_unit     TEXT,
    route_code    TEXT,

    prev_effective_at TEXT,
    prev_dose_value    REAL,
    time_delta_min     REAL,
    dose_delta_pct     REAL,

    alert        INTEGER NOT NULL DEFAULT 0,
    alert_reason TEXT,

    validation_status TEXT,

    merged_at  TEXT NOT NULL,

    state TEXT NOT NULL DEFAULT 'MERGED'
        CHECK (state IN ('COLLECTED','MERGED','PENDING_CONFIRM','CONFIRMED','WRITE_FAILED')),

    UNIQUE(patient_id, order_id, effective_at)
);

CREATE INDEX IF NOT EXISTS idx_merged_patient_effective ON merged_event(patient_id, effective_at);
CREATE INDEX IF NOT EXISTS idx_merged_state             ON merged_event(state);


-- 3) confirmed_event：FHIR POST 2xx 回写落库
CREATE TABLE IF NOT EXISTS confirmed_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    merged_event_id INTEGER NOT NULL,
    patient_id      TEXT NOT NULL,
    order_id        TEXT NOT NULL,

    fhir_resource_id TEXT,
    fhir_post_at     TEXT NOT NULL,
    http_status_code INTEGER NOT NULL,
    request_sha256   TEXT NOT NULL,

    idempotency_key TEXT NOT NULL UNIQUE,

    actor TEXT NOT NULL,

    confirmed_at TEXT NOT NULL,

    state TEXT NOT NULL DEFAULT 'CONFIRMED'
        CHECK (state = 'CONFIRMED')
);

CREATE INDEX IF NOT EXISTS idx_confirmed_patient ON confirmed_event(patient_id);
CREATE INDEX IF NOT EXISTS idx_confirmed_order   ON confirmed_event(order_id);
CREATE INDEX IF NOT EXISTS idx_confirmed_merged  ON confirmed_event(merged_event_id);


-- 4) failed_event：FHIR POST 非 2xx 落库（不静默改数据）
CREATE TABLE IF NOT EXISTS failed_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    merged_event_id INTEGER NOT NULL,
    patient_id      TEXT NOT NULL,
    order_id        TEXT NOT NULL,

    error_code    TEXT NOT NULL,
    http_status_code INTEGER,
    error_body    TEXT,
    request_payload TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,

    idempotency_key TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,

    failed_at TEXT NOT NULL,

    state TEXT NOT NULL DEFAULT 'WRITE_FAILED'
        CHECK (state = 'WRITE_FAILED')
);

CREATE INDEX IF NOT EXISTS idx_failed_patient  ON failed_event(patient_id);
CREATE INDEX IF NOT EXISTS idx_failed_order    ON failed_event(order_id);
CREATE INDEX IF NOT EXISTS idx_failed_error    ON failed_event(error_code);


-- 5) audit_log：状态迁移审计（不可改不可删）
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    actor TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id   INTEGER NOT NULL,
    order_id    TEXT,
    from_state  TEXT NOT NULL,
    to_state    TEXT NOT NULL,
    payload_sha256 TEXT,
    note        TEXT,

    at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_order ON audit_log(order_id);
CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_at     ON audit_log(at);


-- 触发器：audit_log 不可改不可删
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: UPDATE forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only: DELETE forbidden');
END;
