# §19 最终报告 — STRATA Watchdog V2.1 重构实施

> 依据：《DSH_STRATA_Watchdog_V2.1_Final_Architecture_Baseline_实施与实机验收规范》
> 分支：`feature/strata-watchdog-v2.1`（基线 V1 commit `fb7fbef` → 实施末 commit 见下）
> 报告日期：2027-01-02 · 实施与验收均在真机完成（Windows 10 / RTX 3080 / STRATA qwen4-gsq-rco-uncensored-iq3xs）

## 1. 交付概览

| 交付物 | 状态 |
| --- | --- |
| V2.1 重构代码（watchdog 包重构 + 容量保护 + 崩溃快速恢复 + 双守夜人互斥） | ✅ 已实施并部署 |
| §17 实机验收台账（acceptance-s17-ledger.md，逐项证据） | ✅ 23 项 PASS / 2 项边界（见 §4） |
| §18 性能与安全审查报告（真实模型窗口实测） | ✅ s18-perf-security-review.md |
| 全部验收脚本与结果 JSON（docs/audit/，可复跑） | ✅ 12 组脚本 + 结果 |
| 部署位升级链（upgrade.ps1 + 哈希对账 + 回滚备份） | ✅ 多轮实测 |

## 2. 实施要点（V1 → V2.1）

1. **包结构重构**：`watchdog.app.bootstrap` 统一入口（事件日志 → 容量监视 → 上下文服务 → 代理/runner 装配），配置 `_KNOWN_SCHEMA` 白名单 + 坏配置快速失败。
2. **容量保护链**（§14/ADR-010，commit 2ccd480）：CapacityMonitor 磁盘 reserve → 冻结压缩/摘要缓存双闸门，CAPACITY_CRITICAL/RECOVERED 事件只发一次，保护清单豁免 wal/archive/manifests。
3. **引擎崩溃快速恢复**（commit 3266e7b）：`lifecycle.engine_crash_reload_sec`（默认 60s）——曾就绪引擎 ready_ok 连续不可达→安全停→自动重载；真机恢复 106s（原为最长 idle_timeout 300s 兜底）。
4. **租约语义贯通**：推理租约挡空闲卸载（lease_hold）、fencing token 严格递增、旧持有者复活 QUARANTINE 不双重授权、Coordinator 不可用拒新启动。
5. **双守夜人互斥**（peer_autostop）：启动前驱逐对端（同协议 lifecycle 脚本，rc=0 + 心跳复核），双向往返实测干净。
6. **代理数据面**：SSE 透传（间隔 p50 0.1ms）、abort 清理与 unknown 租约保护、admin API（127.0.0.1 绑定 + HMAC timing-safe token）。
7. **上下文压缩**（proxy.auto_compact）：块级折叠 + 巨型消息分块摘要 + 摘要缓存，事务产物 manifest/archive/wal/cache 落盘可恢复（§17.4.5 故障注入 PASS）。

## 3. 验收结果汇总（§17 台账，2027-01-02 实机）

| 组 | 结果 |
| --- | --- |
| 17.2 安装/自启动/迁移 | 2.1✅ 2.2部分* 2.3✅ 2.4✅（重启实测+发现并修复任务旧 python 路径缺陷）2.5✅ |
| 17.3 引擎生命周期 | 3.1✅ 3.2✅ 3.3✅ 3.4✅ 3.5✅ 3.6✅ |
| 17.4 推理/流式/压缩 | 4.1✅ 4.2✅ 4.3✅ 4.4✅ 4.5✅ |
| 17.5 故障注入/安全/容量 | 5.1✅ 5.2部分* 5.2a✅ 5.3✅ 5.4✅ 5.5 持续 |

\* 部分项余量为环境性（见 §4）。全部证据逐项记录在 [acceptance-s17-ledger.md](acceptance-s17-ledger.md)。

性能与安全结论（详见 [s18-perf-security-review.md](s18-perf-security-review.md)）：代理开销 TTFT +23ms（p50）、2937-chunk 长流无卡顿、并发 3–4 路、压缩 4.67s/1.6K tok、崩溃恢复 106s、鉴权/fencing/Job 隔离全实证——**无阻塞性问题**。

## 4. 边界与遗留

> 2027-01-02 14:49 更新：§17.2.4 重启验证已完成（23 项 PASS → 含 2.4），期间发现并修复计划任务指向 V1 旧 python 路径的部署缺陷（Register-ScheduledTask 重建，basalt pythonw）。原遗留表中 2.4 一行撤销。

| 项 | 状态 | 条件 |
| --- | --- | --- |
| （§17.2.4 已于 2027-01-02 14:49 实测收口：重启触发任务→发现旧 python 路径缺陷→Register-ScheduledTask 重建→恢复环 50.1s/15s 全过，详见台账 2.4） |
| §17.2.2 全新机器依赖安装 | 不适用 | 无新机器；现机含空格中文路径安装已过 |
| 模型加载失败/权限不足真机注入 | 仿真覆盖 | 破坏真实模型文件风险大，test 层已覆盖 |
| 非回环来源访问 admin API | 未测 | 单机无外网来源；127.0.0.1 绑定天然隔离 |
| §17.3.5 对端守夜人 | 同协议仿真件 | 真实 llama 守夜人技能已从本机卸载 |

## 5. 关键 commit 索引

| commit | 内容 |
| --- | --- |
| 2ccd480 | §14/ADR-010 容量保护链接线（EventLog+CapacityMonitor+双闸门） |
| 3266e7b | 引擎崩溃快速恢复 engine_crash_reload_sec |
| a1a77b1 | §17.4.4 上下文压缩验收 6/6 |
| 5ee0058 | §17.3.5 双向切换+fencing、§17.3.6 Coordinator 不可用、§17.2.3 计划任务 |
| a60f0ef / 8b5d789 | 台账收口 5.2a / 3.3 |
| fd3ccb7 | §18 性能与安全审查报告 |
| （合计 46 commits，基线 fb7fbef） | |

## 6. 部署形态（运行时现状）

- 部署位：`C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot`（仓库↔部署哈希对账 0 差异，upgrade.ps1 一键升级+回滚备份）。
- 计划任务：`StrataLocalWatchdog`（Administrator / InteractiveToken / pythonw watchdog_service.py）。
- 端口：11500 代理 / 11501 引擎 / 11502 admin（仅回环）。
- 回归基线：**399 tests OK**（unittest，F:\AI\basalt\python312\python.exe）。

## 7. 验收规则符合性声明

按 G10：未执行项未标 PASS（2.4 标 NOT RUN 并写明条件）；仿真结果与真机结果在台账中分开标注，未混用；全部结论可由 docs/audit/ 结果 JSON 复现。
