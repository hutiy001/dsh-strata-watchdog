# MIGRATION — STRATA 守夜人 V1 → V2.1 迁移方案

> 本文档对应规范 §19（V1 迁移、升级和回滚）、§14（配置与持久化）、§20（分阶段实施计划与 Git 约束）。
> 覆盖范围：权威基线的确立、漂移风险 R1–R6 的处置结论、旧状态文件的只读导入、V1→V2 配置迁移、升级失败回滚流程、V2 数据隔离边界、删除旧兼容路径的前置条件。
> 读者：执行升级的运维人员、迁移评审人、后续维护者。
> 事实来源：`docs/audit/A2-drift-and-environment.md`（163 行）、`docs/audit/A3-migration-map.md`（62 行）、`docs/audit/A1-repo-inventory.md`、`docs/design/operations-scripts.md`（381 行）、`watchdog/compatibility/`、`watchdog/scripts/import_legacy_context.py`。
> 证据标注：**[已验证]** = 在仓库文档/代码中逐字核对；**[未验证]** = 依据规范推断；**[需实机]** = 必须真实环境验证。
> 相关文档：[架构](./ARCHITECTURE.zh.md)、[接口契约](./API.zh.md)、[配置 Schema](./CONFIGURATION.zh.md)、[测试与门禁](./TESTING.zh.md)、[运维脚本](./design/operations-scripts.md)。

---

## 1. 迁移总原则

规范 §19 原文的五条硬约束 **[已验证]**：

1. 在独立分支操作；记录 V1 SHA、分支、工作区状态和原安装路径；
2. 备份 config、runtime、logs、归档、缓存、计划任务定义和用户数据，并验证备份可读；
3. 先完成 V1 功能基线和工具接口清单；任何差异都记录；
4. **旧状态文件先只读导入，由 V2 对应聚合写入者生成新快照；不得多个组件同时写旧文件**；
5. **只有在所有消费者迁移并通过回归后，才可提出删除旧兼容路径的 PR**；
6. **回滚不得删除 V2 产生的历史归档或事务证据**；若 V1 无法直接读取 V2 数据，必须明确隔离保存并说明数据兼容边界。

本文档逐条给出这些约束在 V2.1 仓库中的落位。

---

## 2. 权威基线的确立

### 2.1 三份副本与漂移链（A2 §0）

| 别名 | 路径 | 大小(B) | mtime | SHA256 | 换行 | 行数 |
| --- | --- | --- | --- | --- | --- | --- |
| **A 线上** | `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\scripts\watchdog_service.py` | 98,921 | 2027-01-01 10:14:24 | `A8753BC7332D302D2A89126FA6161A7A46A468FCF333550F20C41A37E6C072CE` | LF | 2247 |
| B 仓库 | `…\dsh-strata-watchdog\watchdog\scripts\watchdog_service.py` | 91,903 | 2026-12-09 06:15:44 | `E3CBC0B8599AED3869F4631D0C5B37FE3389E586D511C42DE37F7859AEEAC074` | LF | 2111 |
| C 技能镜像 | `C:\Users\Administrator\.dsh\skills\strata-local-autopilot\scripts\watchdog_service.py` | 94,014 | 2026-12-05 09:27:11 | `154F7A93505198B89FCE2C42E57CBCF242ED773A76CF1E90CB51F7911B72512C` | CRLF×2111 | 2111 |
| BK1 | `…watchdog_service.py.bak-20270101-before-codex-catalog` | 91,903 | 2026-12-09 06:15:44 | 与 B **逐字节相同** | LF | 2111 |
| BK2 | `…watchdog_service.py.bak-20270101-before-codex-tool-trim` | 95,191 | 2027-01-01 09:22:30 | `1138897FECD74CBFDBDB03ABDBB331211CD41922932601034FB11065361EE22E` | LF | 2175 |

漂移链（A2 §0）：`B(12-09) ═ BK1 ──[变更①codex catalog 01-01 09:22]──> BK2 ──[变更②codex tool trim 01-01 10:14]──> A(现网)`。
diff 工件：`%TEMP%\v21-diff-out\01-B-to-BK2-codex-catalog.diff`（89 行）、`02-BK2-to-A-tool-trim.diff`（102 行）、`03-C-to-B.diff`（空）、`04-C-to-A.diff`（189 行）**[已验证]**。

### 2.2 结论（V1 权威基线 = 线上 A = 仓库 HEAD）

A3 §5「阶段 A 结论（2027-01-01 收口）」原文 **[已验证]**：

