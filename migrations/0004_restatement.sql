-- migrations/0004_restatement.sql — 历史修正表 + 覆盖视图（不改旧行；唯一作者：千问）
-- 依据 01-详细设计 §2.4。幂等：表 CREATE IF NOT EXISTS；视图 DROP IF EXISTS 后重建（视图定义变更需重建生效）。
-- 依赖：daily_kline（0001）须先应用；视图显式列名（§2.6-9 禁 SELECT *），加列须同步本视图。

CREATE TABLE IF NOT EXISTS restatement (
  id INTEGER PRIMARY KEY,
  market TEXT NOT NULL, code TEXT NOT NULL, date TEXT NOT NULL,
  field  TEXT NOT NULL CHECK(field IN ('open','high','low','close','volume','amount_cents')),  -- P0-3：修正金额走 amount_cents(分)
  old_value REAL, new_value REAL, reason TEXT NOT NULL,
  approved_by TEXT NOT NULL,     -- 审批人/裁定编号，可审计
  applied_at TEXT NOT NULL,
  UNIQUE(market, code, date, field));

-- 查询一律走视图：原始表不可变 + 修正可见。先删后建，保证重放得到当前定义。
DROP VIEW IF EXISTS v_daily_kline;
CREATE VIEW v_daily_kline AS
SELECT k.market, k.code, k.date,
  COALESCE(r_o.new_value, k.open)          AS open,
  COALESCE(r_h.new_value, k.high)          AS high,
  COALESCE(r_l.new_value, k.low)           AS low,
  COALESCE(r_c.new_value, k.close)         AS close,
  COALESCE(r_v.new_value, k.volume)        AS volume,
  COALESCE(r_a.new_value, k.amount_cents)  AS amount_cents,   -- P0-3
  k.provider, k.as_of,                                       -- §2.6-9：加列须同步视图显式名
  k.src, k.ingested_at
FROM daily_kline k
LEFT JOIN restatement r_o ON r_o.market=k.market AND r_o.code=k.code AND r_o.date=k.date AND r_o.field='open'
LEFT JOIN restatement r_h ON r_h.market=k.market AND r_h.code=k.code AND r_h.date=k.date AND r_h.field='high'
LEFT JOIN restatement r_l ON r_l.market=k.market AND r_l.code=k.code AND r_l.date=k.date AND r_l.field='low'
LEFT JOIN restatement r_c ON r_c.market=k.market AND r_c.code=k.code AND r_c.date=k.date AND r_c.field='close'
LEFT JOIN restatement r_v ON r_v.market=k.market AND r_v.code=k.code AND r_v.date=k.date AND r_v.field='volume'
LEFT JOIN restatement r_a ON r_a.market=k.market AND r_a.code=k.code AND r_a.date=k.date AND r_a.field='amount_cents';
