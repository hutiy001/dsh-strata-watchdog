# Control Plane 协议设计定稿（阶段 B）

- 状态：定稿（与 `watchdog/control/commands.py` 参考实现同步）
- 日期：2027-01-01
- 依据：规范 §5 / §7 / §10；ADR-002、ADR-006、ADR-010

## 1. 平面边界

| 平面 | 监听 | 认证 | 允许语义 |
|---|---|---|---|
| Data Plane | `127.0.0.1:11500`（迁移自 V1 `0.0.0.0:11500`） | API Key（沿用 V1） | 推理转发 `/v1/*`、`/v1/responses`、`/v1/models`（只读）、SSE |
| Control Plane | `127.0.0.1:11502` | `runtime/admin.token`（64 hex 随机，`Authorization: Bearer`，常量时间比较） | 启停、切换、取消、状态查询、配置、审计 |

硬性边界：

- 推理请求不得触发任何进程/配置管理操作（规范 §12）。`/v1/models` 在 V1 的副作用（触发挥发/加载）迁到 Control Plane 的显式命令。
- 管理面独立线程 + 独立请求体上限（1 MiB）+ 来源仅回环（非回环 403）；Unsafe 写入类操作全量审计。
- 数据平面读取生命周期/租约状态走进程内受控接口（模块函数读不可变快照），禁止同步调用 Management API。

## 2. Management API 路由表

统一前缀 `/admin/v2`，响应 JSON `{schema_version: 2, ...}`；错误 `{code, message, request_id}`。

| 方法 | 路径 | 语义 | 幂等 |
|---|---|---|---|
| POST | `/admin/v2/commands` | 提交命令（body=命令请求：command/target/idempotency_key/deadline_ms 等） | 按 `idempotency_key` 60s 去重，重复提交返回同一 `request_id` |
| GET | `/admin/v2/commands/{request_id}` | 查询命令状态与 result/error | 只读 |
| GET | `/admin/v2/commands?domain=...&status=...` | 列表/审计 | 只读 |
| POST | `/admin/v2/commands/{request_id}/cancel` | 三态取消（queued→cancelled；running→cancel_requested；terminal→幂等返回） | 幂等 |
| GET | `/admin/v2/status` | 聚合只读快照（含 schema_version/revision/writer_instance_id/updated_at） | 只读 |
| GET | `/admin/v2/health` | 六层健康模型（§11） | 只读 |
| GET | `/admin/v2/leases` | GPU 租约 / 推理租约视图（只读） | 只读 |
| POST | `/admin/v2/leases/{group}/release` | 显式释放（需 fencing_token 匹配） | 幂等 |
| PUT | `/admin/v2/config` | 配置变更（CAS：If-Match revision） | 冲突 409 |
| POST | `/admin/v2/reconcile` | 触发恢复核对（人工/运维） | 幂等 |

命令动词命名空间（`command` 字段）：`server.start|stop|restart|status`、`model.load|unload|switch|cancel`、`inference.cancel`、`config.reload|update`、`lease.acquire|renew|release`、`recovery.reconcile`。

`target`：`default`（别名模型）、显式模型 key、`gpu-group-0` 等。资源域 = `command` 首段 + `target`（如 `model:default`），同域严格串行。

## 3. 命令记录持久化

- 路径：`runtime/commands/{sequence:08d}-{request_id}.json`，单文件单记录，临时文件 + `fsync` + `os.replace` 原子落地。
- `request_id` 是唯一真相；`sequence` 仅排序提示（崩溃撞号由 `request_id` 消歧）。
- `operation_id` 标识真实执行；重试复用同一 `operation_id` 或显式新建，不会二义。
- `runtime/request.json` 保留为 V1 兼容投影（旧插件/旧 CLI 只读消费），不再作为权威队列。

## 4. 状态机（命令级）

```
ACCEPTED ──▶ RUNNING ──▶ COMPLETED | FAILED | CANCELLED
   │            │
   └─▶ CANCELLED└─▶ UNKNOWN_NEEDS_RECONCILIATION ──▶（核对后）ACCEPTED/RUNNING/终态
```

