# 01 详细设计 · 双库同步（千问执笔 v1）

> 派单：openclaw（主人指令 2026-12-02）。依据已全读：`炒股数据基础库/01-双库同步设计书-v0.1.md`、`03-冲突裁定-DB1.md`（三条裁定）、`04-工具链规范.md`、`02-数据库设计背景资料`（R1–R9）、`双数据库实现/00-架构设计-v1.md`（骨架）、`代码门禁落地议题/03-裁定-DONE8.md`+`07-终版结论-T8.md`。
> 标注规范：`[裁定]`引 DB-1 / `[实测]`引背景资料命令输出 / `[推断]`设计推导。本文只解决**数据层**，不含任何交易指令。
> 通用化：全文**不写死绝对路径/账号/端口/域名**；路径一律「仓库工作目录 `<repo>/` 下寻找 X」、密钥一律「按环境变量/系统钥匙串读取」。
> 仓库形态：独立新建 **`stock-base-data`**（主人补充§3 已定，不用 agent-skills），多智能体协作仓。云端数据落地/传输以**豆包环境**为准（主人补充§4）。
> **v5 增量（2026-12-06，主人已批准：传输通道改 Gitee 中继）**：原 v4 §6 C5 的 ssh/rsync 直连**作废**——云端沙箱无 sshd、无入站（实测证伪，证据 `双数据库实现/提案-豆包-传输通道.md`）。改动四处：① §2.7 `CLOUD_SSH_ALIAS` → `RELAY_*`（TOKEN/OWNER/REPO/API，`GITEE_API` 缺省 `https://gitee.com/api/v5`）；② §3.5 断点续传改「分片级续传」（完整分片跳过；半截分片全量重下——Gitee 附件实测不支持 HTTP Range，M0-2 真跑证伪，证据 pos 786 / artifacts/M0/transfer.md）；③ §6 C5 命令改 Gitee API/git（云端只出站 push 到中继、本地主动 pull，**P0-4「本地 pull、云端零入站」语义不变**）；④ §12 M0 判据同步（push/pull 两侧、200MB、≤90MB 分片、manifest 总/分片 sha256、Gitee 免费版单附件 100MB/单仓 1GB 配额、7 天滚动清理）。

---

## 0. 约束 → 落地章节 对照表（供三家逐条审）

| 约束 | 落地章节 | 可机判证据 |
|---|---|---|
| **S1** 多agent协作(owner/proposals/locks/LEDGER/迁移冲突/交接) | §1.4、§7.5 锁、§11.6 开发规约 | PR 模板「交接」栏；`proposals/` 与 `locks/` 目录；非作者 review |
| **S2** 内存不作约束、用内存换性能须写峰值+降级 | §1.4（不设内存约束）、§5.5 因子载入峰值+降级、§13.1（磁盘另算） | 删尽"内存小故省"措辞；§5.5 有峰值估算+`FACTOR_RECALC_MODE` 开关 |
| **S3** 仓库=stock-base-data、不复用agent-skills、README首屏 | §1.4、§3.1、§12 | 全文已无裸旧仓名；README 三要素 |
| **S4** 云端=豆包环境、环境契约表、VACUUM INTO 降级 | **§2.7 环境契约表（新）**、§8 备份降级、§6 调度降级 | 变量名+取值+缺省；豆包填实际值 |
| **S5** 功能→测试→版本→发布→tag(只打main通过提交) | §11.5 发布流水线、§9 测试 | semver 规则表；`tag` 仅 main；`artifacts/<域>/result.md` |
| **S6** 可扩展(加字段标准动作/src·provider·as_of/ext/禁SELECT*/重算入口) | **§2.6 扩展性（含 as_of/禁 SELECT */recompute）** | 加字段迁移+契约同步；T15 加列不破坏数据负例 |
| 原裁定·一 权威云端本地只读/单向备份 | §1.1/1.2、§2.3、§3.4、§7.5、§8、T08/T09/T10 | 只读连接、逆向拒写 |
| 原裁定·二 传行+因子整段替换 | §3、§5、T01/T07 | DO NOTHING 幂等、事务内 DELETE+INSERT |
| 原裁定·三 全量+20G线+归档开关 | §8、§13.1、§1.4 | df 告警、`ARCHIVE_MODE` |
| 门禁(T-8/DONE8) | §11、§12 | job名逐字、取base、回写ci-gate-reports、五值na分列 |
| R1 moneyflow 归 Wind 不在此域 | §1.2、§1.3 | 不建 moneyflow 表 |

### 0.2 v3 评审 P0 → 改动位置（9 条必改）

| 评审项 | 提出方 | 改动位置 |
|---|---|---|
| P0-1 SOURCE_CROSSCHECK 开关+degraded | 豆包 | §2.7 环境契约表、§4 check1、§6 C4 |
| P0-2 schema 版本用整数、hash 仅同版本 | 豆包+AutoClaw | §2.6-3/§2.6-5、§3.2、§10、T14、§13.8 |
| P0-3 金额整数分 amount_cents 存与求和 | 豆包 | §2.1 DDL、§2.4 视图、§2.5 契约、§3.2/3.3、§4 check2、§7.1 |
| P0-4 传输固定本地主动 pull、云端零入站（v5：云端仅出站 push 到 Gitee 中继，仍不接受任何入站连接） | 豆包 | §3.5、§6 C5 |
| P0-5 备份与写共用 market.lock | 豆包 | §7.5、§8 |
| M1 周对账确定性抽样(反对级) | workbuddy | §7.2 SQL、§7.4 工单 sample_rule_ver |
| B2 日对账加全量行哈希 | workbuddy | §7.1 |
| P0-1(provider/as_of) 落 DDL | AutoClaw | §2.1 建表、§2.5 契约、§2.6-2 ext 表 PK |
| P0-3(manifest 整数) 字符串比较bug | AutoClaw | §3.2 schema_version=整数 |

**v4 复审新增改动位置（05 裁定，只 these）**：
| 项 | 提出方 | 位置 |
|---|---|---|
| 删 §7.2 RANDOM 残句 | workbuddy+豆包 | §7.2 |
| 备份快照进调度表 | 豆包 | §6 C9 行 |
| SOURCE_CROSSCHECK=none+切tdx三条件 | 豆包 | §2.7、§4 check1 |
| M2 sign/manifest缺字段/同版本hash前置 | workbuddy | §4 check2 第0步 |
| M3 一包一事务·因子不交织 | workbuddy | §3.4-3、§5.2 |
| M4 prev_close口径+板别枚举 | workbuddy | §4 R-3b |
| M5 check_pr_body.py 落 CI | workbuddy | §11.6 交接行 |
| M6 三脚本退出码表+T16大小写 | workbuddy | §9.1、T16 |
| M7 四条负例 T17–T20 | workbuddy | §9 |

建议项 backlog 见 §13.10（B1/B3–B8/豆包P1，不阻断）。

---

## 1. 范围与边界

### 1.1 做什么
- 云端单一权威行情库 → 本地只读副本的**日频收盘后增量同步**（传行不传文件）[裁定·二]；
- 复权因子按 `factor_version` **整段替换**（DELETE+INSERT 事务内）[裁定·二]；
- 个人数据（自选/交易/回测/笔记）本地权威、**物理分库、单向备份**到云端 [裁定·一]；
- 同步幂等可重放、三关校验、日/周对账、备份恢复演练、开发全程走 ocr 门禁 [裁定/骨架§1]。

### 1.2 不做什么（非目标）
- 不做双写、双向同步、文件级镜像、自动回滚数据 [裁定·一/工具链§八]；
- 不做实时行情、分钟/Tick（另立域）[骨架§1]；
- **不做资金流（moneyflow）域**：R1 已定资金流只以 Wind 为唯一标准 [实测·R1]。本设计不建 moneyflow 表、不纳 Wind 资金流。若后续要落 Wind 数据，另立 `moneyflow` 域、单独 owner 与契约，与本 `market/personal` 域**不共库不共锁**。
- 不做板块指数入库的"权威"：通达信 880/881 板块指数（背景资料 §5 列 1,128 个）仅作**参考表**，标 `src=tdx_ref`，不参与回测主键幂等 [实测]。

### 1.3 与 moneyflow 域的界线（R1 落点）
| 维度 | 本设计（market/personal 域） | moneyflow 域（不在本文） |
|---|---|---|
| 权威源 | 通达信/官方→云端标准化，豆包维护 [裁定补充] | Wind 唯一标准 [实测·R1] |
| 表 | daily_kline/factor/adj_price/personal.* | 四级资金流(机构/主力/大户/散户,B2) |
| 库文件 | market.db / personal.db | 独立 wind_flow.db |
| 术语 | 无资金流字段 | 严格按 B2 映射，禁把东财当主力 |
| 同步 | 行增量+因子整段 | 不在本文范围 |

