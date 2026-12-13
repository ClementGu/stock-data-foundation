-- migrations/0007_symbol_status_audit.sql — suspended 状态审计独立表
-- 依据：#49 重做设计稿 v6（2026-12-14 收口）；主持人 04:25 裁定「独立审计表落地，
--        不给 symbol_registry 加列」（与 R4 sig_phase 独立表同思路）。
-- 语义：身份快照在 symbol_registry（0006）；「为什么停牌 / 从哪天停更 / 何时检查」
--       落本表（状态历史）。只落 suspended 行；reason 二选一，来源权威。
-- 幂等：CREATE TABLE IF NOT EXISTS；重放安全；无 UPDATE/DELETE（配合 P0-3 禁删红线）。

CREATE TABLE IF NOT EXISTS symbol_status_audit (
  market       TEXT NOT NULL,
  code         TEXT NOT NULL,
  status       TEXT NOT NULL,
  kind         TEXT NOT NULL,
  reason       TEXT CHECK (reason IN ('authoritative_halt','stale_ge_20d')),
  since        TEXT,              -- 停更/停牌起始日 YYYY-MM-DD
  last_checked TEXT,              -- 最近一次检查日 YYYY-MM-DD
  as_of        TEXT NOT NULL,     -- 快照日（口径时点）
  PRIMARY KEY (market, code, as_of)
) WITHOUT ROWID;

-- 盘后出「当日全部 suspended」清单的最高频查询
CREATE INDEX IF NOT EXISTS idx_status_audit_as_of ON symbol_status_audit(as_of, status);
