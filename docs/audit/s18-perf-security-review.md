# §18 性能与安全审查报告（真实模型窗口）

> STRATA Watchdog V2.1 重构 · 实机验收配套审查
> 审查窗口：2027-01-02 09:58 – 14:25（全部数据来自真实模型 qwen4-gsq-rco-uncensored-iq3xs 加载态，RTX 3080 10240 MiB）
> 环境：Windows 10 build 19045 / Administrator 交互会话 / V2 部署位 `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot`（commit 见 §19 台账）

## 1. 结论摘要

| 维度 | 结论 | 依据 |
| --- | --- | --- |
| 代理转发开销 | **可忽略**（TTFT p50 差 +23ms，SSE 间隔差 ~1ms） | §2.1 |
| 流式吞吐/稳定性 | 2937 chunks / 21.9s 无断流，间隔 p50=0.1ms p95=7.9ms | §2.2 |
| 并发 | 3–4 路并发全 200，wall 1.4–2.1s | §2.3 |
| 上下文压缩 | 3979→2363 tok 压缩耗时 4.67s，压缩后事实召回正确 | §2.4 |
| 生命周期 | 启动 36–148s；空闲卸载归还显存；崩溃恢复 106s | §2.5 |
| 安全面 | admin API 鉴权（无 token 401）、租约 fencing、进程隔离均实证通过 | §3 |

**总体：无阻塞性性能或安全问题。** 两项已记录的边界（见 §4）。

## 2. 性能实测

### 2.1 代理层开销（s18-perf-results.json，09:58）

| 指标 | 经 11500 代理 | 直连 11501 | 开销 |
| --- | --- | --- | --- |
| TTFT p50 | 0.117s | 0.094s | +23ms |
| TTFT p95 | 0.154s | 0.136s | +18ms |
| SSE 首 chunk | 0.056s | 0.039s | +17ms |
| SSE chunk 间隔 p50 | 9.7ms | 8.3ms | +1.4ms |

代理层的鉴权/脱敏/租约记账每请求成本在个位毫秒量级，相对推理延迟（百 ms 至秒级）可忽略。

### 2.2 长流式（s17-4-1-4-2-results.json T42a）

- 2937 chunks / 21.88s（finish=length），TTFT 0.021s；
- chunk 间隔 p50 = 0.0001s，p95 = 7.9ms——无周期性卡顿，代理不做缓冲聚合；
- 流中客户端 abort：0.28s 内关闭并清理，后续新请求 0.15s 正常（T42b）；
- EOS 正常关闭后无保护租约残留（T42c，lease RELEASED / upstream closed）。

### 2.3 并发（T41e / S1e）

- 3 路并发：wall 1.42s（单路 0.58–1.42s），全部 200；
- 4 路并发：wall 2.1s，全部 200；
- 引擎 `--parallel 1` 配置下代理并发排队正常，无错乱、无超时。

### 2.4 上下文压缩（s17-4-4-context-results.json，14:16，6/6 PASS）

- 触发线实测（trigger=0.1 强化窗口）：第 4 轮触发，响应头
  `x-context-compacted: blocks+block dropped=3 3979->2363 tokens in 4.67s`；
- 压缩耗时 4.67s 对应 ~1.6K token 折叠，发生在请求路径内但计入当轮时长（用户可感知一次性 +4.7s，之后每轮省 ~1.6K prefill）；
- 压缩产物落盘 51 文件（manifests 15 / archive 22 / wal 7 / cache 2）；
- 压缩后事实回忆（项目代号/数字）正确，下一轮 prompt 3827 < 触发前峰值 4854 tok。

### 2.5 生命周期与恢复