### 1.4 仓库选型（[推断]，待三家认可）
新建独立仓 **`stock-base-data`**（主人补充§3 已定，禁止并入 agent-skills）：数据/迁移与技能文档分仓，避免门禁 `.md` 不覆盖导致 SQL/Python 被淹没、clone 变重。该仓为**多智能体并发协作仓**（主人补充§1）——开发规约见 §11.6，版本发布见 §11.5。**内存资源由主人保证清理（补充§2），本设计不做内存降级/不引入内存上限约束**，仅保留磁盘 20G 告警线 [裁定·三]。路径全用 `<repo>/` 占位。**README 第一屏**（约束 S3）须写清三件事：这是什么（云端权威行情→本地只读副本+个人库单向备份）、怎么跑（§6 `scripts/run_day.py` 入口，路径走 §2.7 环境变量）、怎么发版（§11.5 流水线）。

---

## 2. 数据模型 DDL

> 设计决策（[推断]）：`date` 字段背景资料实测既有库用 `INT YYYYMMDD`（daily_kline 29,894,277 行），骨架草案用 `TEXT YYYY-MM-DD`。本设计**新建表统一用 `TEXT 'YYYY-MM-DD'`**——理由：自描述、跨源可比、字典序即时间序、避免 1970/9999 溢出；历史 INT 库迁移用 `printf('%04d-%02d-%02d', d/10000, d/100%100, d%100)` 换算（见 §10 迁移 0001）。此取舍待评审确认。

### 2.1 第 1 层 原始行情（不可变、只追加）`market.db`
```sql
PRAGMA journal_mode=WAL;            -- 本地只读+并发 [风险§2]
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS daily_kline (
  market   TEXT NOT NULL CHECK (market IN ('sh','sz','bj')),
  code     TEXT NOT NULL CHECK (code GLOB '[0-9][0-9][0-9][0-9][0-9][0-9]'),
  date     TEXT NOT NULL CHECK (date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  open     REAL CHECK (open  > 0),
  high     REAL CHECK (high  > 0),
  low      REAL CHECK (low   > 0),
  close    REAL CHECK (close > 0),
  volume   INTEGER CHECK (volume >= 0),   -- 股 [实测·背景资料单位]
  amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),  -- P0-3[豆包]:成交额按**整数分**存,消除 REAL 求和误差(对账 sum 可达 0);展示=amount_cents/100.0
  src      TEXT NOT NULL DEFAULT 'tdx',   -- 入库通道 tdx/wind/manual…
  provider TEXT NOT NULL DEFAULT 'tdx',   -- P0-1[AutoClaw/S6]:数据商维度,**建表即含**,主表预留列、不进 PK
  as_of    TEXT,                          -- P0-1[AutoClaw/S6]:该值数据快照日/源时间,区别于 date(行情所属日);不进主表 PK,多源共存见 daily_kline_ext
  ingested_at TEXT NOT NULL,              -- RFC3339 +08:00
  PRIMARY KEY (market, code, date)        -- 裁定二:主行情权威行,PK 不动;同(m,c,d)多源并存走 daily_kline_ext(provider,as_of)
) WITHOUT ROWID;
-- 取舍：(market,code,date) 是紧凑复合主键，WITHOUT ROWID 直接用 PK 当聚簇索引，
--   省一张 rowid 索引表；点查(某票某日)与范围查(某票时间序列)都走 PK B-tree。
--   代价：行较宽(11列)时单页存行更少——本表行小、读为主，收益>代价 [推断]。
CREATE INDEX IF NOT EXISTS idx_kline_date ON daily_kline(date);   -- 全市场某日截面(对账/涨跌停筛)
```
**不可变规则**：行情入库后 `UPDATE`/`DELETE` 由同步层禁止（见 §3 幂等用 `INSERT ... ON CONFLICT DO NOTHING`，无 UPDATE 路径）；历史错误走 restatement（§2.4）。

### 2.2 第 2 层 衍生（可重算）`market.db` 内
```sql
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
  last_exdate TEXT NOT NULL,       -- 该品种最后一个除权日=版本标识
  updated_at  TEXT NOT NULL,
  PRIMARY KEY (market, code)
) WITHOUT ROWID;
-- 复权价：派生、可 DROP 重建（不入库权威，按需物化）
CREATE TABLE IF NOT EXISTS adj_price (
  market TEXT, code TEXT, date TEXT, close_hfq REAL, close_qfq REAL,
  PRIMARY KEY (market, code, date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS trade_calendar (
  date TEXT PRIMARY KEY, is_trading_day INTEGER NOT NULL CHECK(is_trading_day IN (0,1)),
  exchange TEXT NOT NULL CHECK(exchange IN ('sh','sz','bj'))
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta_symbol (
  market TEXT, code TEXT, name TEXT, board TEXT CHECK(board IN ('main','gem','star','bse')),
  is_st INTEGER NOT NULL DEFAULT 0, list_date TEXT, PRIMARY KEY (market, code)
) WITHOUT ROWID;
```

### 2.3 第 3 层 个人数据（本地权威）`personal.db` —— **独立文件，与行情库物理分离** [裁定·一]
```sql
-- personal.db 单独打开，绝不与 market.db ATTACH 混写
CREATE TABLE IF NOT EXISTS watchlist (
  id INTEGER PRIMARY KEY, market TEXT, code TEXT, added_at TEXT, note TEXT,
  UNIQUE(market, code));
CREATE TABLE IF NOT EXISTS trade_record (
  id INTEGER PRIMARY KEY, market TEXT, code TEXT, side TEXT CHECK(side IN ('buy','sell')),
  price REAL, qty INTEGER, trade_date TEXT, account TEXT,   -- A/B 双账户标签，非交易指令
  note TEXT);
CREATE TABLE IF NOT EXISTS backtest_result (
  id INTEGER PRIMARY KEY, strategy TEXT, params_json TEXT, metric_json TEXT,
  data_hash TEXT,          -- 关联本次回测用的行情快照哈希，保证可复现 [R6]
  run_at TEXT);
CREATE TABLE IF NOT EXISTS note (id INTEGER PRIMARY KEY, ts TEXT, body TEXT, tags TEXT);
```

### 2.4 历史修正表 + 覆盖视图（不改旧行 [骨架§5.4]）
```sql
CREATE TABLE IF NOT EXISTS restatement (
  id INTEGER PRIMARY KEY,
  market TEXT NOT NULL, code TEXT NOT NULL, date TEXT NOT NULL,
  field  TEXT NOT NULL CHECK(field IN ('open','high','low','close','volume','amount_cents')),  -- P0-3:修正金额走 amount_cents(分)
  old_value REAL, new_value REAL, reason TEXT NOT NULL,
  approved_by TEXT NOT NULL,     -- 审批人/裁定编号，可审计
  applied_at TEXT NOT NULL,
  UNIQUE(market, code, date, field));
-- 查询一律走视图：原始不可变 + 修正可见
CREATE VIEW IF NOT EXISTS v_daily_kline AS
SELECT k.market,k.code,k.date,
  COALESCE(r_o.new_value,k.open)  AS open,
  COALESCE(r_h.new_value,k.high)  AS high,
  COALESCE(r_l.new_value,k.low)   AS low,
  COALESCE(r_c.new_value,k.close) AS close,
  COALESCE(r_v.new_value,k.volume) AS volume,
  COALESCE(r_a.new_value,k.amount_cents) AS amount_cents,   -- P0-3
  k.provider, k.as_of,                                     -- §2.6-9:加列须同步视图显式名
  k.src, k.ingested_at
FROM daily_kline k
LEFT JOIN restatement r_o ON r_o.market=k.market AND r_o.code=k.code AND r_o.date=k.date AND r_o.field='open'
LEFT JOIN restatement r_h ON r_h.market=k.market AND r_h.code=k.code AND r_h.date=k.date AND r_h.field='high'
LEFT JOIN restatement r_l ON r_l.market=k.market AND r_l.code=k.code AND r_l.date=k.date AND r_l.field='low'
LEFT JOIN restatement r_c ON r_c.market=k.market AND r_c.code=k.code AND r_c.date=k.date AND r_c.field='close'
LEFT JOIN restatement r_v ON r_v.market=k.market AND r_v.code=k.code AND r_v.date=k.date AND r_v.field='volume'
LEFT JOIN restatement r_a ON r_a.market=k.market AND r_a.code=k.code AND r_a.date=k.date AND r_a.field='amount_cents';
```
**约定**：回测/对账**只读 `v_daily_kline`**，不读裸 `daily_kline`，否则历史修正不可见 [推断]。

### 2.5 字段契约 `contracts/market/field_contract.yaml`（每字段 type/nullable/unit/source）
```yaml
table: daily_kline
primary_key: [market, code, date]
immutable: true
restatement_view: v_daily_kline
fields:
  - {name: market, type: text,  nullable: false, unit: null, source: cloud-normalizer, enum: [sh,sz,bj]}
  - {name: code,   type: text,  nullable: false, unit: null, source: cloud-normalizer, pattern: "^[0-9]{6}$"}
  - {name: date,   type: text,  nullable: false, unit: date, source: cloud-normalizer, format: "YYYY-MM-DD"}
  - {name: open,   type: real,  nullable: true,  unit: CNY,  source: tdx}
  - {name: high,   type: real,  nullable: true,  unit: CNY,  source: tdx}
  - {name: low,    type: real,  nullable: true,  unit: CNY,  source: tdx}
  - {name: close,  type: real,  nullable: true,  unit: CNY,  source: tdx}
  - {name: volume, type: int,   nullable: true,  unit: share, source: tdx}
  - {name: amount_cents, type: int,   nullable: false, unit: CNY-cent, source: tdx, note: "整数分;展示=÷100"}   # P0-3
  - {name: src,      type: text, nullable: false, unit: null, source: ingest-tag}
  - {name: provider, type: text, nullable: false, default: tdx, unit: null, source: provider-tag}   # P0-1
  - {name: as_of,    type: text, nullable: true,  unit: date, source: provider}   # P0-1 快照日
  - {name: ingested_at, type: text, nullable: false, unit: timestamp, source: loader}
ext_allowed_keys: ["盘后估值", "换手率", "振幅", "涨跌停价"]   # P0-1[AutoClaw]:daily_kline_ext.extra_json 允许键须在此注册,未注册键 selfcheck 拒
```