> **R1 已处置**：线上 7 hunks（codex models catalog + app-tool trimming）已按 BK1→BK2→A 链条以两笔提交回写仓库，`watchdog/scripts/watchdog_service.py` 与线上 A 逐字节一致（SHA A8753BC7…）；伴生两键（hotload `/v1/responses`、`proxy.codex_trim_app_tools={enabled:true,prefixes:[mcp__codex_apps__]}`）已入 config.example.json。**V1 权威基线 = 线上 A = 仓库 HEAD**（feature/strata-watchdog-v2.1）。

因此：

| 项 | 值 |
| --- | --- |
| V1 权威基线 | 线上 A = 仓库 HEAD `watchdog/scripts/watchdog_service.py`（98,921 B / 2247 行） |
| SHA256 | `A8753BC7332D302D2A89126FA6161A7A46A468FCF333550F20C41A37E6C072CE` |
| 摘要前 16 位 | **`a8753bc7332d`** |
| 开发分支 | `feature/strata-watchdog-v2.1`（不得直接改 main） |
| 迁移前仓库基线 | repo HEAD `2464dbf` = upstream `d4be6124`（A3 抬头） |
| 回滚点 | main@`2464dbf` + tag `V1-BASELINE`；线上证据快照 `v21-evidence/v1-deployed/`（A3 §3） |

**[已验证]**

### 2.3 回写仓库的两项能力（必须纳入 V1 功能基线）

| 能力 | 内容 | 影响 |
| --- | --- | --- |
| 变更① Codex 模型目录 | 新增 `codex_models_catalog() -> dict`（返回 `{"models": [ModelInfo…]}`，只列模型主 id、default 排首位、`context_window/max_context_window=ctx_size` 兜底 131072、`default_reasoning_level="low"` + 三档、`truncation_policy={tokens,10000}`、`input_modalities=["text"]`、带 `base_instructions`）；探针用 `?client_version=` 区分 Codex 与 DSH | 模型列表端点（`/v1/models` 唤醒探针）新增 Codex 目录响应分支 |
| 变更② Codex Apps 工具裁剪 | 新增 `_trim_codex_app_tools(body, path)`（读 `proxy.codex_trim_app_tools`，`enabled` 默认 True、`prefixes` 默认 `["mcp__codex_apps__"]`，仅处理 `/responses` 路径，从 `tools[]` 删 name 命中前缀的项，`tool_choice` 指向被裁工具时改 `"auto"`，异常原样放行）；响应加头 `X-Codex-Tools-Trimmed: dropped/total bytes=before->after` | 代理转发链（热加载 → 护栏 → 外置状态 → 压缩 → 引擎之前先裁剪） |

实测证据（A2 §1）：`2027-01-01 10:15:41 [codex] 裁剪云端 apps 工具：17/30 个，454746 → 41138 字节（省 427722 字节）`（10:15:57 再复现一次）。
不做裁剪的代价：Codex 把账号全部 Apps 连接器（GitHub/Drive/Gmail/日历…）的完整 schema 塞进每个 `/v1/responses`，17 个连接器 ≈ 428 KB ≈ **11 万 token**，正文才 ~9 KB，单独就能撑爆 131072 窗口 **[已验证]**。

---

## 3. 漂移风险 R1–R6 的处置结论

### 3.1 R1 线上功能未回仓 —— **已处置**

| 项 | 内容 |
| --- | --- |
| 事实 | A 比 B 多 7 hunks / +137 行（codex catalog + tool trim），`config.json` 多 2 键，仓库 `config.example.json` 当时也没有 |
| 处置 | 已按 BK1→BK2→A 链条以两笔提交回写仓库；伴生两键已入模板；并把「仓库↔部署哈希对账」做成回归闸 |
| 当前状态 | **已处置**（A3 §5）**[已验证]** |
| 闸的实现 | `watchdog/scripts/verify-deploy-parity.ps1`（CI `deploy-layout` job 调用）**[已验证]** |

### 3.2 R2 「双项目」前提失效 —— **已修订**

