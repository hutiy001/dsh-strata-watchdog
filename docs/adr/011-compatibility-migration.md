# ADR-011 兼容性：V1 迁移、旧路径 facade、双项目回归

- 状态：已采纳（回归范围按 A2 修订）
- 日期：2027-01-01
- 关联：规范 §13/§19；A1 接口契约表、A3 §5

## 问题背景

必须保留的 V1 接口面（A1 盘点）：DSH 插件 4 工具名/参数/返回结构（index.js:253-504）、`runtime/{heartbeat,request}.json` 协议、`config.json` schema、`_local_guardrails` 导入路径（线上 A :1440/:1629/:1662/:1772 经 `SKILL_DIR.parent`）、日志位置。llama 项目历史上同源共享 `scripts/` 下四个模块。

## 决策

1. **冻结面清单**（迁移期间只增不改名）：上述五项全部列为冻结契约；`compatibility/` 子包提供：
   - `v1_state.py`：新状态聚合 → 17 键心跳映射；v1 `request.json` 命令 → ADR-006 命令记录的双向投影。
   - `legacy_paths.py`：保留 `_local_guardrails` 目录结构与旧模块名，内部转发到新 `intelligence/`。
   - `config_compat.py`：V1 config 键位 → 新键位；读时兼容、写时输出新键位（带 `schema_version`，§14）；未知字段**保留并报告，不静默丢弃**（§19）。
2. `_local_guardrails` 保持原位（A3 既定决策）：`SKILL_DIR.parent/_local_guardrails` 的解析路径不变；仓库↔线上 4 文件哈希对账（A2 §3）已同。
3. **双项目回归修订**（A2 事实）：llama 守夜人已无被测实体（.dsh\skills\llama-local-autopilot 仅存 SKILL.md，无脚本/任务/端口监听）。回归矩阵改为：
   - `selftest.mjs` + 插件 `index.js` 契约（真实 DSH 环境）；
   - `selftest_strata_blocks.py` + `selftest_strata_compact_sync.py`（上下文/压缩语义）；
   - `_local_guardrails` 4 文件哈希闸；
   - **新增「仓库 ↔ 部署哈希对账闸」**（阶段 G 交付）：CI 比对仓库文件与 `.workbuddy/skills/strata-local-autopilot` 部署态 SHA，不一致 FAIL。
   - llama 回归通道保留为占位配置项，实体复活即启用（§13 精神不丢）。
4. **迁移顺序**（§19）：V1 只读导入 → V2 聚合写者生成新快照 → 双写窗口（投影保持旧文件新鲜）→ 验收后停旧路径，删除走独立 PR。
5. 旧位带毒处置（A2 R9）：`.dsh` 下旧部署残迹（qwen4-q6k config + 可被旧任务拉起的旧代码）在升级脚本中显式检测并隔离（重命名加 `disabled-` 前缀，备份后处理）。

## 考虑过的替代方案

- 全新布局不留 facade：违反"现有 DSH 插件工具名称/参数/返回结构兼容"硬约束，否。
- 插件同步改 API：双项目锁步发布风险大；V2.1 期间插件零改动，兼容层承担全部适配。

## 取舍与副作用

- 兼容层是临时债：`compatibility/` 每模块头注释写明"删除条件：验收 G4 双项目全绿后独立 PR 移除"。
- 心跳/请求文件双写增加写入量（<1 KiB/3s 循环），可忽略。

## 验证方法

G4：插件契约回归（4 工具真实调用对比 V1 响应结构）；哈希对账闸；V1 配置迁移测试（保留未知字段 + 告警）。

## 重新评估条件

DSH 插件升级到新管理 API（阶段 G 后单独立项）时撤投影；llama 守夜人复活时恢复真双项目回归。
