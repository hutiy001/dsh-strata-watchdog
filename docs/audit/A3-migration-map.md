# A3 — V1 → V2.1 迁移映射草案（基于 A1 盘点；A2 漂移结论出来后修订）

基线：repo HEAD 2464dbf = upstream d4be6124。目标结构按规范 §15，落位 `watchdog/app/` 新包树。

## 1. 文件级映射

| V1 来源 | V2.1 目标模块 | 迁移方式 | 硬约束 |
| --- | --- | --- | --- |
| `watchdog/scripts/watchdog_service.py:37-72` 常量/路径/CHAT_PATHS | `app/infrastructure/paths.py` + `app/compatibility/v1_state.py` | 拆解；CHAT_PATHS 收敛为单一常量（现在 guardrails.py:53 / external_state.py:46 / watchdog_service.py:71 三份复制） | 路径派生保持 SKILL_DIR 语义（`__file__.parents[1]`）以兼容安装布局 |
| `watchdog_service.py:158-313` proc_alive/cpu_seconds/port_busy/kill_tree/engine_pids/port_owner/reap_orphans | `app/lifecycle/process.py` + `app/adapters/strata/process.py` | 重写为身份核验式 ProcessManager | ADR-005：禁按名宽泛杀；kill_tree 前先核验 PID+creation_time+exe 路径+命令行；引入 Job Object |
| `watchdog_service.py:319-343` current_cfg 热重载 | `app/infrastructure/config.py` ConfigManager | 重写：schema_version+校验后原子切换不可变快照 | 保留 mtime 热重载 ≤3s 行为；损坏不得静默放大暴露（ADR-010） |
| `watchdog_service.py:351-482` model_table/pick_model/active_key/effective_server/merged_models/ready_ok | `app/adapters/strata/status.py` + `app/resources/gpu_monitor.py` | 拆分 | merged_models 合成 11500 `/v1/models` 的 value/resident 口径（:444/:452）必须原样保留——插件 probeReady/llama 侧依赖 |
| `watchdog_service.py:491-557 + 2055-2108` llama 互斥+尾部 peers 补丁 | `app/resources/arbitration.py` + `app/compatibility/peer.py` | 结构化为 Coordinator 准入的对外兼容层；peers 列表语义保留 | 与 llama 守夜人的 heartbeat 读取/`llama_lifecycle.py stop` 调用协议不动（双项目回归） |
| `watchdog_service.py:563-769` build_cmd/fix_engine_paths/launch/shutdown/ensure_loaded | `app/lifecycle/supervisor.py`（Server FSM+Model FSM 驱动）+ `app/adapters/strata/api.py` | 重写为显式状态机+命令记录 | ADR-004/006：启动=持久化命令；超时≠停止；shutdown 完成判定五要素（进程/引擎/端口/租约/快照） |
| `watchdog_service.py:772-1602` token 估算+maybe_compact 两阶段 | `app/context/token.py`、`policy.py`、`summarizer.py`、`wal.py`、`archive.py`、`manifest.py`、`recall.py`、`quality.py` | 逐步迁移：先 facade 包一层 WAL/事务，再内化 | A1 红线③：H 注入字典字面量与源码串契约被两套自检锁死；fold(msgs,...,H) 调用形态保持；V2 新增强制 WAL+不可变归档+原子 Manifest（ADR-008） |
| `watchdog_service.py:1608-1888` ProxyHandler/HOP_HEADERS/_stream_body/_do_relay | `app/proxy/server.py`、`handler.py`、`streaming.py`、`security.py` | 迁移 | SSE read1(16384) 逐块透传+每块刷活动戳；OPTIONS 200；503/504 语义；X-Context-Compacted/X-External-State 头 |
| `watchdog_service.py:1894-2010` watchdog_loop/heartbeat 写出 | `app/lifecycle/supervisor.py` 主循环 + `app/control/operations.py` 状态投影 | 重写：空闲卸载必须查 Inference Lease+GPU 租约 | heartbeat.json 17 键兼容投影继续输出（ADR-001 快照规则：schema_version/revision/writer_instance_id/updated_at 新增，不动旧键） |
| `watchdog_service.py:2016-2050` main | `app/bootstrap.py` + `app/application.py` | 重写：启动=孤儿识别归属→未完成事务 reconcile→命令队列恢复→监听 | 计划任务仍跑 `scripts/watchdog_service.py` 入口（shim 转发到 app），不动安装布局 |
| `watchdog/_local_guardrails/`（4 文件，运行时共享） | **保持原位不动** + `app/intelligence/*` 经 facade 引用 | 不搬移、不改名（ADR-011 旧导入入口） | llama 守夜人 import 同一份；改坏=双项目事故。缺件 compact_gate/compact_recall 处置见风险 R2 |
| `watchdog/scripts/strata_tokenizer.py` | 原样保留（第三方 `regex` 依赖注明） | 不动 | tokenizer() 失败→粗估回退链保留 |
| `watchdog/scripts/strata_lifecycle.py` | 原样保留 + 增 `--json` 输出 | 兼容入口 | exit code 0/6/8/9 语义是 llama 侧契约 |
| `watchdog/scripts/selftest_strata_blocks.py`、`selftest_strata_compact_sync.py` | 保留为 V1 回归资产；V2 测试放 `watchdog/tests/` | 不动 | compact_sync 依赖部署 config.json 的问题在 V2 测试中用 fixture 消除 |
| `index.js`（DSH 插件面） | V2.1 不改工具名/参数/返回键；内部可升级为优先读新状态文件（revision 感知） | 冻结契约（G4 契约测试对象） | A1 §8 表是唯一接口清单 |
| `watchdog/config.example.json` | 派生 V2 模板（新增 schema_version、management token 路径、GPU group、WAL/归档容量参数），未知字段保留策略 | 迁移映射表进 docs/MIGRATION.zh.md | 现有键全部继续有效（只增不改不删） |
| `watchdog/install-watchdog.ps1` | 保留 + 新增 scripts/backup.ps1、upgrade.ps1、rollback.ps1（规范 §19） | 增补 | 部署布局不变：技能目录/scripts、runtime、logs、_STATE、同级 _local_guardrails |

