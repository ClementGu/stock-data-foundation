-- migrations/0006_symbol_lifecycle.sql — 品种生命周期与数据源协调层
-- 依据：#49 设计书 v1（2026-12-12 主人裁定）——不设唯一真相源；TuShare 未覆盖即留空；
--       品种类型用 status/kind 正交枚举 + symbol_tag 承载多值标签。
-- 原则：只新增对象，不改任何既有表结构（meta_symbol 保持「TuShare 在市清单」语义）。
-- 幂等：全部 IF NOT EXISTS，重放安全；无 UPDATE/DELETE。

-- 协调层：本地见过的所有品种（由 scripts/build_registry.py 从 meta_symbol ∪ daily_kline 重建）
CREATE TABLE IF NOT EXISTS symbol_registry (
  market     TEXT NOT NULL,
  code       TEXT NOT NULL,
  name       TEXT,            -- TuShare 未覆盖即留空，不用 tdx 反填
  board      TEXT,            -- 同上，不猜
  status     TEXT NOT NULL CHECK (status IN ('listed','delisted','suspended','renamed','unknown')),
  kind       TEXT NOT NULL CHECK (kind IN ('stock','etf','cb','bond','index','fund','reit','unknown')),
  first_seen TEXT,            -- 本地首根 bar（YYYY-MM-DD）
  last_seen  TEXT,            -- 本地末根 bar（YYYY-MM-DD）
  provenance TEXT NOT NULL,   -- tushare / tdx / tushare+tdx / alias
  updated_at TEXT NOT NULL,   -- RFC3339 +08:00
  PRIMARY KEY (market, code)
) WITHOUT ROWID;

-- 按状态+类型筛 universe 是最高频查询（设计书 §3）
CREATE INDEX IF NOT EXISTS idx_registry_status ON symbol_registry(status, kind);

-- 代码变更映射：旧代码 → 新代码（多跳用链，一条旧代码只映射到一个新代码）
CREATE TABLE IF NOT EXISTS symbol_alias (
  old_market     TEXT NOT NULL,
  old_code       TEXT NOT NULL,
  new_market     TEXT NOT NULL,
  new_code       TEXT NOT NULL,
  effective_from TEXT,        -- 变更生效日（换码首个交易日）
  reason         TEXT NOT NULL,   -- code_change / merge / rename / other
  source         TEXT NOT NULL,
  created_at     TEXT NOT NULL,
  PRIMARY KEY (old_market, old_code)
) WITHOUT ROWID;

-- 多值标签：ST / 退市整理 / 两融标的 / 指数成分 等（不进 1845 万行的行情表）
CREATE TABLE IF NOT EXISTS symbol_tag (
  market     TEXT NOT NULL,
  code       TEXT NOT NULL,
  tag        TEXT NOT NULL,
  since      TEXT,
  until      TEXT,
  source     TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (market, code, tag)
) WITHOUT ROWID;

-- 反查「所有 ST」走 tag 前缀
CREATE INDEX IF NOT EXISTS idx_symbol_tag_tag ON symbol_tag(tag, market, code);

-- 数据源覆盖台账：某源对某实体某字段覆盖到哪、哪里有洞（缺就留空，不反推）
CREATE TABLE IF NOT EXISTS source_coverage (
  source         TEXT NOT NULL,
  entity         TEXT NOT NULL,
  field          TEXT NOT NULL,
  coverage_start TEXT,
  coverage_end   TEXT,
  known_gaps     TEXT,
  checked_at     TEXT NOT NULL,
  PRIMARY KEY (source, entity, field)
) WITHOUT ROWID;

-- 归一视图：沿 alias 链递归折叠到主代码（支持多跳 a→b→c）
-- 环（a→b→a）属坏数据：scripts/build_registry.py 的 check_alias_chains 会列出并
-- exit 1 阻断重建。视图对环数据只保证「不死循环、不报错、行数有界」，不承诺
-- 归一结果正确；depth<10 为双保险上限。
CREATE VIEW IF NOT EXISTS v_symbol_canon AS
-- 契约：alias 链末端必须是「非 renamed」的 registry 行；renamed 品种作为行输出，
-- canon_code 指向链末端（历史归新代码），消费侧用 v_symbol_canon_head 去重折叠。
WITH RECURSIVE chain(market, code, cur_market, cur_code, depth, path) AS (
  SELECT r.market, r.code, r.market, r.code, 0,
         '>' || r.market || '.' || r.code || '>'
  FROM symbol_registry r
  UNION ALL
  SELECT c.market, c.code, a.new_market, a.new_code, c.depth + 1,
         c.path || a.new_market || '.' || a.new_code || '>'
  FROM chain c
  JOIN symbol_alias a ON a.old_market = c.cur_market AND a.old_code = c.cur_code
  WHERE c.depth < 10
    AND instr(c.path, '>' || a.new_market || '.' || a.new_code || '>') = 0
),
leaf AS (
  -- 只取「不存在未访问后继」的节点：环内节点回到已访问代码即成 leaf，
  -- 结果与递归展开顺序无关；深度上限命中也当 leaf；多条出边用两列 ORDER BY 取确定值，
  -- 不拼接字符串（market/code 含 '.' 也不会错位）。
  SELECT market, code, cur_market, cur_code,
         ROW_NUMBER() OVER (PARTITION BY market, code
                            ORDER BY cur_market, cur_code) AS rn
  FROM chain c
  WHERE c.depth >= 10
     OR NOT EXISTS (
          SELECT 1 FROM symbol_alias a
          WHERE a.old_market = c.cur_market AND a.old_code = c.cur_code
            AND instr(c.path, '>' || a.new_market || '.' || a.new_code || '>') = 0)
)
SELECT r.market, r.code, r.status, r.kind,
       l.cur_market AS canon_market,
       l.cur_code   AS canon_code
FROM symbol_registry r
JOIN leaf l ON l.market = r.market AND l.code = r.code AND l.rn = 1
WHERE r.status <> 'unknown' AND r.kind <> 'index';

-- 消费侧唯一化（B 项）：按 canon_code 只出 1 行。
-- 条件是「market=canon_market AND code=canon_code」，即只保留链末端自己那一行；
-- renamed 源行（如 300114，canon 指向 302132）不满足该条件，被折叠掉，不重复计入。
CREATE VIEW IF NOT EXISTS v_symbol_canon_head AS
SELECT market, code, status, kind, canon_market, canon_code
FROM v_symbol_canon
WHERE market = canon_market AND code = canon_code;

-- 唯一 universe 出口（§4，07:10 定版）：只含 listed 正股，suspended 不进候选池。
-- 停牌行的 bar/占位记录在 symbol_registry / daily_kline 原样保留（存不存），
-- 只是候选池不评估它（算不算）——「存不存」与「算不算」两层不互斥。
-- 口径：只含正股（本阶段先收正股）；ETF/转债/指数的 universe 由后续专库视图提供。
CREATE VIEW IF NOT EXISTS v_universe_listed AS
SELECT market, code, kind FROM symbol_registry
WHERE status = 'listed' AND kind = 'stock';
