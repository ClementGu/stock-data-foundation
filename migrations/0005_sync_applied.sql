-- migrations/0005_sync_applied.sql — 断点续传 / 重复应用判定表
-- 依据：01-详细设计 §3.4 —— apply.py 写标记用
--   INSERT OR REPLACE INTO sync_applied(date, schema_hash, manifest_sha, applied_at)
--   幂等判据：若 manifest_sha 已在本表内 → 直接跳过（同包重复应用安全）。
-- 幂等：CREATE TABLE IF NOT EXISTS；重放安全。非破坏，无 UPDATE/DELETE。
-- PK = manifest_sha：包唯一指纹，天然防重复入表（§3.4 幂等落点）。

CREATE TABLE IF NOT EXISTS sync_applied (
  manifest_sha TEXT PRIMARY KEY,   -- 包唯一指纹；已在表内即视为已应用（§3.4 幂等）
  date         TEXT NOT NULL,       -- 交易日 YYYY-MM-DD
  schema_hash  TEXT NOT NULL,       -- 应用后 market.db 的 schema 指纹
  applied_at   TEXT NOT NULL        -- RFC3339 +08:00
) WITHOUT ROWID;

-- 断点续传需按交易日定位「最后已应用日」→ date 索引 [§3.5 C5]
CREATE INDEX IF NOT EXISTS idx_sync_applied_date ON sync_applied(date);
