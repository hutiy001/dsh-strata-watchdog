# Strata 守夜人（dsh-strata-watchdog）

在 DeepSeek Harness 里监管 STRATA 本地模型守夜人。本插件不托管任何进程——常驻的 `watchdog_service.py` 继续负责那件事。它与 llama 版在几个关键点上是反的，这些差异正是它必须做成独立插件的理由。

## 工具

| 工具 | 作用 |
| --- | --- |
| `strata_watchdog_status` | 读 `runtime/heartbeat.json`、`runtime/request.json` 与最近的 `logs/compaction.jsonl`：守夜人是否存活、STRATA 引擎是否在跑、实际模型与意图是否一致、空闲卸载倒计时、可用模型清单、压缩策略与最近压缩记录。可选 `probe_ready` 通过 `/v1/models` 确认真正就绪。 |
| `strata_watchdog_control` | `start` / `stop` / `ping`。`start` 只写意图——STRATA 的守夜循环自己会拉起引擎。最多等 90 秒（冷启动 58–62 秒），超时就报「仍在加载」，不会无限阻塞。 |
| `strata_watchdog_compaction` | `stats` 读 `proxy.auto_compact`；`set` 改 `enabled` / `trigger_ratio`。 |
| `strata_compact_session` | 用宿主压缩引擎折叠本对话较早的历史。 |

命令 `/strata` 打印一行摘要。

## 与 llama 版的关键差异

- **写意图就够，不用敲门。** STRATA 守夜循环两个分支都齐全：`action != "start"` 卸载，`action == "start"` 依次跑 `reap_orphans()` → 端口检查 → `wait_engines_gone(90)` → `launch()`。所以本插件不发敲门请求。
- **心跳结构不一样。** 没有 `verdict`、`health_state`、`self_heal_restarts`，另有 `model_id`。照抄 llama 版代码会静默报出一堆 `undefined`。
- **就绪判据既不是 `/health`，也不是 `status.value`。** STRATA 的 `/health` 在引擎没起时也回 200；而代理的 `/v1/models` 对**每一个**配置里的 id 都报 `status.value: "loaded"`——`merged_models()` 是故意合成的，好让 DSH 切模型前的探活不弹回。代理层唯一可信的是 `status.resident`（源码 `bool(names & active_names)`）。拿 `status.value` 判就绪会把没加载的引擎报成在线，随后每笔请求都以超时收场。
- **停止更慢。** 卸载要放掉约 40 GB 显存，所以停止窗口是 40 秒而不是 30 秒。
- **没有 `use` 子命令。** `strata_lifecycle.py` 只有 `stop`、`status`、`ping`。

## 为什么压缩触发线留在 0.90

实测：调到 0.25 时，一笔 90380 token 的请求压到 16052，但压缩本身耗 540.5 秒（两次 180 秒摘要超时退化成硬截断），主请求最终 900 秒失败。本机 prefill 只有 38–88 tok/s，「降低触发线省 prefill」方向是反的。`set` 允许改；默认值有实测依据。

## 安装

`plugin_manager` → `install_bundle` 传本目录绝对路径，或在图形界面里 Plugins → Add plugin。patch 只插入一行；`skillDir` 必须填你自己的守夜人安装目录，插件不再猜测机器相关路径。

仓库已包含完整可移植守夜人运行包 `watchdog/`：先按 `watchdog/README.md` 运行 `install-watchdog.ps1` 安装守夜人，再把同一个 `-SkillDir` 填进插件配置，否则插件会拒绝加载并提示缺少 `skillDir`。

## 前置条件

Windows + Python 3（仅标准库）+ 本机已有的 STRATA 安装。`install-watchdog.ps1` 会注册计划任务 `StrataLocalWatchdog`，引擎路径、模型路径、分词器目录全部由你的安装参数决定，仓库里没有硬编码机器路径。