| 项 | 内容 |
| --- | --- |
| 事实 | llama 侧 `C:\Users\Administrator\.dsh\skills\llama-local-autopilot\` 只剩 SKILL.md（175,913 B），**无脚本 / 无任务 / 无端口监听**；`Get-ScheduledTask` 无 `llama-watchdog`；18080/18081 无监听；`.workbuddy\skills\llama-local-autopilot` 目录不存在；部署 `config.json` 的 `peer_autostop.peer_dir` 指向**已不存在**的目录 |
| 修订 | 双项目回归重定义为五项：**`selftest.mjs` + 插件 `index.js`**、**`selftest_strata_blocks.py`**、**`selftest_strata_compact_sync.py`**、**`_local_guardrails` 四文件**、**新增「仓库 ↔ 部署哈希对账闸」**；`peer_autostop` 的 llama 分支按「**可选能力、默认关闭**」迁移 |
| 其它处置 | llama SKILL.md 引用的 `tests/`、`review_guard.py`、`compact_recall.py`、`compact_gate.py`、`state_cli.py`、`selftest_auto_state.py`、`selftest_archive.py` **两处均不存在**；双侧同步条款列入 V2.1 文档重写清单或恢复真 llama 对端 |
| 当前状态 | **已修订**（A3 §5）**[已验证]** |

### 3.3 R3 `.dsh` 旧部署位带毒可复活 —— **需四层护栏静默降级**

| 项 | 内容 |
| --- | --- |
| 事实 | `.dsh\skills\strata-local-autopilot\` 保有**完整旧部署残迹**：`config.json` 14,717 B（mtime 12-07，`models.default = qwen4-q6k`，带 `$restored_note`，与现部署的 IQ3_XXS 默认完全不同）、`runtime\heartbeat.json`（**watchdog_pid 4556**，`heartbeat_at 1798629543.7` = 2026-12-30 19:19:03 +08）、`logs\`（`compaction.jsonl` 23 KB、`compact_archive.jsonl` 4.09 MB、`blocks_cache.json` 316 KB，最后活动 12-26 17:08）、11-19 起的 `server-*.log`、`scripts\ensure_watchdog.py`（目标任务名还是旧的 `strata-watchdog`，且无对应计划任务）、`watchdog_service.py.bak-20261121-before-peer-mutex`（45,582 B） |
| 危害 | 12-30 之前它真实跑过；任何人再从 `.dsh` 注册任务 → 旧默认模型 + **无护栏、无外置状态、无折叠、无召回**的四层能力静默失效的守夜人，**且不报错** |
| 根因 | 从 C 位运行 → `SKILL_DIR.parent/_local_guardrails` 解析到**不存在**目录；四处 import（`compact_blocks` / `guardrails` / `external_state` / `compact_archive`）各自包在 try/except 里「异常，原样放行」 |
| 处置 | ① 归档或删除 `.dsh` 的 `config/runtime/logs` 残迹，只留 SKILL.md 文档位；② **V2.1 安装器应校验 guardrails 目录存在，而非 try/except 吞掉**；③ A3 把 C 列为 **R9「带毒旧位可复活」**，阶段 A–E 退出条件 = **线上与归档目录同时命中当前哈希**；④ `upgrade.ps1` 步骤 3 提供 `-OldResidueDir`（默认即 `C:\Users\Administrator\.dsh\skills\strata-local-autopilot`）：把其中 `config.json`、`runtime/`、`logs/`、`scripts/` 等**先复制进备份目录，再重命名为 `disabled-` 前缀**（原文件不丢，**不能静默复活**），并写 `residue-isolated.txt` 逐条记录动作 |
| 当前状态 | **护栏本身仍是静默降级**（`compatibility/legacy_paths.py` 的既定口径是「异常吞掉并原样放行，降级事实用报告显式告知」）**[已验证]** |

### 3.4 R4 守护脆弱性 —— **需收紧**

| 项 | 事实（A2 §5、§6） | V2.1 目标 |
| --- | --- | --- |
| 监听面 | `proxy.listen_host = 0.0.0.0`，**无鉴权**，11500 LISTENING 0.0.0.0 ← PID 10116 pythonw | 收回 `127.0.0.1`（ADR-010）；管理面走 11502 + Bearer 令牌 |
| 触发器 | 计划任务 `StrataLocalWatchdog` **仅 `<LogonTrigger/>`**（无 boot、无 recurrence） | ADR-005：BootTrigger + LogonTrigger 双触发 |
| 运行时限 | **`ExecutionTimeLimit = PT72H`** → 72h 到点被强杀 | ADR-005：取消 ExecutionTimeLimit |
| 重启策略 | `RestartOnFailure Count=3 Interval=PT1M`，**只对非零退出码生效**；被 `Stop-Process -Force` 杀掉时任务态是 Ready/正常退出 → **不重启** | — |
| 会话 | `InteractiveToken` + 内置 Administrator SID `S-1-5-21-1468000522-1423940375-2654791832-500`；XML 未写 RunLevel（查询侧显示 Limited，非最高权限） | ADR-005：账户 SYSTEM 或用户显式声明 |
| 工作目录 | XML **无 `<WorkingDirectory>`** 元素（脚本自身全用 `__file__` 绝对路径，实测无害） | ADR-005：WorkingDirectory 必设 |
| 其它 | `MultipleInstancesPolicy=IgnoreNew`；`DisallowStartIfOnBatteries/StopIfGoingOnBatteries=false`；`UseUnifiedSchedulingEngine=true`；IdleSettings `PT10M/PT1H/StopOnIdleEnd=true/RestartOnIdle=false` | — |
| 后果 | **72h 硬超时到点被杀后，端口 11500 死到下次交互登录**（唯一触发器是 Logon） | — |

**当前落地状态**：`upgrade.ps1` 步骤 6 注册计划任务时**触发器仍写「登录时」**、设置沿用现有安装（`-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval 1min`），**尚未实现 ADR-005 的双触发器与取消 72h 限制** **[已验证：operations-scripts.md §2.2 步骤 6]**。

### 3.5 R5 auto_compact 链路零证据 —— **已升格**

| 项 | 内容 |
| --- | --- |
| 事实 | 部署 `logs/` 共 133 文件 / 683 KB（`service.log` 360,788 B + 132 个 `server-*.log`），**无 `compaction.jsonl` / `blocks_cache.json` / `summary_cache.jsonl` / `digest_cache.json` / `compact_archive.jsonl` / `recall_ledger.json`**；`compact_blocks` 连 `.pyc` 都没有 → 自 12-31 部署以来 **auto_compact 折叠链路一次都没实际跑过**，`trigger_ratio 0.9` 从未触达 |
| 影响 | V2.1 宣称继承的「压缩代理」在 V1 现网**从未端到端跑过**，回归时无基线数据可比 |
| 处置 | A3 §5「R5 升格」：**阶段 C 前必须先用 V1 基线制造一次真实压缩记录作为 G9 对照物**；回归计划里安排一次可控超窗对话实测，产出 `compaction.jsonl` 基线再谈重构 |
| 当前状态 | **未完成**（对照物尚未制造）**[未验证]** |

### 3.6 R6 卫生项

| 子项 | 事实 | 处置 |
| --- | --- | --- |
| `task.xml` 编码 | **UTF-16 LE（FF FE BOM）**，3,016 B —— read 工具按二进制拒绝，须 `Get-Content -Raw`（pwsh 自动转码） | 读取方式约定 |
| 行号口径 | pwsh `Get-Content` 数组索引与字节解码**相差约 18 行**（.NET 分行规则差异）；A2 报告采用 LF 字节解码行号，不采用 pwsh 行号 | diff/读取统一用 python 字节解码 |
| `cordis.patch.yml` | plugins-src（445 B，`a1125627…`）与仓库版（476 B，`e41fe9e0…`）**已分叉** | A3 §5 决策：**保留仓库占位版**，开源源码不携带本机路径（差异仅 skillDir） |
| 证据快照污染 | `v21-evidence/v1-deployed/` 混入 `__pycache__` 的 `.pyc` | 剔除 pyc |
| `install-watchdog-bom.ps1` | 只活在 plugins-src（6,082 B） | 已新增入仓（UTF-8 BOM，pwsh 5.1 中文注释兼容） |

**[已验证]**

---

## 4. 旧状态文件的只读导入

规范 §19：「旧状态文件先只读导入，由 V2 对应聚合写入者生成新快照；不得多个组件同时写旧文件。」

### 4.1 V1 旧状态文件与 V2 归属

| V1 旧文件 | 内容 | V2 对应聚合写入者 | 兼容投影 |
| --- | --- | --- | --- |
| `runtime/heartbeat.json` | V1 守夜人心跳（17 键） | **V2 无权威写入者**（展示状态） | `watchdog/compatibility/v1_state.py` 投影：V2 新状态聚合 → V1 **17 键**心跳 |
| `runtime/request.json` | V1 命令槽（`action` / `model_key` / `last_use`） | `control/commands.py`（持久化命令记录） | `v1_state.project_command_to_v1_request()` / `project_v1_request_to_command()` 双向投影 |
| `logs/compact_archive.jsonl` | V1 压缩归档（行式 JSONL） | `context/archive.py`（不可变归档对象 + SHA256） | `watchdog/scripts/import_legacy_context.py` 只读导入 |
| `logs/blocks_cache.json` | V1 折叠块缓存 | `context/blocks.py` | 同上（`--blocks` 可选参数） |

**[已验证]**：`watchdog/compatibility/v1_state.py` 的 `V1_HEARTBEAT_KEYS` 固定 17 键、顺序固定（`watchdog_pid, watchdog_alive, heartbeat_at, running, healthy, server_pid, model_id, model_key, internal_port, proxy_port, base_url, uptime_sec, idle_sec, idle_remaining_sec, idle_timeout_sec, auto_unload_on_idle, log_path`）；`V1_REQUEST_KEYS = ("action", "model_key", "last_use")`；`_START_COMMANDS = ("model.load","model.switch","server.start","server.restart")`、`_STOP_COMMANDS = ("model.unload","server.stop")`。

### 4.2 只读导入工具 `watchdog/scripts/import_legacy_context.py`

CLI 参数 **[已验证]**：

| 参数 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--archive` | **是** | — | V1 `compact_archive.jsonl`（**只读**） |
| `--blocks` | 否 | 无 | V1 `blocks_cache.json` |
| `--out` | **是** | — | V2 context root，产物写入 `<out>/archive/` |
| `--session-id` | 否 | `"legacy"` | 导入后的会话 id |
| `--dry-run` | 否 | 关 | 只报告不写 |
| `--limit` | 否 | 无 | 限制导入条数 |
| `--report` | 否 | 关 | 输出报告 |
| `--no-fsync` | 否 | 关 | 跳过 fsync |

