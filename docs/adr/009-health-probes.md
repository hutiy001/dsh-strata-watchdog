# ADR-009 健康探测：分层、限频、非干扰

- 状态：已采纳
- 日期：2027-01-01
- 关联：规范 §11；ADR-004、ADR-007

## 问题背景

V1 健康逻辑混杂：插件 `/v1/models` 探活会经守夜人转真请求、且 `wake_on_models_probe=true` 让"查模型列表"直接触发唤醒加载（线上 A 探针分支）——探测本身能维持模型活跃、干扰空闲卸载计时，正违反 §11。

## 决策

1. 六层探测面照规范 §11 表落地，每层独立判定、独立频率、独立日志桶，禁止跨层推断：
   | 层 | 手段 | 频率 | 超时 |
   | --- | --- | --- | --- |
   | Supervisor | 进程心跳文件 mtime | 读方自判 | >3×service_loop=9s 判 DEAD |
   | Server | GET `/health`（不存在则 TCP connect 11501） | 10s | 2s |
   | Residency | GET `/v1/models` 取 `status.resident`+身份匹配 | 10s（加载期 2s 快轮询） | 5s |
   | Readiness | 受控 1-token completion 探针 | 仅显式命令或 INFERENCE_READY 复检；限频 ≥60s | 30s |
   | Proxy | 自身 handler 统计（无外部探测） | — | — |
   | Resource | nvidia-smi + 租约文件 | 30s | 5s |
2. **探测与用户流量彻底分桶**（§11/§9 联动）：全部探测请求带 `source_class=probe|health`，绝不刷新 `last_activity`、不参与用户活动租约、计入独立指标；连续失败阈值 N=3 才升级状态，瞬时失败标 `DEGRADED`（§11"先 DEGRADED 再复核"），恢复风暴用指数退避（10→20→40→…≤300s）。
3. 探测不触发加载：`wake_on_models_probe` 语义迁移为**仅兼容层生效**——旧插件读 `/v1/models` 时经 `compatibility/` 查投影快照（resident 合成逻辑保留，"不退回" 判据即 §11 分层结果）；管理 API `/v1/models?client_version=` 探针按 A2 语义保留。
4. Residency 判定铁律不变：`status.resident` 缺失/身份不符 → UNKNOWN（§7.2/ADR-004），绝不按 value/端口/200 猜。
5. 分层输出与原始状态、连续失败计数、原因码进 `infrastructure/observability.py` 指标桶（§11 末条 + §14 表），互相隔离。

## 考虑过的替代方案

- 统一探针端点 + 单一全局周期：无法表达分层判定，且 readiness 探针的 GPU 开销会污染 residency 层，否。
- 事件推送代替轮询：STRATA 无变更推送，客户端连接状态不可靠，轮询分层 + 变化即记录，更简单可靠，维持。

## 取舍与副作用

- 加载窗口 2s 快轮询：可接受（模型加载本身 >60s，请求轻）。
- 分层探测增加日志量：有界轮转 + 按类过滤（ADR-010）。

## 验证方法

G3/G8：注入"加载期探测不触发二次加载"；§17.4 空闲卸载测试中注入高频探测，证明不延长 idle 计时、不阻止卸载；探测失败风暴退避序列断言。

## 重新评估条件

STRATA 提供就绪事件/长轮询接口时，快轮询改事件驱动；本机 GPU 监控开销显著时调频。
