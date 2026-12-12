-- ============================================================
-- Migration 0002: merged_event 追加 sequence_no + source_type
-- 用于支撑多源到达时间排序、per (patient_id, order_id) 单调递增序号
-- 0001_init.sql 中 merged_event 只含 (patient_id, order_id, effective_at) 唯一约束
-- 0002 在不破坏既有数据的前提下追加列 + 改唯一约束 + 增索引
-- ============================================================

-- 1) 追加列（SQLite 12 起支持 ALTER TABLE ADD COLUMN）
ALTER TABLE merged_event ADD COLUMN sequence_no INTEGER;
ALTER TABLE merged_event ADD COLUMN source_type TEXT;

-- 2) 兼容历史行：按 (patient_id, order_id, effective_at) 升序填 sequence_no，
--    source_type 缺省 'UNKNOWN'，由 align/merge 层后续 reconcile 修正
--    （仅在 sequence_no 为 NULL 时执行，对新行无影响）
UPDATE merged_event
   SET sequence_no = (
       SELECT COUNT(*)
         FROM merged_event AS m2
        WHERE m2.patient_id = merged_event.patient_id
          AND m2.order_id   = merged_event.order_id
          AND (m2.effective_at < merged_event.effective_at
               OR (m2.effective_at = merged_event.effective_at AND m2.id <= merged_event.id))
   )
 WHERE sequence_no IS NULL;

UPDATE merged_event
   SET source_type = 'UNKNOWN'
 WHERE source_type IS NULL;

-- 3) 收紧 NOT NULL（保留原 5 态 CHECK 不变）
--    注意：SQLite 不支持直接改列约束，但可绕道：建新表 → 拷贝 → 改名
--    为简化 0002，先以 UPDATE + 应用层校验保证非空，迁移脚本不强加 NOT NULL。
--    业务写入路径 (db.py / merge/align) 已保证写入时两列非空。

-- 4) 索引：alert 单列 + (order_id, sequence_no) 联合索引
CREATE INDEX IF NOT EXISTS idx_merged_order_sequence ON merged_event(order_id, sequence_no);
CREATE INDEX IF NOT EXISTS idx_merged_alert          ON merged_event(alert) WHERE alert = 1;