核心函数：`import_legacy(*, archive_path, out_dir, blocks_path=None, session_id="legacy", dry_run=False, limit=None, fsync=True) -> Dict` **[已验证]**。

护栏与退出码 **[已验证]**：

| 规则 | 说明 |
| --- | --- |
| `ImportGuardError` | **输出目录不得落进 V1 数据目录内**（防止 V2 写入 V1 现场） |
| 退出码 1 | 仅 `write` / `verify` / `read` 阶段失败才返回 1；**坏行只记录，不中断** |
| 退出码 2 | `ImportGuardError` 或 `OSError` |

### 4.3 「不得多组件同写旧文件」的落实

| 约束 | 落实方式 |
| --- | --- |
| V1 `heartbeat.json` / `request.json` **不被 V2 直接写** | V2 只写自己的快照与命令记录；V1 兼容格式由 `compatibility/v1_state.py` **单向投影**产出（ADR-001：快照规则新增 `schema_version` / `revision` / `writer_instance_id` / `updated_at`，**不动旧键**） |
| 旧归档不被就地覆盖 | `import_legacy_context.py` 把 V1 归档行转成**新的不可变归档对象**（带 SHA256），写入 `runtime/context/archive/`；V1 原文件全程只读 |
| 升级脚本不就地续写 | `upgrade.ps1` 步骤 3 对旧残迹是「**先复制进备份目录，再重命名为 `disabled-` 前缀**」，不删除、不续写 |
| 隔离期不双写 | `upgrade.ps1` 步骤 5：`<SkillDir>\config.json` **已存在 ⇒ 不覆盖**（保留用户调参），只做「读时兼容」检查并报告未知字段与缺失段 |