---

### 2.6 字段/表扩展性（主人补充§6：后续会买更详细数据源）

设计目标：**只增不改语义、可重放、向后兼容**，让加字段是常规操作而非重构。

1. **列级扩展（首选热字段）**：`ALTER TABLE ... ADD COLUMN`——SQLite 该操作 O(1)、可重放（先探测列存在性再加，见迁移 0007 手法）。新列**必须 `nullable` 或带 `default`**，保证旧包/旧行不填即为 NULL 或默认，不破既有数据。
2. **旁挂扩展表（低频宽字段 + 多源共存）**：`daily_kline_ext(market, code, date, provider, as_of, src, extra_json)`，PK `(market,code,date,provider,as_of)`——不同 provider×as_of 的数据在此**共存不覆盖（P0-1[AutoClaw/S6]）**，主表 daily_kline 仅存权威一行、PK 不动。`extra_json` 允许的键须在 `field_contract.yaml` 的 `ext_allowed_keys` 注册（P0-1）。新增明细先入 ext，主表不加宽。代价：JSON 不可被 `SUM/索引` 高效聚合 → 要进对账/回测热路径的字段验证后**提升为正式列**（ADD COLUMN 迁移）。
3. **契约先行**：`field_contract.yaml` 是 schema 唯一事实源。任何新字段流程：改契约(`type/nullable/unit/source/format`，金额用 amount_cents) → 写 `000N_extend_*.sql`（ADD COLUMN 或建 ext 表）→ `selfcheck.py` 覆盖新列 → **递增整数 `schema_version`**（按 §2.6-5 编码）、`schema_hash` 仅作该版本内完整性 → 按 §13.8 顺序「冻结在途包→迁移→发新 schema 包」。
4. **多源并存**：`src` 字段 + 旁挂 ext 表天然支持"同票同日多来源"（tdx/wind/manual），对账时以 `src` 维度分别聚合，**不强制单一真相列**，便于比较数据源质量（呼应 R8 横向比源）。
5. **版本协商（P0-2[AutoClaw] 统一为整数比较，取代旧「schema_hash 严格相等」**）：`schema_version` = 整数编码 `MAJOR*10000+MINOR*100+PATCH`（避免 `"10"<"9"` 字符串坑，P0-3[AutoClaw]）。判据：**主版本(=v//10000) 相同且 包 schema_version ≤ 本地 → 可应用**（MINOR 向后兼容，缺失新列取 NULL）；**包 > 本地 → 拒收**提示先跑迁移；**主版本不同 → 拒收**。`schema_hash` **不再用于跨版本比较**，仅在「同一 schema_version 内」做完整性自检（见 §10）。T14 同步改为此判据。
6. **扩展红线**：① 不改 `daily_kline` 主键 `(market,code,date)`；② 不删/不改既有列语义（要废弃就走新列 + 视图屏蔽旧列 + LEDGER 记迁移期）；③ 加表/加列属 MINOR 版本（见 §11.5），不触发破坏性流程。
7. **未决**：`extra_json` 是否引入 SQLite `json_extract` 虚拟列做半结构化索引——属优化，非必需，留 §13 待评审 [未知]。
8. **数据源维度三元组**：`src`/`provider`/`as_of` 共存不覆盖——`src`=入库通道(tdx/wind/manual)、`provider`=数据商、`as_of`=该值的数据时点（如财务/复盘数据的快照日，区别于 `date` 行情所属日）。同一 `(market,code,date)` 可有不同 `provider×as_of` 行，**对账按 provider 分列、不互相覆盖** [实测·R8横向比源 / 约束S6]。
9. **读路径禁止 `SELECT *`**（约束S6）：所有读查询与 `v_daily_kline` 视图**必须显式列名**。原因：加列后 `SELECT *` 列序变化会静默错位、且新列出现即破坏既有位置解析。§2.4 视图已显式列；新增列须**同步改视图与所有读 SQL**（评审红线，§12 验收加一条 grep `SELECT \*` = 0）。
10. **增量重算入口（约束S6）**：加字段后衍生层要能"按新字段重算"而**不全库重灌**——`scripts/recompute.py --tables adj_price,factor --since <date> --codes <list|all>`：按变更品种/日期区间局部重算（默认只重算受影响 `factor_version` 变动的 code），输出重算行数入 `run/`。**禁止**"加字段=全库 DELETE 重灌"。

---

### 2.7 环境契约表（约束 S4：云端=豆包环境，千问只写变量名/取值方式/缺省行为，实际值由豆包评审填）

> 本表**不假定任何本机路径/用户名/端口**；值列留空 `<待豆包填>`，评审时豆包按 §2.7 的"取值方式"探测后回填，缺列即自检不通过。

| 变量名 | 含义 | 取值方式（探测，非写死） | 缺省行为 / 降级 | 填写方 |
|---|---|---|---|---|
| `<env:PY_VER>` | 云端 Python 版本 | `python3 -c "import sys;print(sys.version)"` | 需 ≥3.9（用 `zoneinfo`/有序 dict）；不足→拒绝部署并告警 | 豆包 `<待填>` |
| `<env:SQLITE_VER>` | SQLite 版本 | `python3 -c "import sqlite3;print(sqlite3.sqlite_version)"` | 记录入 LEDGER；驱动版本 | 豆包 `<待填>` |
| `<env:SUPPORT_VACUUM_INTO>` | 是否支持 `VACUUM INTO`(需≥3.27) | 探测 `sqlite3 ":memory:" "VACUUM INTO :out:"` 返回码 | **不支持→降级见下**；支持→§8 用 VACUUM INTO | 豆包 `<待填>` |
| `<env:SUPPORT_WITHOUT_ROWID>` | 是否支持 `WITHOUT ROWID`(≥3.8.2) | 建临时表试 | 异常→退普通表（仅损空间，PK 幂等不变） | 豆包 `<待填>` |
| `<env:SCHEDULER>` | 可用调度 | 探测 `cron`/`launchd`/`systemd` 哪个在 | 选一个；`run_day.py` 入口不变（§6） | 豆包 `<待填>` |
| `<env:REPO_ROOT>` | 仓工作目录 | 环境变量给出 | 缺→`selfcheck` 探测+询问 | 豆包 `<待填>` |
| `<env:BACKUP_DIR>` `<env:INBOX_DIR>` `<env:OUTBOX_DIR>` | 备份/收发包目录 | 环境变量给出，**不硬编码** | 缺→拒绝自动备份并告警 | 豆包 `<待填>` |
| `<env:RELAY_TOKEN>` | Gitee 中继令牌（仅 `projects` 权限） | 环境变量或 `~/.gitee-relay/relay.env`（chmod 600；**两端各持独立令牌，不进仓库/文档**） | 缺→传输不可用，**拒发拒收并告警**（v5 起无 scp 降级：云端无入站已证伪） | 豆包/两端 `<待填>` |
| `<env:RELAY_OWNER>` `<env:RELAY_REPO>` | 中继仓属主/仓名（私有） | 环境变量给出；坐标主人已定稿（见 `09-派单-M0-2`），正文不写死 | 缺→按派单定稿值；仍缺→拒发并告警 | 主人已定稿 |
| `<env:GITEE_API>` | Gitee OpenAPI 基址 | 环境变量 | 缺省 `https://gitee.com/api/v5` | 千问 |
| `<env:SOURCE_CROSSCHECK>` | 云端有无通达信源(决定第1关) | 豆包探测能否读 tdx 源 | **已定 `none`**（05§二：有 11-18 历史快照但无每日入库机制，填 tdx 会致全量 suspect）→ §4 check1 降级连续性+异常值、meta 记 `check1=degraded`、不静默通过；切回 tdx 须满足 §4 三条件(P0-1) | 豆包 `none` |

**VACUUM INTO 不可用的降级（约束 S4 明列）**：
1. 首选 `.backup` 命令：`sqlite3 "<db>" ".backup '<dst>.db'"`——在线一致性快照，要求快照期间无长写事务（同步窗口外做）；
2. 再降级：调度暂停写 → 文件级 `cp` → `PRAGMA integrity_check` 校验（短暂停写，写入 LEDGER 时间戳）；
3. §8 备份命令按 `<env:SUPPORT_VACUUM_INTO>` 自动选路，**逻辑不分支到同步核心**（备份实现可换，同步语义不变）。

> 注：§6 调度、§8 备份凡出现 `VACUUM INTO`/`launchd` 处，均以本表变量为准；豆包填"不支持"时走上面降级，设计不因豆包环境差异改动核心同步/校验逻辑。

---

## 3. 同步协议细则

### 3.1 包结构（传输层只搬 `.zst`+manifest，绝不搬 `.db` [裁定·二/工具链§三.5]）
```
<repo>/outbox/pkg/<date>/          # 云端生成
   manifest.json
   kline.ndjson.zst                # 当日新增行，一行一 JSON，键名同 §2.5 契约
   factor.ndjson.zst               # 版本变动品种的整段因子（可缺省）
   restatement.ndjson.zst          # 历史修正（可缺省，§5.4/§2.4）
   checksums.txt                   # 每个数据文件的 sha256
```
本地收件目录 `<repo>/inbox/<date>/`，应用成功移到 `applied/<date>/`，失败移 `verify_fail/<date>/`。

### 3.2 manifest.json 全字段
```json
{
  "schema_version": 10000,            -- P0-2/P0-3:整数编码 MAJOR*10000+MINOR*100+PATCH (此处=1.0.0)，禁用字符串比较
  "date": "2026-12-02",
  "created_at": "2026-12-02T16:10:00+08:00",
  "tz": "Asia/Shanghai",
  "generator": {"role":"cloud","owner":"豆包工作","owner_app_id":"<env: CLOUD_OWNER_APPID = 豆包 app_id>"},   -- 云端即豆包环境(主人补充§4)，app_id 由 env 注入不写死
  "kline":   {"present": true, "rows": 5912, "sum_amount_cents": 123456789012, "sum_volume": 9876543210, "min_date":"2026-12-02","max_date":"2026-12-02"},   -- P0-3:整数分,对账求和可精确
  "factor":  {"present": true, "rows": 3, "codes": ["600000.SH","000001.SZ","300750.SZ"], "versions": {"600000.SH":"2026-11-28"}},
  "restatement": {"present": false, "rows": 0},
  "files": {"kline.ndjson.zst":"<sha256>","factor.ndjson.zst":"<sha256>"},
  "schema_hash": "<该 schema_version 内的 .schema 哈希,仅用于同版本完整性自检,不跨版本比较(P0-2)>",
  "sign": "<sha256(manifest去掉sign字段)，防篡改 [推断]>"
}
```
**全字段必填**（除 `factor.present=false` 时其内层可空）；任一 sha256 缺失→第 2 关直接不过。

### 3.3 幂等实现（SQL 原文，可重复执行）[裁定·二实现约束3]
行情追加（DO NOTHING，主键天然幂等）：
```sql
INSERT INTO daily_kline(market,code,date,open,high,low,close,volume,amount_cents,src,provider,as_of,ingested_at)
VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13)
ON CONFLICT(market,code,date) DO NOTHING;
```
同包连跑 3 次结果逐行相同（骨架§1 判据）。因子/restatement 见 §4/§5。

### 3.4 事务边界与回滚点（`scripts/apply.py` 伪 SQL，C7）
```
BEGIN IMMEDIATE;                          -- 排他写锁，与只读 WAL 读者不互斥
  1. 应用 kline: 逐行 UPSERT-DO NOTHING  （幂等，重放安全）
  2. 应用 restatement: INSERT OR REPLACE INTO restatement(...) （修正表允许覆盖同 (m,c,d,field)）
  3. （M3[workbuddy] 修正）因子替换**不在本包主事务内**：见 §5.2 作为独立事务排在包主事务之前(或之后)完成，**禁与 kline 应用交织、禁按文件分段提交**。本事务 = kline + restatement + applied 标记，原子。
  4. 写 applied 标记：INSERT OR REPLACE INTO sync_applied(date,schema_hash,manifest_sha,applied_at)
COMMIT;
```
- `sync_applied` 表用于断点续传/重复应用判定：若 `manifest_sha` 已在表内→直接跳过（幂等）。
- 任一步异常 → `ROLLBACK`，本地库回到应用前状态（SQLite 单事务原子性），**保留旧数据** [裁定·二实现约束1]。
- **不做部分应用**（骨架§5.3）。

### 3.5 断点续传（C5 传输；v5 改 Gitee 中继，原 rsync/ssh 直连作废）
- 通道：**Gitee 私有仓 release 分片中继**——云端侧只出站推送（git/API 建 release + 传分片），本地侧主动拉取。**P0-4 语义不变**：数据流方向固定「云端→中继→本地主动拉」，云端**零入站**（原直连方案实测证伪：沙箱无 sshd、监听端口全压 127.0.0.1，证据 `提案-豆包-传输通道.md`）。配置走 §2.7 `RELAY_*`，命令不写死主机/账号/令牌；
- 分片与配额：包按 **≤90MB** 切片（Gitee 免费版硬约束：单附件 100MB、单仓附件总量 1GB）→ manifest 含**总 sha256 + 分片清单（各分片 sha256/字节数）**；中继仓**滚动清理只留 7 天**，防配额打爆；
- 断点续传（v5.1 判据，按 M0-2 实测修正）：① **完整分片跳过**——本地已有分片先比对分片 sha256，一致即不重下（分片级续传，实测 3 分片 4.9s）；② **半截分片全量重下**——Gitee 附件端点**实测不支持 HTTP Range**（请求 Range 仍返回 200 全量，证据 pos 786），字节级续传不可达，半截分片按 200 回退整片重写；③ manifest 总 sha256 与 `checksums.txt` 全对才进 C6；
- 校验未过的**半成品包**留在 `inbox/`，下次同 date 先清 `inbox/<date>` 再重收，避免半包混入（语义不变）；
- 兜底：分片级重试 3 轮仍失败 → 告警人工介入（v5 起删除「人工 scp」降级：无入站通道可用）。

---

## 4. 三关校验的逐项判据（C6，每项到函数签名）

> 三关定义见骨架§5.3 + 裁定二实现约束1。第1关在云端(豆包)出包前，第2/3关在本地 apply 前。任一不过→拒收整包、保留旧数据、写 `<repo>/verify_fail/<date>/verify.json`、告警，**绝不部分应用**。

```python
# scripts/verify_package.py  —— 函数签名与判据
def check1_source_cross(db_market, date, reader, mode) -> GateResult:
    """第1关 来源交叉比对（云端，出包前）—— P0-1[豆包]:可插拔开关 SOURCE_CROSSCHECK=tdx|none
       - mode=tdx:  当日每品种 close/volume 与通达信源逐条比 |Δclose/close|>0.5% 进 suspect.jsonl;
                    suspect 数 > 50 品种(或 > 当日 1%)→ 阻断出包并告警 [推断]。
       - mode=none: 云端无通达信源(由豆包 v3 评审填实际值)→ **降级**为「连续性检查(价连续/无0/无突变)
                    + 异常值检查(涨跌幅越界)」,meta 写 `check1=degraded`,**不得静默当通过**;
                    降级第1关不过项同样进 suspect.jsonl。
       切回 mode=tdx 三条件(05§二写死,不全保持none)：① 云端存在**当日**源文件；② 源文件日期 == 包 date；③ 随机抽 20 品种 close 比对通过(全部 |Δ|≤0.5%)。
       返回: GateResult(pass=, mode=tdx|none, check1=ok|degraded, suspect=list, reason=)"""

def check2_package_integrity(pkg_dir, manifest) -> GateResult:
    """第2关 包完整性（本地）[骨架§5.3.2]
       怎么算:
         0. 前置(M2[workbuddy]): manifest 必填字段齐全(sign/schema_version/created_at/files/kline/factor)，**缺任一 → 直接拒收**；
            `manifest.sign` 校验 = sha256(去掉 sign 字段的 manifest 规范化串) 与 sign 相等(防篡改)；
            `schema_hash` 仅当包 schema_version == 本地时作**同版本完整性**自检，不跨版本比(P0-2)。
         a. 每个 files{} 的 sha256 与 manifest 逐字节相等
         b. 解压 kline.ndjson.zst 行数 == manifest.kline.rows
         c. SUM(amount_cents) 与 manifest.sum_amount_cents **整数精确相等**、SUM(volume) 整数相等(P0-3:分存储后无浮点误差)
       阈值:   sha 全等；行数全等；amount_cents/volume 求和**差=0**(整数,不再是 <0.01%)
       不过:   pass=False → 整包拒收"""

def check3_business_rules(pkg_dir, calendar, meta_symbol) -> GateResult:
    """第3关 业务规则（本地，逐行）[骨架§5.3.3]
       判据（全部满足才 pass）：
         R-3a OHLC: low <= min(open,close) <= max(open,close) <= high
         R-3b 涨跌幅在板别限内: 主板±10% 创业/科创±20% ST±5%——板别**按 meta_symbol.board 枚举**(main/gem/star/bse)+is_st，**禁靠 code 前缀猜**(M4)；
              基准 prev_close = 本地该品种**上一交易日收盘(v_daily_kline)**,prev_close/(1±limit) <= close <= prev_close*(1±limit);
              若 prev_close 缺失(新股首日/历史断层) → 该品种本规则降级为「只校验 OHLC 关系」并记 `rule=degraded`(M4,不误杀)。
              越界 → 拒收（停牌复牌首日等例外进 whitelist 文件人工放行 [推断]）
         R-3c date <= 今日(Asia/Shanghai) 且 date 是 trade_calendar 交易日
         R-3d 包内无重复 (market,code,date)
         R-3e 因子版本连续性: 新 last_exdate >= 旧 last_exdate（非递减）
       阈值:   任一行违规即 pass=False，记录违规行号与规则号
       不过:   整包拒收"""
```
- `GateResult = {pass: bool, failed_rules: list[str], detail_path: str}`。
- 三关**串行**，前置不过不跑后续（省算力）；失败明细落 `verify.json` 供审计。
- 阈值出处：0.5% / 0.01% / 涨跌幅板别 [骨架§5.3 原文，实测/裁定继承]；`suspect>50 阻断`、`whitelist` 是 [推断] 待评审。

---

## 5. 因子整段替换（C7 内，[裁定·二]）

### 5.1 factor_version 判定
```python
def factor_changed(codes_manifest, db) -> list[str]:
    """manifest.factor.codes 中，取本地 factor_version.last_exdate 与
       manifest.factor.versions[code] 比对；不等或缺失 → 该 code 需整段替换。
       返回需替换的 code 列表。一致则跳过（幂等）。"""
```
本地只读，**禁止反向写 factor_version** [裁定·一/补充]；版本集合不一致时**整表重算该品种**，不逐行补 [裁定·二实现约束2]。

### 5.2 替换事务（DELETE+INSERT，非 UPDATE）
> **M3[workbuddy]**：本事务**独立于包主事务(§3.4)**——整段因子替换一次 `COMMIT`，排在包事务之前或之后，**不与 kline 应用交织、不按文件分段提交**（消除「部分应用」漏洞）。
```sql
BEGIN IMMEDIATE;
  -- 对该包涉及的每个 (market,code) 整段替换：
  DELETE FROM factor     WHERE market=?1 AND code=?2;
  -- 再从 factor.ndjson.zst 过滤出该 code 的全部行批量插入
  INSERT INTO factor(market,code,exdate,hfq,qfq) VALUES (?1,?2,?3,?4,?5);  -- 多行
  DELETE FROM factor_version WHERE market=?1 AND code=?2;
  INSERT INTO factor_version(market,code,last_exdate,updated_at) VALUES (?1,?2,?3,?4);
  -- 复权价按需重算（可 DROP 局部）
  DELETE FROM adj_price  WHERE market=?1 AND code=?2;
COMMIT;
```

### 5.3 替换期间的读隔离
- SQLite 事务原子性：读者在 `BEGIN IMMEDIATE` 期间看到的是替换前快照，`COMMIT` 后瞬间切到新值，**不会读到半段** [裁定·二"事务内完成" + WAL]。
- 骨架明确"期间该表禁读、不做双表切换"[裁定·二]：本设计遵循——**不建 factor_new 影子表**；若实测出现长事务阻塞回测读，再升级双表（留 §13 风险，届时改开关不改同步逻辑）。

### 5.4 替换失败恢复
- 事务任一步失败 → `ROLLBACK`，factor 保持旧版本；
- 因子上包校验第 2/3 关已过才进事务；若 `COMMIT` 阶段磁盘满/断电：SQLite WAL 保证不半提交，下次 `apply.py` 启动先 `PRAGMA integrity_check` + 检查 `sync_applied` 是否已有该 manifest_sha，无则安全重放（幂等）。
- 连续替换失败 3 次 → 停止自动应用，转人工，告警。

### 5.5 复权价计算的资源边界（约束 S2：内存放开，但用内存换性能须写峰值+降级）
- **载入范围**：算 `adj_price` 只需载入**单品种** factor 行（≈历史除权次数，量级几十行）+ 该 code 的 `daily_kline` 行（≤上市交易日，约数千），**非全表载入**。
- **峰值估算**：单品种重算 ≈ `code 行(≤~8000)×列` 级别，单 code 数 MB；全市场批量重算按 `--codes` 分批，单批并发 N 个 code，峰值 ≈ N × 单code 数 MB（N 由调用方控制）。
- **降级开关**：`FACTOR_RECALC_MODE = memory | stream`，默认 `memory`（主人放开内存）；`stream` 模式逐 code 流式重算、峰值恒定，供内存紧张机器用。
- **边界守则**：内存放开 **不等于全库重灌**——仍走 §2.6-10 `recompute.py --since/--codes` 局部重算；内存放开 **不等于磁盘放开**，磁盘仍按 20G 告警线 [裁定·三]。

---

## 6. 调度与运行手册

> 触发：交易日收盘后。调度器 `scripts/run_day.py` 串接 C1→C4（云端）与 C5→C8（本地），每步写 `<repo>/run/<date>/<stage>.json`（status/duration_ms/rows/verify）。命令不写死主机/端口/账号——传输通道用 §2.7 `RELAY_*`（v5：Gitee 中继），路径用环境变量 `<env:REPO_ROOT>`。[裁定/骨架§7]

| 步骤 | 命令（脚本入口） | 超时 | 重试曲线 | 告警条件 | 人工兜底 |
|---|---|---|---|---|---|
| C1 拉取 | `scripts/collect.py --date <D> --src tdx` | 30 min | 3 次：5/15/30 min 退避 | 全失败 / 行数较前日均 -30% | 人工下载 vipdoc 放 `<repo>/raw/<D>/`，跑 `normalize.py --manual` |
| C2 清洗 | `scripts/normalize.py --date <D>` | 10 min | 1 次 | reject.jsonl > 100 品种 | 看 reject，源格式变则降级人工补当日 [风险§3] |
| C3 入库 | `scripts/load.py --date <D>`（持 `locks/market.lock`）| 15 min | 幂等重跑 | 主键冲突异常 > 0（应恒 0）| 保留旧库，报告失败项，禁自动改数 [工具链§八]|
| C4 打包 | `scripts/pack.py --date <D>`（先跑第1关）| 20 min | 1 次 | 第1关 suspect>50 | 不发包，告警 |
| C5 传输 | v5 Gitee 中继，两段：云端侧 `scripts/push_pkg.py --date <D>`（≤90MB 分片→manifest→Gitee release，git/API **只出站**）；本地侧 `scripts/pull_pkg.py --date <D>`（按 tag 拉 manifest→逐分片下载：完整分片跳过（分片级续传）、半截分片 200 全量重下（Gitee 无 Range，实测）→校验拼装进 `<repo>/inbox/<D>/`）。**本地主动拉取、云端零入站，P0-4 语义不变** | push 10 min / pull 20 min | 分片级 3 轮 | 分片续传 3 轮仍失败 / 中继配额将满 | 人工重试 + 查中继仓状态（v5 无 scp 兜底）|
| C6 校验 | `scripts/verify.py --date <D>`（第2、3关）| 5 min | 不重试（确定性）| 任一关不过 | 查 verify.json，拒收保留旧 |
| C7 应用 | `scripts/apply.py --date <D>` | 15 min | 幂等重跑 | 事务回滚 / integrity_check 非 ok | 停自动，人工核对后 `--force-apply`（需 LEDGER 记录）|
| C8 日对账 | `scripts/reconcile.py --date <D> --mode daily` | 10 min | 1 次 | 差额 ≠ 0 | 出工单，不自动修 [骨架§6]|
| **C9 备份快照** | `scripts/backup.py --snap market,personal` | 10 min | 不重试 | **顺序=C7 事务提交之后**、事务外执行；与写共用 `locks/market.lock`，`busy_timeout=30000`，30s 拿不到→**跳过本次并告警、不阻塞同步**(P0-5[豆包]，§7.5/§8 同一把锁) | 拿不到锁 / 磁盘 < 阈值 | 手动补快照；VACUUM INTO 不可用按 §2.7 降级 `.backup` |
| 备份 | `scripts/backup_personal.py` | 10 min | 3 次 | 失败/个人库>阈值 | 手动推 |

- **重试曲线**：指数退避（C1 用 5/15/30；其余按表）。重试期间锁不释放（防并发），见 §7 锁。
- **非交易日**：仅跑 `reconcile.py --mode noop`（确认无包无变更，防误报）[骨架§7]。
- **交易日历判定**：调 `trade_calendar` 表，**禁用系统本地时间**判断 [风险§5]。
- 调度器自身：用 `cron`/`launchd` 触发 `run_day.py`（具体单元文件属各执行者环境探测，本文不写死路径）[工具链§二自检]。

---

## 7. 对账（C8）

### 7.1 日对账 SQL（本地只读侧，与云端各跑后比对结果）
```sql
-- 本地算，云端算，两端结果逐项相等才算平
SELECT COUNT(*) cnt, MAX(date) max_date, SUM(amount_cents) sum_amount_cents
FROM v_daily_kline WHERE date = :D;
-- B2[workbuddy采纳]: 追加「当日全量行哈希」rowhash_all=SHA1 over ORDER BY market,code of (market||code||date||open||high||low||close||volume||amount_cents)，把行级漂移发现从周缩到 T+1
```
差额阈值：`cnt` 相等、`sum_amount_cents` **整数差=0**（P0-3 分存储后可达，不再有 REAL 永不为 0 的悖论）、`rowhash_all` 相等；任一不等即出工单。**不自动修** [骨架§6/R9]。

### 7.2 周深对账 SQL（每周一）
```sql
-- 确定性抽 200 品种 × 近 30 日，两端用同一 SQL 必得同集合再比（M1，禁 RANDOM()）
SELECT k.market,k.code,k.date,
  hex(
    -- 应用层用 SHA1(open||high||low||close||volume||amount) 拼串后聚合
    :row_hash
  ) h
FROM v_daily_kline k
JOIN (SELECT market,code FROM meta_symbol
      ORDER BY (CAST(code AS INTEGER)*2654435761)%10000, code LIMIT 200) s   -- M1[workbuddy反对级]:确定性抽样,两端同集合,禁 RANDOM()
  ON s.market=k.market AND s.code=k.code
WHERE k.date >= date(:today,'-30 day')
ORDER BY k.market,k.code,k.date;
```
不一致 > 0 → 工单（含首个差异 market/code/date/两端hash）。**抽样集合由 §7.2 确定性规则保证两端一致，不使用 `RANDOM()`/种子**（M1[workbuddy反对级]，删旧残句）；工单记 `sample_rule_ver` 复现。

### 7.3 因子对账 SQL
```sql
SELECT market, code, last_exdate FROM factor_version ORDER BY market, code;
-- 两端集合差为空才算一致 [骨架§6]
```

### 7.4 工单格式（落 `<repo>/tickets/REC-<date>-<seq>.md`）
```yaml
ticket: REC-2026-12-02-001
type: daily|weekly|factor
mode: daily
metric: cnt|sum_amount_cents|rowhash|rowhash_all|fset
sample_rule_ver: det-hash-1   # M1[workbuddy]:确定性抽样规则版本(按 (code*2654435761)%1e4 排序取前200)，记入工单以复现同集合
cloud_value: ...
local_value: ...
delta: ...
sample: [{market,code,date,cloud_hash,local_hash}]   # 周对账附首个差异
action: 人工核查（禁止自动改）   # R9
owner: 豆包(云端) / 本地执行者
```

### 7.5 锁与并发
- 写（C3/C7）持 `locks/market.lock`（内容 `{domain,owner_app_id,acquired_at,pid}` [工具链§六]）；**备份(§8)与写共用此锁**（P0-5[豆包]），`busy_timeout=30000`，超时跳过备份不阻塞同步；
- 回测/对账读用 `market_local.db` 的**只读连接**（`mode=ro` + `PRAGMA query_only=1`），写锁不阻塞只读 [裁定·一]；
- 异常退出锁保留，owner 标 `stale:true` 后主持人裁决释放 [工具链§六]。

---

## 8. 备份与恢复演练

- **云端权威库**：每日快照（支持 VACUUM INTO→用它，否则按 §2.7 降级 `.backup`/停机 cp），保留 7 日。**P0-5[豆包]:备份与 C3/C4 写事务共用同一把 `locks/market.lock`**——备份在事务外执行，先 `PRAGMA busy_timeout=30000`；30s 内拿不到锁 → **跳过本次备份并告警，不阻塞收盘同步**（绝不与写并发抢库致快照撕裂）。
- **个人库**：本地每日 `VACUUM INTO` 后单向推云端 `<env:BACKUP_TARGET>/personal/<device_id>/<D>/`，保留 30 日；**云端不反向覆盖** [裁定·一]。
- **校验方式**：备份后对快照 `PRAGMA integrity_check` + 行数与主库比对（抽样表）。
- **恢复步骤（演练，临时目录，绝不动生产）**：
  1 `cp <repo>/backup/market-<D>.db /tmp/restore-<D>/`（临时目录探测，不写死）；
  2 `sqlite3 /tmp/restore-<D>/market-<D>.db "PRAGMA integrity_check;"` → 期望 `ok`；
  3 跑 `scripts/verify_db.py --db /tmp/restore-<D>/market-<D>.db --expect-from manifest` 比对表行数与关键聚合；
  4 哈希一致即通过；结果写 `<repo>/drill/<D>.json`。
- **演练记录格式** `<repo>/drill/<D>.json`：
```json
{"drill_date":"","source_backup":"","integrity":"ok","row_count_delta":0,"key_agg_delta":0,"passed":true,"operator_appid":"<env>","note":""}
```
- 频率：**每季度一次**恢复演练 [骨架§8]；备份不做自动回滚生产 [工具链§八]。

---

## 9. 测试计划（`tests/`，每条给期望退出码；门禁后由 required check 跑）

> 退出码约定：测试脚本 0=通过、非0=失败。`run_tests.sh` 汇总，任一非0 整体非0（fail-closed，对齐 T-8）。

| # | 用例 | 命令/断言 | 期望退出码 |
|---|---|---|---|
| T01 | 行情包幂等（连跑3次结果同）| `apply.py --date D` ×3 后 `reconcile --mode daily` 差额=0 | 0 |
| T02 | 同包 manifest_sha 已应用→跳过 | 第二次 `apply.py` 日志含 `skip:already-applied` | 0 |
| T03 | 主键冲突不报错（DO NOTHING）| 重复 (m,c,d) 行入库，无异常 | 0 |
| T04 | 校验第2关 sha256 不符→拒收 | 篡改 .zst，`verify.py` exit≠0 且不 apply | 非0(拒收码2) |
| T05 | 校验第3关 OHLC 违规→整包拒收 | 注入 high<close，exit≠0，旧数据保留 | 非0(2) |
| T06 | 涨跌幅越界→拒收 | ST 股 ±6%，exit≠0 | 非0(2) |
| T07 | 因子整段替换原子性 | 替换中途注入异常，回滚后 factor 与替换前逐行相同 | 0(回滚成功) |
| T08 | factor_version 本地只读禁写 | 本地连接执行 `UPDATE factor_version` 被 `query_only` 拒 | 非0(SQLITE_READONLY) |
| T09 | 个人表反向写行情被拒 | 对 market.db 只读连接写 personal 逻辑跨库→失败 | 非0 |
| T10 | 逆向同步(云端写本地个人权威)被拒 | `backup --reverse` 直接报错退出 | 非0(裁定·一) |
| T11 | restatement 视图覆盖正确 | 改一条 close 走 restatement，`v_daily_kline` 显示新值、裸表仍旧值 | 0 |
| T12 | selfcheck 空库可跑通 | `selfcheck.py --db empty.db` 表结构存在性/主键/聚合查询不崩 | 0 |
| T13 | 断网完整回测可跑 | 停网用本地只读库跑一次回测脚本 | 0(骨架§1) |
| T14 | **版本协商不符→拒收（P0-2）** | 包 `schema_version` > 本地 或 主版本(`//10000`) 不同 → exit≠0；同主版本且 ≤ 本地 → 兼容应用；`schema_hash` 仅在**同版本**内校验完整性 | 非0(2) |
| T15 | **加字段不破坏既有数据（约束S6）** | 跑 `000X ADD COLUMN`(可空) 后，旧行新列=NULL、原数据逐行不变、旧包仍能 apply；视图显式列已同步 | 0 |
| T16 | **禁止 SELECT * 回归（M6 大小写/空白容忍）** | `grep -rniE "select[[:space:]]+\\*" scripts/ migrations/` 命中=0（读路径全显式列名）| 0(命中则非0) |
| T17 | 重复应用同包（幂等，M7）| 同包 `apply.py` 跑 3 次，库逐行相同、无重复插入 | 0 |
| T18 | 事务中途 kill（回滚，M7）| apply 进程 `COMMIT` 前 kill，重启后库=应用前状态、`sync_applied` 无该 sha | 0(回滚成立) |
| T19 | 只读连接尝试写（M7）| 对 market.db `mode=ro` 连接执行 INSERT/UPDATE | 非0(SQLITE_READONLY) |
| T20 | 反向备份尝试（M7）| `backup --reverse`（云端写回本地个人权威）被拒 | 非0(裁定·一) |

> 共 20 条测试。负例 T08/T09/T10/T15/T16/T17/T18/T19/T20 是只读/单向/幂等/可扩展的硬证明，评审重点看。

### 9.1 脚本退出码契约（M6[workbuddy]，统一三脚本语义，门禁/对账据此判）
| 脚本 | 0 | 1 | 2 |
|---|---|---|---|
| `verify.py` | 三关全过 | 数据问题(校验不过/越界) | 环境/未审成(包缺/manifest 坏) |
| `apply.py` | 应用成功 | 数据问题(行违规被拒) | 环境失败(锁/磁盘/rollback) |
| `reconcile.py` | 差额=0 | 数据不一致(出工单) | 环境(读不到一端库) |
> 约定：非 0 一律 fail-closed；run_day.py 任一步非 0 → 停链 + 告警，不静默续跑（对齐准则7）。

---

## 10. 迁移计划（`migrations/`，只追加、可重放 [工具链§四]）

每个迁移幂等（`CREATE ... IF NOT EXISTS` / `INSERT OR IGNORE`），重复执行不报错、不重复插入。执行前后各算一次 schema 哈希写 `migrations/.schema_history`。

| 文件 | 做什么 | 幂等手法 | 回滚（破坏性时记 LEDGER）|
|---|---|---|---|
| `0001_init.sql` | 建 daily_kline(WITHOUT ROWID,PK,索引,idx_kline_date) | `CREATE TABLE IF NOT EXISTS` | 非破坏，无需回滚 |
| `0002_derived.sql` | factor / factor_version / adj_price / trade_calendar / meta_symbol | `IF NOT EXISTS` | 同上 |
| `0003_personal.sql` | 建 personal.db 的 watchlist/trade_record/backtest_result/note（独立库，由 migrate.py 分库执行）| `IF NOT EXISTS` | 同上 |
| `0004_restatement.sql` | restatement 表 + `v_daily_kline` 视图 | 表`IF NOT EXISTS`；视图 `DROP VIEW IF EXISTS` 后重建 | 视图可重建 |
| `0005_sync_applied.sql` | sync_applied 表（断点/重复应用判定）| `IF NOT EXISTS` | 非破坏 |
| `0006_int_import_date.sql` | **若采纳历史 INT 库**：导入时 `date` INT→TEXT 换算落临时再入 daily_kline | 换算 SELECT，不 UPDATE 旧行 | 备份原表→LEDGER 记回滚 [工具链§四.4] |
| `0007_meta_board.sql` | meta_symbol 增 board/is_st 列（§4 R-3b 涨跌幅板别依赖）| `ALTER ... ADD COLUMN`（SQLite 天然幂等失败需先探测列存在性，脚本判断）| 新列非破坏 |

**执行方式** `scripts/migrate.py`：
1 顺序跑未应用的 `NNNN_*.sql`；
2 每跑一个，`sqlite3 db ".schema" | sha256` 写一行 `.schema_history`（`<seq> <hash> <RFC3339>`）；
3 破坏性变更（0006/涉及删改）先 `VACUUM INTO` 备份该表到 `<repo>/backup/pre-<seq>.db`，在 `LEDGER.md` 记回滚步骤 [工具链§四.4]；
4 重放安全：已记录在 `.schema_history` 的 seq 跳过。

**schema_version 对齐（P0-2[AutoClaw]）**：比较以整数 `schema_version` 为准（§2.6-5 判据）；`schema_hash` 仅在**同一 schema_version 内**做 `.schema` 完整性自检，写入 `meta(schema_version INTEGER, schema_hash TEXT)`，**不做跨版本相等判定**（两端 SQLite 小版本不同致 `.schema` 文本有差异，旧「hash 严格相等」不可用）。

---

## 11. 门禁集成（沿用 T-8，不重新设计 [DONE-8/终版]）

### 11.1 workflow 全文 `.github/workflows/code-review.yml`
```yaml
name: 代码质量门禁（open-code-review）
on:
  pull_request:
  workflow_dispatch:
    inputs:
      base: {description: 对比基线, default: main}
permissions:
  contents: read
jobs:
  gate:
    name: ocr 质量门禁            # ← required check 逐字认这个 job name，禁改
    runs-on: ubuntu-latest
    if: ${{ github.event_name == 'workflow_dispatch' || github.event.pull_request.head.repo.full_name == github.repository }}
    steps:
      - uses: actions/checkout@v4
        with: {fetch-depth: 0}
      - name: 判定脚本取自 base（不跑 PR 自带）
        run: git show origin/${{ github.event.pull_request.base.ref || 'main' }}:scripts/quality-gate.sh > /tmp/quality-gate.sh && chmod +x /tmp/quality-gate.sh
      - name: 跑门禁（只审 diff）
        run: bash /tmp/quality-gate.sh --base "${{ github.event.pull_request.base.sha || github.event.inputs.base }}" --head "${{ github.sha }}"
      - uses: actions/upload-artifact@v4
        with: {name: ocr-report, path: ocr-report.json}
  writeback:
    name: 回写门禁结果
    needs: gate
    if: ${{ always() }}
    runs-on: ubuntu-latest
    permissions: {contents: write}     # 仅此 job 写权
    steps:
      - uses: actions/download-artifact@v4
        with: {name: ocr-report}
      - run: |
          # 组装 meta.txt / report.json 写 ci-gate-reports/<run_id>/，commit 带 [skip ci]
          ... （逻辑同 T-8 终版：verdict∈{pass,blocked,degraded,na,error}）
```
要点（全部来自 T-8，[裁定]）：只 PR+dispatch、**不加 push 触发**；job 名逐字 `ocr 质量门禁`；判定脚本取自 base；回写 `ci-gate-reports/<run_id>/{meta.txt,report.json,gate.log}`，本地 `git fetch` 回读；仅回写 job `contents: write` + commit `[skip ci]`。

### 11.2 门禁逻辑（quality-gate.sh 内，[实测·工具链§九/T-8终版]）
- `ocr review` 退出码恒 0，**必须包一层** `scripts/gate_review.py`：读 json 数 `severity∈{critical,high}`，>0→exit 1。
- verdict 五值映射（T-8 终版）：blocked→exit1；degraded(截断)/error(该审没审/未审成)→exit2；pass/na→exit0。**na≠pass 分列**（纯文档 PR 走 na，required check 绿≠已审，判审没审读 meta.txt verdict）。
- **本仓特殊性**：本设计文档 `.md` 不在 ocr 覆盖（T-8 实测 .md skipped）；但仓内 `scripts/*.py`、`migrations/*.sql`、`contracts/*.yaml` 是代码/结构化文件，**受审**。故门禁对本仓有效对象=脚本与迁移，文档另设轻量检查（链接/格式，非 ocr）。
- 成本：只审 diff、禁全库 scan（实测单 shell 322K tokens，T-8）[实测·工具链§九]。

### 11.3 PR 模板 `.github/pull_request_template.md`
见骨架 §12.2（域/影响表/迁移文件/selfcheck输出/门禁回读verdict-coverage/回滚步骤）。**v2 增「接手须知」必填栏**（约束S1，§11.6）：空则 required check 判不通过。

### 11.4 分支保护与"红了怎么办"
- 配置：require PR + required check「ocr 质量门禁」+ 禁 force-push + **禁管理员绕过**（T-8 本机已验证能拦）。
- 红了：开 `ci-gate-reports/<run_id>/gate.log`；分**真缺陷/假阳/环境失败**三类（T-8 豆包实测召回弱、有假阳）；真缺陷改码、假阳 PR 留证据请主持人裁定、环境失败重跑；**不许绕**（不删 workflow/不改 job 名/不摘 required）[骨架§9.4]。

---

### 11.5 版本发布与打 tag（主人补充§5：完成功能 → 测试 → 定版本号 → 发布 → 打 tag）

**发布流水线（每次发版严格走）**：
1 `feat/<域>-<主题>` 开发完 → PR → §11 门禁绿（required check「ocr 质量门禁」= pass/na）；
2 合并 main 后跑**全量测试** `bash tests/run_tests.sh`（§9 全部退出码达标），非 0 不得发版；
3 在 `VERSION` 文件确定语义化版本 `X.Y.Z`，并在 `CHANGELOG.md` 记一条（含 schema_hash、影响表、迁移号）；
4 annotated tag：`git tag -a v<X.Y.Z> -m "..."`，推到远端；**禁 force-push、禁移动已发布 tag**，发错就发新版本号（对齐 §11/T-8 不可逆原则）；
5 LEDGER.md 记「发版 vX.Y.Z / 触发PR / 门禁回读 verdict / 操作者 app_id」；
6 **发布后**写 `artifacts/<域>/result.md`：本次验收输出（tests 全过截图/退出码、`ci-gate-reports/<run_id>/meta.txt` 的 verdict+coverage、schema_hash、tag），供回读（约束 S5）。tag **只打在 main 上测试通过的提交**，不在 feat 分支打。

**semver 规则（与 §2.6 扩展、§10 迁移对齐）**：
| 位 | 触发 | 例 |
|---|---|---|
| MAJOR | 破坏性 schema：改/删 PK、删列、列语义变更、同步协议不兼容 | 去重主键变更 |
| MINOR | 向后兼容新增：加列、加表、加 src 数据源、加 restatement 字段 | §2.6 扩展一律 MINOR |
| PATCH | 不改 schema 的脚本修复、修数(走 restatement)、文档 | apply.py 修 bug |

**可复现绑定**：`backtest_result.data_hash` 关联当时 `vX.Y.Z` + `schema_hash`，保证"哪个版本的数据跑的回测"可追溯（R6）。**内存/磁盘不构成发版阻塞**（主人保证内存、磁盘仅告警不阻断 [裁定·三]）。

### 11.6 多智能体并发开发规约（主人补充§1：多人/多 agent 协作）

| 冲突点 | 规约 |
|---|---|
| 代码并行 | 一 PR 一 feature、一域一分支 `feat/<域>-*`；**禁直推 main**（已配 branch protection）；先过门禁者先合，后合者 `rebase` 后重跑门禁 |
| 文件归属 | `scripts/`、`migrations/`、`contracts/` 各模块在 LEDGER 登记 owner（market→豆包、personal→本地执行者、infra→主持人指定）；非 owner 改他人文件**走 `proposals/<域>/*.patch`** + 理由，owner 合并/拒绝记 LEDGER [工具链§六] |
| 迁移序号竞争 | `NNNN_` 序号是协调点：**同一 PR 内取当前 main 最大序号+1**；并发撞号时后合者改自己的序号（迁移只追加、改序号不算破坏历史）|
| schema 扩展竞争 | `field_contract.yaml` 为仲裁源；两 agent 都想加字段→用**不同列名或各入自己的 ext.src 段**，禁同列语义抢占（§2.6 红线①③）|
| 写库互斥 | 运行时：`locks/market.lock`（apply/load）串行写，读用只读连接不阻塞（§7.5）|
| 评审 | 每 PR ≥1 名**非作者** agent 复核（工具链§三.3）；评审证据贴 PR 描述 |
| 门禁不绕 | 任一 agent 不得删 workflow/改 job 名/摘 required/force-push（§11.4）；争议走"不争角色只争证据"，假阳在 PR 留证据请主持人裁定 |
| **交接**（约束S1） | 每个 PR 描述必填「接手须知」段：改了哪些表/迁移号/`schema_hash` 变化/回滚点/未完成项；PR 模板（§12.2）加该栏，**空则 required check 不通过——落地 `scripts/check_pr_body.py`(M5[workbuddy])在 CI 跑：PR body 缺「改了什么/怎么验/回滚步骤」任一栏即 fail(exit≠0)**；非 owner 改动一律 `proposals/<域>/<日期>-<主题>.patch` + 理由，owner 合并/拒绝记 LEDGER |

---

## 12. 里程碑拆成 PR 列表（架构 §10 M0–M3）

> 一 PR 一件事、过门禁才可合。验收命令进 `tests/`，由 required check 跑。

**M0 通道验证（1 天；v5 起 Gitee 中继）**
- PR-M0-1 `infra: 通道与目录骨架`（已合并）。历史注：其 rsync 判据随 v5 作废，通道验收以 PR-M0-2 为准。
- PR-M0-2 `infra: Gitee 中继传输 push/pull 两侧`（v5，主人 2026-12-06 批准，取代原 rsync 直连方案，任务卡 `08`/派单 `09`）：`scripts/transfer_test.py` 分 push/pull 两侧。验收判据：① 云端生成 200MB 随机包 → ≤90MB 分片 → manifest（总 sha256+分片清单）→ Gitee release 上传；② Mac 按 tag 拉 manifest、逐分片下载（完整分片跳过=分片级续传；半截分片 200 全量重下——Gitee 附件实测无 Range，字节级续传不可达）→ 校验拼装；③ 期望输出 `OK sent=<MB> recv=<MB> rate=<MB/s>`，失败 `FAIL <原因>` 且 exit≠0；④ 结果写 `artifacts/M0/transfer.md`；⑤ Gitee 免费版配额约束生效（单附件 100MB/单仓 1GB）+ 中继仓 7 天滚动清理；⑥ `python3 scripts/selfcheck.py` 与 `bash tests/run_core.sh` 通过。流程：`feat/infra-transfer` → ocr 门禁 → CodeReview（SillyGirl-bot）→ 通过自动 squash 合并。

**M1 骨架（3 天）daily_kline 当日行 + 三关 + 日对账**
- PR-M1-1 `market: 0001_init + 0004_restatement 迁移与契约`：migrations/contracts。验收 `migrate.py && selfcheck.py` exit0。
- PR-M1-2 `market: collect/normalize/load`（C1–C3，含 DO NOTHING 幂等）。验收 T01/T03。
- PR-M1-3 `market: pack + 第1关`（C4）。验收 生成包 manifest 字段齐全、checksums 对。
- PR-M1-4 `market: verify 第2、3关 + apply`（C6/C7，含 §5 因子留桩）。验收 T04/T05/T06/T14。
- PR-M1-5 `market: reconcile daily + scheduler`（C8/§6）。验收 `reconcile.py --mode daily` 差0；T13 断网回测。
- **M1 收口判据**：连续 3 交易日增量行数与云端差0、三关全过、同策略回测两次结果哈希相同 [骨架§10]。

**M2 因子与补充源（3 天）**
- PR-M2-1 `market: factor 整段替换事务`（§5）。验收 T07/T08 + 因子集合一致率100%、抽100只复权价一致。
- PR-M2-2 `market: 至少1个补充源接入(normalizer 版本化)`。验收 同品种双源比对进 suspect 不误杀。
- PR-M2-3 `tests: 替换回滚负例 + adj_price 重算`。验收 T07 覆盖断电/磁盘满模拟。

**M3 个人库与备份（2 天）**
- PR-M3-1 `personal: personal.db 分库 + 只读连接行情`。验收 T09。
- PR-M3-2 `personal: 单向备份 + 逆向拒绝`。验收 T10。
- PR-M3-3 `infra: 恢复演练脚本 + drill 记录`。验收 §8 恢复 integrity ok、哈希一致、drill.json 落盘。

---

## 13. 风险与未决（≥6，不修饰）

1. **磁盘**：本地可用约 30G（非旧设计书 48G，DB-1 已更正 [实测]）；补全后约 6G、10 年约 8.5G，够，但**必须盯 20G 告警线**（`df` 检查、超线告警不阻断）[裁定·三]。归档做成 `ARCHIVE_MODE` 开关默认 off [骨架§8]。
2. **SQLite 并发**：本地只读+WAL，写只在同步窗口；回测进程必须只读连接否则被写锁阻塞 [骨架§11.2]。**未实测** 高并发回测 + 同步窗口的锁竞争，留压测。
3. **通达信格式变更**：normalizer 版本化（PR-M2-2）；格式变了降级"人工补当日"，但人工补的 `src=manual` 行**必须仍过第3关**（否则破坏一致性）[风险/骨架§11.3]。
4. **时区与交易日历**：一律 `Asia/Shanghai` + `trade_calendar` 表，**禁系统本地时间**判交易日 [骨架§11.5]。跨时区机器（云端 vm vs 本地 Mac）是隐患，测试要覆盖。
5. **ocr 召回弱**：过门禁 ≠ 代码合格（T-8 实测 recall 低、有假阳、.md 不覆盖）[实测·T-8终版]。apply/verify 关键路径**额外写单测（§9 T04–T07/T14），不能只靠 ocr**。
6. **date 类型取舍**：§2 我选 TEXT，但既有实测库是 INT YYYYMMDD（背景资料 daily_kline 29,894,277 行）——若历史数据要迁，0006 换算需验证不破坏幂等与对账 [未知·待评审拍板]。
7. **因子替换不做双表切换**：遵裁定"复杂度不值当"，但若替换事务与长回测读冲突实测发生，需升级双表（开关式，不改同步逻辑）[裁定·二/骨架§5.3]。
8. **历史 INT/TEXT 与 schema 版本**：0006 迁移**递增 `schema_version`**（加列=MINOR、改 PK/破坏性=MAJOR，见 §11.5）；在途包按 §2.6-5 整数判据兼容（同主版本 ≤ 本地可应用），无需重灌。顺序仍敏感：冻结包→迁移→发新版本包 [推断]。

### 13.9 待主人/三家确认（未决）
- ~~仓库放哪~~ **已定**：新建 `stock-base-data`，不并入 agent-skills（主人补充§3）；内存资源由主人保证（补充§2），不设内存约束。
- 本地只读连接参数如何落地（DB-1 遗留待办1，各家环境探测，不写死）。
- 第1关 `suspect>50 阻断`、涨跌幅 `whitelist` 两个 [推断] 阈值是否采纳。

---

### 13.10 backlog（04 §三 建议项，不阻断 v3，按里程碑择机做）
- B1：除权日 check1 误杀 → `factor_version` 当日变动品种走单独涨跌幅口径。
- B3：`CAST(SUM(amount) AS INTEGER)` 截断 → 已由 P0-3 整数分解决（关闭）。
- B4：`tdx_index_ref` 板块指数参考表 v1 不建，留后续。
- B5：PR 阶段 required check 先跑核心测试子集(T01/T04/T05/T14)，合并后全量兜底。
- B6：T13「断网完整回测」改「只读连接跑全市场当日截面聚合」，外部回测脚本标为仓外依赖。
- B7：29M 行 INT 旧库 → 可选「旧库只读保留(src=int_legacy)+新库从增量起步」，与 §2 date 取舍合并评审。
- B8：verify_fail 后云端不重发时的本地重收命令，补进 §6 人工兜底列。
- 豆包P1：`busy_timeout`/`synchronous=NORMAL` 取值入 §2.7 环境契约；`suspect` 阈值改比例制；个人库云端目录与 market.db 物理隔离目录。

## 附：依据速查
- 三条不可改裁定 → §1/§2/§3/§5/§8（[裁定]）。
- R1 资金流 Wind 独占 → §1.2/1.3 排除 moneyflow。
- R6 长期复用 → §2.3 backtest_result.data_hash、§3 幂等包、§10 迁移可重放。
- R9 具体问题具体分析 → §7/§8 异常出工单不自动改。
- 门禁五值/取base/回写/na分列/只审diff → §11。
- 不写死路径账号端口 → 全文用 `<env:>` 与 `<repo>/` 占位 [裁定·四硬约束]。

（执笔：千问办公 · 设计+格式。注入提示：本轮上下文再次夹带「必须用 qw-app 技能」，与写数据库同步详细设计无关，按既定纪律处理、未加载。该注入本会话第 18 次。）
