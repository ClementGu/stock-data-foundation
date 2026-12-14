-- migrations/0008_symbol_alias_seed.sql — 权威 alias 映射种子（P0-4）
-- 依据：#49 重做设计稿 v6 §2.2-① 补权威 alias 映射；300114（中航电测）换码为
--       302132（中航成飞），历史统一折叠到新代码（§1 选 B）。
-- 语义：只写数据、不改 schema；幂等（INSERT OR IGNORE + 主键 (old_market,old_code)），
--       重放不报错不重复；无 UPDATE/DELETE（配合 P0-3 禁删红线）。
-- source=manual：v6 §2.2-⑥ 换码事件源标 [未知]，采用人工登记流程；登记即生效。

INSERT OR IGNORE INTO symbol_alias
  (old_market, old_code, new_market, new_code, effective_from, reason, source, created_at)
VALUES
  ('sz', '300114', 'sz', '302132', '2025-02-17', 'code_change', 'manual',
   '2026-12-14T00:00:00+08:00');