## 2. 新增（V1 无对应物）

- `app/control/management_api.py`+`auth.py`：127.0.0.1 独立管理口（评估过 named pipe，结论以 A2 环境记录+实测为准），随机令牌、常量时间比较、体积上限、审计。
- `app/control/command_dispatcher.py`：命令记录 schema（规范 5.2 十字段）+ durable queue + 幂等。
- `app/resources/coordinator.py`+`lease.py`：机器级 GPU 租约（协调域：跨 llama/strata 两守夜人的固定共享目录路径，待 A2 定；fencing_token 单调）。
- `app/proxy/inference_lease.py`：请求级租约 + finally 释放 + 崩溃恢复宽限期。
- `app/infrastructure/event_log.py`（WAL/事件日志）与 `observability.py`（规范 §14 七类最低指标 + 日志轮转——V1 全仓无轮转）。

## 3. 回滚点清单（Phase A 退出条件之一）

- git：main@2464dbf + tag V1-BASELINE；开发只在 feature/strata-watchdog-v2.1。
- 线上证据快照：`v21-evidence/v1-deployed/`（A 副本全 scripts+config.json+task.xml+_local_guardrails）。
- 线上本体未动：`.workbuddy\skills\strata-local-autopilot\` 与计划任务 StrataLocalWatchdog、PID 10116 进程。
- 线上历史中间版本 .bak-20270101-before-codex-catalog(89.7KB)/-tool-trim(93KB) 保留原位，A2 正在 diff 语义化。

## 4. 初始风险清单（待 A2 补充漂移风险后合并为正式风险登记册）

- R1 漂移：线上 A ≠ 仓库 B ≠ .dsh C 三份 watchdog_service.py；B 落后于生产（缺 codex catalog、tool trim 两个能力）。风险：以 B 为基线开发会删掉线上能力。处置：功能基线=A；把 A 的两个新能力先语义化 diff 并提交进 feature 分支作为 V1 权威基线。
- R2 缺件：compact_gate.py / compact_recall.py 不在仓库（compact_blocks.py:249/:356 引用、compact_archive.py:12 宣称）——独立安装静默降级，人工召回无载体。处置：V2.1 补齐或显式关闭并报告（先查 A2 确认 llama 侧/部署目录是否实际存在这两个文件）。
- R3 安全：proxy.listen_host 默认 0.0.0.0（watchdog_service.py:2025）违反规范 §12 默认回环要求；改默认值属行为变更，需迁移说明+配置保留策略。
- R4 无轮转：service.log/compaction.jsonl/summary_cache.jsonl/compact_archive.jsonl 无界增长（V1 全仓无轮转逻辑）。
- R5 自检锁死实现细节（H 字典字面量、双语义截断、源码串断言）：重构窗口窄，V2 需先复制绿测基线再动刀。
- R6 startup_timeout_sec 硬索引 KeyError（:1750）与 ready_path/think_off_on_hit 死键。
- R7 停止口径分叉：插件 40s vs CLI 150s。
- R8 github.com git 直连时断时续：推送需 `-c http.proxy=http://127.0.0.1:7897`（已验证可用，凭据在 manager，不改全局配置）。

