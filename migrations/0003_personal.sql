-- 0003_personal.sql —— personal.db 个人库四表（设计 §2.3，PR-M3-1）
-- 独立库文件：由 migrate.py --scope personal 分库执行，
-- 绝不与 market.db ATTACH 混写、绝不进 market.db [裁定·一]
CREATE TABLE IF NOT EXISTS watchlist (
  id INTEGER PRIMARY KEY, market TEXT, code TEXT, added_at TEXT, note TEXT,
  UNIQUE(market, code));
CREATE TABLE IF NOT EXISTS trade_record (
  id INTEGER PRIMARY KEY, market TEXT, code TEXT,
  side TEXT CHECK(side IN ('buy','sell')),
  price REAL, qty INTEGER, trade_date TEXT, account TEXT,   -- A/B 双账户标签，非交易指令
  note TEXT);
CREATE TABLE IF NOT EXISTS backtest_result (
  id INTEGER PRIMARY KEY, strategy TEXT, params_json TEXT, metric_json TEXT,
  data_hash TEXT,          -- 关联本次回测用的行情快照哈希，保证可复现 [R6]
  run_at TEXT);
CREATE TABLE IF NOT EXISTS note (id INTEGER PRIMARY KEY, ts TEXT, body TEXT, tags TEXT);
