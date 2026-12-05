-- migrations/0002_derived.sql — 第 2 层派生表（可重算）
-- 依据：01-详细设计 §2.2（factor/factor_version/adj_price/trade_calendar/meta_symbol）
-- 幂等：全部 CREATE TABLE IF NOT EXISTS；重放安全，migrate.py 按 seq 跳过已记录。
-- 非破坏：纯新增表，无 UPDATE/DELETE，无需回滚（§10 迁移表）。
-- 命名/单位/约束逐字对齐 §2.2；board/is_st 为 §4 R-3b 涨跌幅板别判定依赖，禁靠 code 前缀猜（M4）。

-- 复权因子：(market,code) 对应一个 factor_version（最后除权日），整段替换 [裁定·二]
CREATE TABLE IF NOT EXISTS factor (
  market TEXT NOT NULL, code TEXT NOT NULL,
  exdate  TEXT NOT NULL,           -- 除权除息日 YYYY-MM-DD
  hfq     REAL NOT NULL,           -- 后复权累计因子
  qfq     REAL NOT NULL,           -- 前复权累计因子（相对最新版）
  PRIMARY KEY (market, code, exdate)
) WITHOUT ROWID;

-- 品种级版本指针：本地只读，云端(豆包)唯一写 [裁定·二补充]
CREATE TABLE IF NOT EXISTS factor_version (
  market TEXT NOT NULL, code TEXT NOT NULL,
  last_exdate TEXT NOT NULL,       -- 该品种最后一个除权日 = 版本标识
  updated_at  TEXT NOT NULL,       -- RFC3339 +08:00
  PRIMARY KEY (market, code)
) WITHOUT ROWID;

-- 复权价：派生、可 DROP 重建（按需物化，非权威存储）
CREATE TABLE IF NOT EXISTS adj_price (
  market TEXT, code TEXT, date TEXT, close_hfq REAL, close_qfq REAL,
  PRIMARY KEY (market, code, date)
) WITHOUT ROWID;

-- 交易日历：判交易日走本表，禁系统本地时间 [风险§5]
CREATE TABLE IF NOT EXISTS trade_calendar (
  date TEXT PRIMARY KEY,
  is_trading_day INTEGER NOT NULL CHECK(is_trading_day IN (0,1)),
  exchange TEXT NOT NULL CHECK(exchange IN ('sh','sz','bj'))
) WITHOUT ROWID;

-- 品种元信息：board 枚举 + is_st（§4 R-3b 涨跌幅板别依赖，禁靠 code 前缀猜）
CREATE TABLE IF NOT EXISTS meta_symbol (
  market TEXT, code TEXT, name TEXT,
  board TEXT CHECK(board IN ('main','gem','star','bse')),
  is_st INTEGER NOT NULL DEFAULT 0,
  list_date TEXT,
  PRIMARY KEY (market, code)
) WITHOUT ROWID;