- 终态不可倒退（`_ALLOWED_TRANSITIONS` 断言，违者 `BAD_TRANSITION`）。
- `history[]` 记录每次迁移的 `status/at/by`，`revision` 单调自增，`writer_instance_id` 标记写者实例。
- **重启恢复**：启动即 `recover()`，所有 `RUNNING → UNKNOWN_NEEDS_RECONCILIATION`，禁止自动重发 start；恢复器按资源域核对现场（进程/端口/模型身份）后 `reconcile()` 落定。
- **取消三态**：`cancelled_queued`（仅 ACCEPTED）/ `cancel_requested`（RUNNING 置 `cancel_requested=true`，状态不变）/ `cancel_confirmed`（执行器确认底层停止后 `confirm_cancel()` 才落 CANCELLED）。取消请求 ≠ 已停止。
- **超时 ≠ 停止**：`deadline_at` 只表示调用方等待上限；超时后客户端必须先 GET 原 `request_id`，禁止盲目重发 `model.load`。
- **Backpressure**：`queue_max_pending`（默认 32）超限返回 `QUEUE_FULL`。
- **合并**：未开始的 ACCEPTED 同域可覆盖命令允许被 `supersede(old, new)`：旧命令落 CANCELLED 并保留 `superseded_by=new.request_id` 审计；已 RUNNING 的不可合并。

## 5. 错误码表

| code | HTTP | 含义 |
|---|---|---|
| BAD_REQUEST | 400 | 字段缺失/类型错 |
| UNAUTHORIZED | 401 | 令牌缺失或错误 |
| FORBIDDEN | 403 | 非回环来源 / 权限不足 |
| NOT_FOUND | 404 | request_id 不存在 |
| BAD_TRANSITION | 409 | 非法状态迁移 |
| BAD_STATE | 409 | 当前状态不允许该动作（如对非 RUNNING 调 confirm_cancel） |
| DOMAIN_BUSY | 409 | 同域已有 RUNNING |
| REVISION_CONFLICT | 409 | 配置 CAS 冲突 |
| NOT_SUPERSEDABLE | 409 | 非 ACCEPTED 命令不可合并 |
| PAYLOAD_TOO_LARGE | 413 | 请求体 > 1 MiB |
| QUEUE_FULL | 429 | 队列过载（backpressure） |
| INTERNAL | 500 | 内部错误（Detail 仅回审计，不外泄提示词/令牌） |

## 6. 状态所有权对照（规范 §4）

| 状态 | 权威写者 | 其他方 |
|---|---|---|
| 命令/操作 | `CommandDispatcher`（本协议） | 只读查询 |
| 机器级 GPU 租约 | GPU Resource Coordinator（ADR-003） | 守夜人申请/续租/释放 |
| 推理活动租约 | Lease Manager（ADR-007） | Lifecycle 只读查询 |
| 压缩事务/会话 Manifest | Context Transaction Manager（ADR-008） | 接口请求 |
| 配置版本 | Config Manager（CAS） | 只读快照 |
| DSH 展示状态 | 无权威（插件只读） | 快照须含四元字段，过期不得显示健康 |

## 7. 与参考实现映射

| 设计要求 | `watchdog/control/commands.py` |
|---|---|
| Schema v2 | `SCHEMA_VERSION=2`，`submit()` 落盘全字段 |
| 幂等 | `idempotency_key` 内存索引 + 磁盘冷扫描，60s 窗口 |
| 同域串行 | `next_ready(domain)` + `mark_running` DOMAIN_BUSY 检查 |
| 单调/终态 | `_ALLOWED_TRANSITIONS` + `_transition()` |
| 取消三态 | `cancel()` / `is_cancel_requested()` / `confirm_cancel()` |
| 超时语义 | `is_caller_timed_out()` 不改状态 |
| 恢复 | `recover()` → UNKNOWN；`reconcile()` |
| backpressure | `max_pending` → `QUEUE_FULL` |
| 合并审计 | `supersede()` → `superseded_by` |

阶段 B 出口测试：`python -m unittest watchdog.tests.test_commands -v` → 15/15 OK（顺序、幂等窗口、重启 UNKNOWN、取消三态、队列满、超时保态、supersede、fencing_token 持久化）。