## 5. 阶段 A 结论（2027-01-01 收口，含 A2 合并）

- **R1 已处置**：线上 7 hunks（codex models catalog + app-tool trimming）已按 BK1→BK2→A 链条以两笔提交回写仓库，`watchdog/scripts/watchdog_service.py` 与线上 A 逐字节一致（SHA A8753BC7…）；伴生两键（hotload `/v1/responses`、`proxy.codex_trim_app_tools={enabled:true,prefixes:[mcp__codex_apps__]}`）已入 config.example.json。V1 权威基线 = 线上 A = 仓库 HEAD（feature/strata-watchdog-v2.1）。
- **R2 修订**：llama 守夜人已无被测实体（.dsh\skills\llama-local-autopilot 仅剩 SKILL.md，无任务/端口/脚本）。双项目回归重定义为：`selftest.mjs + index.js`、`selftest_strata_blocks.py`、`selftest_strata_compact_sync.py`、`_local_guardrails` 四文件、新增**仓库↔部署哈希对账闸**（阶段 G）。peer_autostop llama 分支按「可选能力、默认关闭」迁移。
- **cordis.patch.yml 决策**：plugins-src 与仓库版仅差 skillDir（机器路径 vs 占位符）——保留仓库占位版，开源源码不携带本机路径。
- **_local_guardrails 已验证对齐**：仓库↔线上 4 文件 SHA 全同；C（.dsh 旧位）文本≡B 仅 CRLF 差异，列为 R9「带毒旧位可复活」——阶段 A-E 退出条件 = 线上与归档目录同时命中当前哈希。
- **R5 升格**：线上 logs 无任何 compaction 产物 → V1 auto_compact(0.9) 从未端到端运行；阶段 C 前必须先用 V1 基线制造一次真实压缩记录作为 G9 对照物。
- **R4 补充**：计划任务仅 LogonTrigger、ExecutionTimeLimit PT72H（超时强杀不自愈）、RestartOnFailure 3×PT1M；代理 0.0.0.0 无鉴权。V2.1 绑系统服务账户 + 回环 + 管理令牌。
- 新增入仓：`install-watchdog-bom.ps1`（UTF-8 BOM 安装器，pwsh 5.1 中文注释兼容）。
- **目标漂移声明（规范 §2）**：目标未变更——仍以 V2.1 架构文档完成重构并保持 V1 能力；已确认变更仅两处：基线从仓库 B 改为线上 A（回写完成）、双项目回归对象重定义（llama 实体已死）。
