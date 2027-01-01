# ADR-006 命令协议：持久化、幂等、顺序、取消与超时语义

- 状态：已采纳
- 日期：2027-01-01
- 关联：规范 §5.2/§5.3；阶段 B 即交付参考实现（本仓 `watchdog/control/commands.py`）

## 问题背景

V1 命令 = 插件往 `runtime/request.json` 覆盖写 `{action:'start'}`，守夜人轮询消费：无队列、无幂等、后写覆盖先写、重启丢失在途命令、超时后调用方盲重发。A1 记录的 START_WAIT_SEC=90 超时语义与真实加载（冷启动可 >420s）冲突即源于此。

## 决策

1. 命令记录 Schema 照抄规范 §5.2（`schema_version/request_id/operation_id/idempotency_key/sequence/command/target/status/created_at/deadline_at/fencing_token/result/error`），JSON 序列化，字段名不变。
2. **持久化 = 每命令单文件 + 目录即队列**：`runtime/commands/{sequence:08d}-{request_id}.json`，同目录 fsync；写入用临时文件 + `os.replace` 原子落地。不用 WAL 是因为命令量级小（每分钟个位数），单文件重建成本可忽略且天然可人工审查。
3. 状态机单调：`ACCEPTED → RUNNING → COMPLETED | FAILED | CANCELLED`，终态不可倒退（模块内置 `_ALLOWED_TRANSITIONS` 断言）。重启恢复：`RUNNING` 状态命令一律标 `UNKNOWN_NEEDS_RECONCILIATION`（§5.3），由恢复器按资源域核对现场，禁止自动重发 start。
4. **顺序与冲突**：每资源域（`command` 前缀 + `target`）内存序列锁；同域 RUNNING 期间新写命令入队不执行；`start→stop→start` 按 sequence 顺序执行；未开始（ACCEPTED）且可覆盖的命令可被合并（保留审计链于 `superseded_by` 字段）。
5. **幂等**：`idempotency_key` 60s 窗口去重（内存索引 + 磁盘文件存在性双查），重复提交返回既有记录而非二次执行；`request_id` 标识请求、`operation_id` 标识实际执行（重试复用 operation 或显式新建）。
6. **取消三态**（§5.3）：`cancel_queued`（仅 ACCEPTED 可取消）/ `cancel_requested`（RUNNING 置标志，由执行器协作退出，状态仍 RUNNING）/ `cancel_confirmed`（执行器确认停止后落 CANCELLED）。取消请求 ≠ 已停止。
7. **超时 ≠ 停止**：`deadline_at` 只终止调用方等待；超时后客户端必须先查 operation 状态（GET），dispatcher 不因超时改命令状态。
8. Backpressure：队列深度阈值 `queue_max_pending`（默认 32），超限同步拒绝新命令（错误码 `QUEUE_FULL`），不无限积压。
9. 兼容投影：dispatcher 在把 `model.load` 类命令派发给 STRATA 生命周期时，同步把等效 `{action,model_key,...}` 写 V1 `request.json`——旧插件与旧 CLI 无感（ADR-011）。

## 考虑过的替代方案

- SQLite 队列表：事务与索引更好，但引入第二存储范式，违背 ADR-001"文件+JSONL"基调与 ADR-012 轻量约束，否。
- Redis/消息中间件：规范 §1.3 明令禁止，否。
- 单 JSONL 追加文件当队列：崩溃截断风险集中在尾行且重建索引要全读，多文件方案恢复更稳，否。

## 取舍与副作用

- 文件队列性能上限低（~百条/秒），对管理命令足够；高频路径（推理租约）不走此机制。
- sequence 由目录内最大序号 +1 生成，崩溃窗口可能撞号：以 `request_id` 为唯一真相，sequence 仅排序提示。

## 验证方法

阶段 B 单元测试矩阵（参考实现自带 `tests/test_commands.py`）：顺序、幂等去重、重启 UNKNOWN 恢复、取消三态、队列满拒绝、超时后状态保持——对应 §16.1 前三项故障注入的 mock 层；实机项在 §17 对应阶段复跑。

## 重新评估条件

出现多写者并发提交真实需求（>2 客户端高频）时重估换 SQLite；或 DSH 官方命令总线落地时对接。
