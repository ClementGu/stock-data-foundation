-- migrations/0001_init.sql — daily_kline 建表（市场库权威行情，唯一作者：千问）
-- 依据 contracts/market/schema.sql 与 field_contract.yaml；本文件须与二者保持一致。
-- 幂等：CREATE ... IF NOT EXISTS，重放安全。语义：原始行情，不复权、只追加（无 UPDATE/DELETE 路径）；
--       历史错误走 restatement（见 0004），不删改旧行。
-- 约定：金额一律整数分 amount_cents，展示时 ÷100；provider/as_of 为多源预留，不进主键。

PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS daily_kline (
  market       TEXT    NOT NULL CHECK (market IN ('sh','sz','bj')),
  code         TEXT    NOT NULL CHECK (code GLOB '[0-9][0-9][0-9][0-9][0-9][0-9]'),
  date         TEXT    NOT NULL CHECK (date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  open         REAL    CHECK (open  > 0),
  high         REAL    CHECK (high  > 0),
  low          REAL    CHECK (low   > 0),
  close        REAL    CHECK (close > 0),
  volume       INTEGER CHECK (volume >= 0),                -- 股
  amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0), -- 成交额，整数分
  src          TEXT    NOT NULL DEFAULT 'tdx',             -- 入库通道
  provider     TEXT    NOT NULL DEFAULT 'tdx',             -- 预留：数据商维度，不进 PK
  as_of        TEXT,                                       -- 预留：数据快照日/源时间，不进 PK
  ingested_at  TEXT    NOT NULL,                           -- RFC3339 +08:00
  PRIMARY KEY (market, code, date)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_kline_date ON daily_kline (date);
