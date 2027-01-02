# ADR-007 推理保护：Inference Lease 与自动卸载防御

- 状态：已采纳
- 日期：2027-01-01
- 关联：规范 §9；ADR-003、ADR-004

## 问题背景

V1 空闲卸载判据是"最后 relay 时间 + idle_timeout"，SSE 中 `_stream_body` 每块刷 LAST_RELAY（线上 A :1826-1860），但**长思考停顿 >5min 会误判空闲**；守夜人重启后 LAST_RELAY 清零，在途请求变"从未活跃"；探测请求（`wake_on_models_probe`）与用户请求混在同一活动时间线。规范 §9 要求租约化。

## 决策

1. `proxy/inference_lease.py`：请求进入代理即登记租约 `{request_id, model_instance, started_at, last_activity, client_state, upstream_state, lease_id}`，路径完成/失败/断开在 `finally` 释放（流式路径包 generator close）。
2. **SSE 空窗不等于空闲**：租约有效期 = `max(last_activity + chunk_idle_timeout, started_at + max_request_sec)` 双上限（默认 300s / 3600s，可配）；存在任一有效租约时，idle-unload 与 model.switch 命令直接拒绝（返回 `BUSY`，附租约摘要）。
3. 租约落盘 `runtime/leases/{lease_id}.json`（原子替换），**守夜人重启后从磁盘恢复租约集合**并进入保守宽限期：逐条查 STRATA 上游 `/v1/models` + 连接状态判定 upstream 是否仍在推理；STRATA 无查询/取消接口时按 `recovery_grace_sec`（默认 600s）保持保护，**禁止凭内存计数归零即卸载**。
4. 客户端断开 → 关闭上游连接；无法确认上游停止时维持保护至超时（§9）。
5. **探测流量单独计量**（§9/§11）：`source_class ∈ {user, probe, health}` 进租约记录；probe/health 不刷新用户 `last_activity`、不计入卸载保护、独立指标桶。
6. 泄漏清理：超 `max_request_sec` 的租约标 `STALE` 并强制走核查流程释放，事件入审计。

## 考虑过的替代方案

- 仅内存计数：重启丢失保护，正是 V1 缺陷，否。
- 把租约并入 GPU 租约文件（ADR-003）：两聚合生命周期不同（请求级 vs 模型级），耦合后卸载语义混乱，否。

## 取舍与副作用

- 每请求 2 次文件操作（登记/释放），SSD 上亚毫秒级，且只在租约建立/终结时发生，不在 chunk 路径。
- 宽限期让"重启后立即卸载"变慢（最长 +600s），安全优先。

## 验证方法

G7 + §16.1 注入：SSE 中途 kill 守夜人 → 重启后租约恢复且期间卸载被拒；客户端断开 → 上游连接关闭；>5min 无 chunk 停顿不误判；probe 流量不延长保护。

## 重新评估条件

STRATA 提供请求取消/在途查询 API 时，恢复期从"保守宽限"升级"主动核查取消"。