**[已验证]**

---

## 5. 配置迁移（V1 → V2）

### 5.1 迁移规则

权威实现 `watchdog/infrastructure/config.py` 的 `migrate_v1_config(raw)`：详见 [配置 Schema §8](./CONFIGURATION.zh.md#8-v1--v2-迁移规则)。要点复述 **[已验证]**：

- 只增不改名不删；已存在的键**不覆盖**；
- 补入 7 个键：`schema_version=2`、`proxy.auto_compact.trigger_ratio=0.9`、`summary_gate_enabled=True`、`block_distill_enabled=True`、`cache_summaries=True`、**`strict_quality=True`**、**`fsync_mode="strict"`**；
- **保留全部未知字段并报告**；
- 入参不被就地修改；
- 变更报告：`补 %s：%r` / `未补 %s（父节点缺失）`。

### 5.2 危险默认变更的报告

`watchdog/compatibility/v1_config.py` 的 `DANGEROUS_RULES` 共 7 条 **[已验证]**：

| 键 | 变更方向 | 含义 |
| --- | --- | --- |
| `proxy.listen_host` | `_loopback_to_public` | 扩大网络暴露 |
| `proxy.auto_compact.enabled` | `_bool_off` | 自动压缩被关闭 |
| `proxy.auto_compact.summary_gate_enabled` | `_bool_off` | 质量门禁被关闭 |
| `proxy.auto_compact.strict_quality` | `_bool_off` | 严格质量模式被关闭 |
| `proxy.auto_compact.fsync_mode` | `_strict_to_loose` | 持久化强度下降 |
| `proxy.auto_compact.block_distill_enabled` | `_bool_off` | 块蒸馏被关闭 |
| `lifecycle.auto_unload_on_idle` | `_bool_off` | 行为变更 |

`is_dangerous_default_change(old, new) -> List[str]` 供升级流程逐项比对 **[已验证]**。

### 5.3 迁移后必须人工确认的两项

| 项 | 原因 | 状态 |
| --- | --- | --- |
| `proxy.listen_host` | V1 部署是 `0.0.0.0`（无鉴权暴露到局域网）；V2.1 目标是 `127.0.0.1` | ADR-010 要求「保留用户显式值 + 强制告警 + `exposure_ack` 二次确认，否则回退 127.0.0.1」；**`exposure_ack` 尚未实现** **[已验证]** |
| `peer_autostop.enabled` | llama 守夜人实体已死，模板仍是 `true` | A3 §5 定为「可选能力、默认关闭」迁移 **[已验证]** |

---

## 6. 升级流程与回滚

> 本节只给**流程与边界**；脚本参数、退出码、目录布局、已知限制的完整说明见 [运维脚本 §2–§8](./design/operations-scripts.md)。

### 6.1 升级脚本

`watchdog/scripts/upgrade.ps1` **[已验证]**：

| 步 | 动作 | 失败处置 |
| --- | --- | --- |
| 1 | **前置检查**：git 工作区状态（**载荷范围**有未提交改动 ⇒ 中止；其余脏文件只 WARN）、源文件齐全、Python 可用、`py_compile` 全量语法自检 | 退出码 2（**未做任何改动**） |
| 2 | **自动备份**（先备份再动任何东西）；`-BackupLabel` 可复用既有备份 | 退出码 2 |
| 3 | **隔离旧部署残迹**：`-OldResidueDir`（默认 `.dsh\skills\strata-local-autopilot`）的 `config.json` / `runtime/` / `logs/` / `scripts/` **先复制进备份目录，再重命名为 `disabled-` 前缀**，写 `residue-isolated.txt` | 失败 → 退出码 1 并自动回滚 |
| 4 | **部署新文件**：`scripts/*.py` → `<SkillDir>\scripts\`；`_local_guardrails/*.py` → `<SkillDir>\..\_local_guardrails\`（**必须同级**，这是 V1 硬布局契约） | 同上 |
| 5 | **配置迁移**：已有 `config.json` **不覆盖**，只做读时兼容检查并报告未知字段与缺失段；不存在则由 `config.example.json` 生成并替换 11 个占位符（`{{SKILL_DIR}} {{SERVER_PY}} {{SERVER_CWD}} {{STRATA_HOME}} {{STRATA_COMPONENTS_DIR}} {{MODEL_CONFIG}} {{TOKENIZER_DIR}} {{PYTHON_EXE}} {{DEFAULT_MODEL_KEY}} {{DEFAULT_MODEL_ALIAS}} {{PEER_SKILL_DIR}}`） | 同上 |
| 6 | **计划任务**：注册/更新 `StrataLocalWatchdog`，动作 `pythonw.exe` + `<SkillDir>\scripts\watchdog_service.py`，触发器「登录时」 | `-SkipTask` 可跳过 |
| 7 | **验证**：调用 `verify-deploy-parity.ps1`（仓库 ↔ 部署哈希对账） | **不一致 ⇒ 自动调用 `rollback.ps1`**，升级退出码 1 |
| 8 | **日志**：`<BackupRoot>\upgrade-<timestamp>.log`，每步带 `PASS/FAIL/SKIP` | — |

退出码 **[已验证]**：`0` 升级成功；`1` 升级失败（已自动回滚；若回滚也失败则需人工介入）；`2` 参数/前置检查失败（**未做任何改动**）；`3` 干跑完成（`-DryRun`）。

### 6.2 回滚脚本

`watchdog/scripts/rollback.ps1` **[已验证]**：执行顺序为「**先隔离 V2 数据（在还原文件之前）** → 还原 config/runtime/logs/archive/cache/state/scripts/guardrails → 还原计划任务定义（`Register-ScheduledTask -Xml`）→ 验证（哈希与 `SHA256SUMS.txt` 一致 + `py_compile` + 任务存在）→ 写 `rollback-report-<timestamp>.txt`」。

关键参数 **[已验证]**：

| 参数 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `-KeepV2Data` | string | `'true'` | 是否隔离保留 V2 新增数据（规范要求：回滚**不得删除** V2 历史归档/事务证据） |
| `-RemoveExtraFiles` | string | `'false'` | 是否把「备份集之外的多余文件」移入隔离区（默认只报告，不动文件） |

### 6.3 V1 ↔ V2.1 数据兼容边界

| 数据 | V1 是否可读 | 回滚时的处理 |
| --- | --- | --- |
| `config.json` | 可读 | 还原 |
| `runtime\heartbeat.json` / `runtime\request.json` | 可读 | 还原 |
| `logs\*`（除 V2 产物） | 可读 | 还原 |
| `_STATE\*` | 可读 | 还原 |
| `runtime\context\wal` | **不可读** | 隔离保存，不还原到 V1 位 |
| `runtime\context\archive` | **不可读** | 同上 |
| `runtime\context\manifests` | **不可读** | 同上 |
| `runtime\context\blocks` / `cache` / `recall` | **不可读** | 同上 |

边界说明原文 **[已验证]**：「V1 守夜人不认识 WAL / Manifest / Recall 数据结构，也不读 `runtime\context\` 下的任何文件；V2.1 的 context 引擎是唯一写入者。因此回滚到 V1 后这些数据对 V1 **不可见、不可读**，但已完整隔离保存到 `post_v2_data\<timestamp>\`（含 `COMPATIBILITY-NOTICE.txt`），重新升级到 V2.1 后可由 V2 的恢复流程（`recover()`）按 WAL + Manifest 证据重新接管。**该目录不得删除**——它承载 V2 的事务证据与历史归档。」

### 6.4 「回滚不得删除 V2 历史归档/事务证据」的落实

| 机制 | 实现 |
| --- | --- |
| 先复制后移除 | `rollback.ps1`：`Copy-Item` 到 `post_v2_data\<timestamp>\` **之后**才 `Remove-Item` 原目录，并写 `COMPATIBILITY-NOTICE.txt` |
| 多余文件只移动 | `-RemoveExtraFiles $true` ⇒ **移动**（非删除）到 `post_v2_data\extra_<timestamp>\`，证据保留；默认 `'false'` 只报告 |
| 备份集始终保留 | 回滚失败时备份目录仍保留，日志打印备份路径交人工介入 |
| 隔离区不得删除 | `post_v2_data` 承载事务证据与历史归档 |

**[已验证]**

### 6.5 已完成的沙箱演练（2027-01-02）

真实部署位 `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot` **全程未被触碰**；四个脚本 PSParser `errors=0`、文件头字节 `239,187,191`（= UTF-8 with BOM）**[已验证]**。

演练关键结论 **[已验证]**：

| 项 | 结果 |
| --- | --- |
| 回滚后基线比对 | `SAME=13 DIFF=0 MISSING=6 EXTRA=6`；MISSING 恰为被隔离的 `runtime\context\` 6 个 V2 文件（预期）；EXTRA 恰为升级新增的 6 个脚本（`compact_gate.py` / `compact_recall.py` / `import_legacy_context.py` / `gen_lifecycle_matrix.py` / `selftest_strata_blocks.py` / `selftest_strata_compact_sync.py`），全部被「多余文件」检测捕获且**未被删除** |
| 全链路复测 | backup exit 0（`20/20` 回读校验）→ dryrun exit 3 → upgrade exit 0 → parity exit 0（`13 项`一致）→ rollback exit 0（`文件还原完成：14 个`、`哈希校验通过：20/20`、`py_compile 通过（13 个文件）`、`回滚完成且验证通过`）；隔离区 `post_v2_data` 共 7 个文件（6 数据 + `COMPATIBILITY-NOTICE.txt`）**未被删除** |
| 演练中发现并修复的真实缺陷 | 回滚报告里多余文件的相对路径被切坏（`compact_gate.py` 显示成 `ct_gate.py`）——原实现按 SkillDir 长度硬截断，现按前缀分支处理并把非法分隔符换 `_` |

---

## 7. 删除旧兼容路径的前置条件

规范 §19 原文：**「只有在所有消费者迁移并通过回归后，才可提出删除旧兼容路径的 PR。」**

### 7.1 旧兼容路径清单

| 兼容面 | 实现 | 状态 |
| --- | --- | --- |
| V1 17 键心跳投影 | `watchdog/compatibility/v1_state.py` | 活跃 |
| V1 `request.json` ↔ 命令记录双向投影 | `watchdog/compatibility/v1_state.py` | 活跃 |
| V1 配置读 / V2 迁移 / 危险默认检测 | `watchdog/compatibility/v1_config.py` | 活跃 |
| 旧护栏目录 `_local_guardrails` 的路径解析与白名单导入 | `watchdog/compatibility/legacy_paths.py` | 活跃（**冻结面只读不写**） |
| `watchdog/_local_guardrails/` 5 个文件本身 | 冻结面 | **一个字节都不许改**（ADR-011；哈希闸 `watchdog/frozen_hashes.json`） |
| V1 `runtime/{heartbeat,request}.json` 协议 | 兼容投影输出 | 活跃 |

### 7.2 删除条件（全部满足才可提 PR）

| # | 条件 | 当前状态 |
| --- | --- | --- |
| 1 | 所有**消费者**（DSH 插件 `index.js` 4 工具 + 1 命令、CLI、llama 侧文档承诺）都迁移到 V2 新接口 | 插件工具名/参数/返回键**未改**（A3：冻结契约）**[未完成]** |
| 2 | **验收 G4 双项目全绿**（ADR-011 明写：「删除条件：验收 G4 双项目全绿后独立 PR 移除」） | G4 为「协议契约：插件、管理 API、配置/状态 Schema｜请求/响应/错误/版本兼容」；双项目已重定义为五项（§3.2）**[未完成]** |
| 3 | 冻结面哈希闸通过（`check_frozen_surface.py` exit 0） | **[已验证：exit 0]** |
| 4 | 独立 PR，**不合并 main** | 尚未提出 **[未完成]** |

> **重要**：即便满足上述条件，删除动作也只能**在独立 PR** 中进行，且不得在同一个 PR 里混做功能改动。

---

## 8. Git 与阶段约束（规范 §20）

| 约束 | 内容 | 当前状态 |
| --- | --- | --- |
| 开发分支 | `feature/strata-watchdog-v2.1`，**不得直接修改 main** | **[已验证：当前分支正确]** |
| 提交粒度 | 每个阶段形成独立、可审查的 Git 提交；CI 持续运行并修复 | 已有 `3b9fff5`（阶段 F Context Engine）、`e629a6b`（阶段 E Data Plane）、`690808c`（阶段 D GPU Coordinator）等 **[已验证]** |
| PR | 完成后创建 PR 并保持 open；未经用户明确授权不得合并 | 未创建 **[未完成]** |
| 工作区保护 | 不得覆盖用户未提交改动；发现工作区不干净先保护并报告 | `upgrade.ps1` 步骤 1 已实现「载荷范围脏 ⇒ 中止」；**当前工作区确有未提交改动**（`watchdog/context/*`、`watchdog/resources/gpu_coordinator.py`、`watchdog/tests/test_gpu_coordinator.py` 已修改；`watchdog/compatibility/`、`watchdog/infrastructure/`、`watchdog/intelligence/` 等未跟踪）**[已验证]** |
| 推送 | `git push` 在本机会失败（git 默认直连 github.com，间歇 12 s 超时；Clash 规则 `DOMAIN-SUFFIX,github.com,DIRECT` 使改 git 代理无效） | 本轮**未执行任何 git 写操作**（未 add / 未 commit / 未 push）**[已验证]** |

---

## 9. 未解决问题 / 待实机验证项

**未解决问题**

1. **R3 的四层护栏静默降级本身尚未修掉**：`compatibility/legacy_paths.py` 仍按「异常吞掉并原样放行」实现；A3 要求的是「V2.1 安装器应校验 guardrails 目录存在，而非 try/except 吞掉」，该校验尚未落地 **[已验证]**。
2. **计划任务定义未按 ADR-005 收紧**：`upgrade.ps1` 仍只注册「登录时」触发器、仍沿用 `RestartCount 3 / RestartInterval 1min`；BootTrigger 双触发、取消 `ExecutionTimeLimit=PT72H`、显式 `WorkingDirectory` 全部未实现 **[已验证]**。
3. **`exposure_ack` 字段未实现**：`proxy.listen_host` 目前只有告警，没有 ADR-010 要求的二次确认与回退 **[已验证]**。
4. **`peer_autostop.enabled` 仍为 `true`**，而 llama 对端实体已死（目录不存在）→ 互斥判定恒为「对面没在跑」；A3 要求按「默认关闭」迁移但模板未改 **[已验证]**。
5. **R5 的 V1 压缩对照物尚未制造**：线上 `logs/` 无任何 compaction 产物，压缩链路在 V1 现网从未端到端运行，G9 缺少对照基线 **[未验证]**。
6. **旧兼容路径的删除条件 1 未满足**：DSH 插件工具返回键仍是 V1 形态，消费者未迁移 **[未验证]**。
7. **`upgrade.ps1` 的 `-OldResidueDir` 默认值写死为 `.dsh` 路径**，在本机之外的机器上不适用，需要按环境参数化 **[已验证]**。
8. **配置迁移的双入口不一致**：`migrate_v1_config` 与 `v1_config.migrate_to_v2` 报告字段不同（后者多 `changed_keys` / `dangerous_default_changes`），升级脚本当前未调用后者做危险变更比对 **[已验证]**。

**待实机验证项**

1. 在**真实部署位**执行一次完整 `backup.ps1 → upgrade.ps1 → verify-deploy-parity.ps1 → rollback.ps1` 链路（此前只完成沙箱演练，真实部署位全程未触碰）**[需实机]**。
2. 真实部署位上 `config.json` 的「已存在 ⇒ 不覆盖」行为与未知字段报告 **[需实机]**。
3. 旧 `.dsh` 残迹的真实隔离（`disabled-` 前缀重命名 + `residue-isolated.txt`）**[需实机]**。
4. V1 `compact_archive.jsonl` / `blocks_cache.json` 的真实只读导入（`import_legacy_context.py --archive/--blocks/--out`）与导入后 `runtime/context/archive/` 的 checksum 校验 **[需实机]**。
5. 计划任务重启 / 注销重登 / 72h 到点三种场景下的启动与恢复 **[需实机]**。
6. 回滚到 V1 后，`post_v2_data\<timestamp>\` 隔离区的存在性验证与「重新升级后由 V2 `recover()` 按 WAL + Manifest 证据重新接管」**[需实机]**。
7. `watchdog/tests/test_legacy_import.py`（16 个用例）在真实旧数据样本上的覆盖缺口 **[需实机]**。
