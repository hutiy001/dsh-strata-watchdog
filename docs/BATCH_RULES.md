# STRATA 本地模型「小量多批次」执行规范

2027-01-02 用户要求：把任务拆小、小量多批次进行；`maxTokens` 设 32768；目标稳定连续运行不崩溃。

## DSH 侧必要配置

在 profile 的 `cordis.patch.yml` 中把 `strata-local` 模型的 `maxTokens` 从 `8192` 提到 `32768`：

```yaml
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      strata-local:
        models:
          - id: qwen4-gsq-rco-uncensored-iq3xs
            contextWindow: 131072
            maxTokens: 32768
```

## 为什么必须分批

- 本机 `qwen4-gsq-rco-uncensored-iq3xs`：ctx 131072，输出上限 32768，解码约 105 tok/s。
- 守夜人 `auto_compact.trigger_ratio=0.90`，`reserve=max(2048, max_tokens)`。当 `max_tokens=32768` 时，压缩触发线 = `(131072-32768)×0.90 ≈ 88473` tokens。
- 超出触发线会启动块折叠/自调摘要（历史上单次压缩 50–124s），叠加冷启动与长 prefill 是「请求失败重试 / 已达单次输出上限」的主要来源。
- **不要**为了少触发压缩而降低 `trigger_ratio`：本机实测 0.25 曾导致压缩 540s 超时、主请求 900s 失败；默认 0.90 有实测依据。

## 每批硬预算

| 项目 | 建议上限 | 说明 |
| --- | --- | --- |
| 单批上下文（surfaceTokens） | ≤ 40K | 远低于 88.5K 压缩线，留足工具 schema 与回复空间 |
| 单批文件/子步骤 | ≤ 3–5 个文件，或 1 个独立子目标 | 禁止「全仓复审 / 一次性安装+E2E+修 CI」这类巨型批次 |
| 单批输出 | ≤ 4K–6K tokens | 远低于 32768，避免长工具调用参数被截断 |
| 单批墙钟时间 | ≤ 3–5 分钟 | 长于此时长就拆下一批，别让客户端进入重试窗口 |

## 执行方式

1. **先建 Timeline 树**：把大目标拆成可独立验收的叶子（每叶对应 1 批），按依赖顺序串行推进。
2. **每批闭环**：读少量文件 → 做一处改动 → 立刻落盘/验证 → 记录结果与下一步；不要把多批改动攒在上下文里一次输出。
3. **批间交接**：下一批用简短「继续」或新开会话；让宿主压缩/块折叠处理历史，不要在单批里塞满几十万 token。
4. **空闲卸载与首请求加载门**：守夜人保留默认 `auto_unload_on_idle=true` / `idle_timeout_sec=300`（连续小批次期间一直是 strata 在工作，批间不会停顿 300 秒；真正空闲 5 分钟后还显存给 ComfyUI 等）。冷启动不需要手工预热：`watchdog/lifecycle/runner.py:847-868` 的 `proxy_gate` 在数据面首请求时同步 `load()` 并等待引擎真正 `loaded`（上限 `proxy_load_deadline_sec=300`）后才转发；实测卸载后直接发请求耗时 34s 返回 200，无 502 重试。若中途要主动让出 GPU，可手动 `strata_watchdog_control(stop)`。
5. **重任务仍走在线模型**：全仓重构、真实安装 E2E、大规模并行检索等超过上述预算的任务，优先用在线模型，本地 strata 只承接小批量连续作业。

## 守夜人 v2 启动失败排查（2027-01-02 实测）

- 当前运行的是 v2 守夜人 `watchdog/lifecycle/runner.py`（`heartbeat.json` 的 `watchdog_version: "v2"`），不是旧 `scripts/watchdog_service.py`；旧 `logs/service.log` 不再更新，v2 的 `_note` 只 `print` 到 pythonw（无控制台），故启动失败原因不会写进日志。
- 现象：`logs/server-<ts>.log` 每轮瞬间生成空文件、`strata_watchdog_control(start)` 报「守夜循环尚未拉起引擎」。
- 真因在 `runtime/gpu/audit-gpu-group-0.jsonl.json`：`"event": "acquire_denied", "reason": "INSUFFICIENT_VRAM", "free_mib": 9491, "needed_mib": 9556`。`runner.py:647-669` 拉起进程后立刻向 GPU 协调器申请租约，被拒即 `kill_tree`，所以日志空白、进程秒退。
- 口径：`needed = vram_peak_mib + gpu_peak_reserve_mib(默认 256)`；RTX 3080 10GB 桌面占用约 600 MiB，可用约 9458 MiB，`9300+256=9556` 永远不够。已将 `config.example.json` 模型块与 server 块的 `vram_peak_mib` 由 `9300` 调为 `8900`（`8900+256=9156`）；引擎自身另有 `--vram-reserve-mib 512` 与 `--expert-cache auto` 控峰值，实测可正常驻留（GPU 占用约 9320 MiB）。
- 排查口诀：先看 `runtime/gpu/audit-gpu-group-0.jsonl.json` 与 `nvidia-smi`，再看 `strata_watchdog_status`，不要只看旧 `service.log`。

## 验收信号

- `strata_watchdog_status`：`watchdog.alive=true`、`server.running=true`、`idle_timeout_sec=300`、`intent.action` 与加载模型一致；`/v1/models` 的 `status.value == "loaded"`。
- `runtime/gpu/audit-gpu-group-0.jsonl.json` 最新事件为 `"event": "granted"`，无连续 `acquire_denied`。
- 冷启动回归测试：`strata_watchdog_control(stop)` → 直接 `POST /v1/chat/completions`（`max_tokens=32768`）应等待约 30–60s 后返回 `finish=stop` 而非 502/5 次重试。
- 会话里不再出现「请求失败，正在重试 (1/5)…」和「已达单次输出上限」。
- `tokenUsage.last.buckets.outputTokens < 32768`、`contextPressure.surfaceTokens < 88473`。

## 长上下文回归结果（2027-01-02）

- 英文多轮长任务：62 轮、750,581 字节、`approx_tokens=209727`（真实校准约 142,453 tokens），HTTP 200 / 131.0s，回答正确、`finish=stop`、`prompt_tokens=17644`，WAL 两笔事务 `COMMITTED`、`degraded:false`。
- 中文多轮长任务：51 轮、241,662 中文字符、726,607 字节，`watchdog_approx=116048`（>88473 触发线，实际约 139,900 tokens >128K），HTTP 200 / 102.3s，回答正确、`finish=stop`、`prompt_tokens=24933`，块折叠 `COMMITTED`。
- 对照：77K 中文未触发压缩，57.4s、77231 prompt_tokens、正确返回。