| 场景 | 实测 | 来源 |
| --- | --- | --- |
| 冷启动（模型加载） | 36–148s（多次：40/76/110/148s，磁盘缓存与前置检查差异） | 多脚本 |
| 停止（含引擎卸载） | 6–14s | s17-3-4 |
| 显存占用 | 加载态 9062–9375 MiB；卸载后回落 324–585 MiB（余量 ~250 MiB） | 多脚本 |
| 空闲卸载 | idle 满后 FSM 卸载，GPU 9062→553 MiB | §17.3.3 |
| 推理中空闲到期 | 29.2s 长流横跨 idle=40s 期限零中断（lease_hold 保护） | s17-4-3 A |
| 守夜人崩溃 | 引擎三进程存活、11501 保持、VRAM 不动；重启后 **0s 收养**（server_pid 不变） | s17-4-3 B |
| 引擎崩溃 | ready_ok 60s 不可达→安全停→自动重载，恢复 106s | s17-3-4 S4 |
| Supervisor 崩溃 | Job 连带收子进程零孤儿，恢复 106s | s17-3-4 S5 |
| 端口被占 | 3s 内 reap 占用者，36s 恢复 healthy | §17.5.2 |

## 3. 安全审查

### 3.1 管理面鉴权（§17.5.3，PASS）

- admin API 仅绑 127.0.0.1:11502；HMAC token + timing-safe 比较（admin_api.py）；
- 真机回环：带 token `/admin/v2/status` 200 全量快照（数据面真实、无 token 泄漏）；无 token → 401；
- 代理数据面 11500 的 OpenAI 兼容端点不暴露管理操作。

### 3.2 多实例互斥（§17.3.5，PASS）

- GPU 租约 fencing：过期租约 + 旧持有者进程复活 → **QUARANTINE 拒不放行**（fence.ctr 不动，杜绝双重授权）；持有者死后放行且 token 严格 +1（25→26）；
- 双守夜人互斥：strata 启动前主动驱逐仿真对端（同协议 stop，rc=0 验证）；对端按协议停 strata 亦双向成立（两次切换往返均干净）。

### 3.3 进程隔离与故障遏制

- 引擎进程树入 Windows Job Object（IsProcessInJob 逐进程实证）；Supervisor 被杀 → Job 连带收 strata* 全部子进程，零孤儿（§17.3.4 S5）；
- 容量保护：磁盘 reserve 触发冻结压缩与摘要缓存写，CAPACITY_CRITICAL 只告警一次，保护清单（wal/archive/manifests）豁免清理（§17.5.4，6/6）；
- 敏感信息：心跳/事件/审计文件无 token 字段泄漏（3.1 回环快照核对）。

## 4. 边界与遗留

| 项 | 状态 | 说明 |
| --- | --- | --- |
| §17.2.4 重启 Windows 后自启动/恢复 | 待用户窗口 | 需真实重启机器，验收台账标 NOT RUN |
| §17.2.2 全新机器依赖安装 | 不适用（无新机器） | 现机双路径（ASCII/含空格中文）安装均过 |
| 非回环来源访问 admin API | 未测（单机） | 绑定 127.0.0.1 天然拒绝外机；如需外机管理面须先过防火墙+token 双关 |
| 压缩一次性延迟 | +4.7s（触发轮） | 计入请求路径；大上下文场景可预期，huge_message 分块预算 300s |

## 5. 数据文件索引

| 文件 | 内容 |
| --- | --- |
| docs/audit/s18-perf-results.json | TTFT/SSE 代理 vs 直连对比 |
| docs/audit/s17-4-12-inference-results.json | 推理矩阵 8/8（文本/多轮/工具/长文/并发/SSE） |
| docs/audit/s17-4-1-4-2-results.json | 推理+SSE 9/9（含 abort 清理） |
| docs/audit/s17-4-3-idle-crash-results.json | 空闲/租约/守夜人崩溃收养 11/11 |
| docs/audit/s17-4-4-context-results.json | 上下文压缩 6/6 |
| docs/audit/s17-3-4-jobobject-tree-results.json | Job/进程树/崩溃恢复 |
| docs/audit/s17-3-5-peer-switch-results.json | 双向切换+fencing 5/5 |
| docs/audit/s17-5-4-capacity-protection-result.json | 容量保护 6/6 |
