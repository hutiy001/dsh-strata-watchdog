# API — STRATA 守夜人 V2.1 接口契约

> 本文档对应规范 §5（Management API 与命令执行语义）、§6（GPU Resource Coordinator）、§9（Inference Lease）、§12（Proxy、安全和 API 兼容）。
> 覆盖范围：管理 API（`watchdog/control/admin_api.py`，基准路径 `/admin/v2`）、数据面 HTTP/SSE（`watchdog/proxy/data_plane.py`）、命令协议（`watchdog/control/commands.py`）、推理租约协议（`watchdog/proxy/inference_lease.py`）、GPU 租约与 fencing 协议（`watchdog/resources/gpu_coordinator.py`）、Context Hook 接口（`watchdog/context/hook.py`）。
> 读者：DSH 插件开发者、代理/调度器集成方、接口契约测试人、审查人。
> 证据标注：**[已验证]** = 逐字核对源码；**[未验证]** = 依据规范/文档推断；**[需实机]** = 必须真实环境验证。
> 协议版本：所有结构化响应带 `schema_version`，**当前值为 2**（`SCHEMA_VERSION = 2`，见 `watchdog/control/admin_api.py`、`watchdog/control/commands.py`、`watchdog/proxy/inference_lease.py`、`watchdog/resources/gpu_coordinator.py`）**[已验证]**。
> 相关文档：[架构](./ARCHITECTURE.zh.md)、[配置 Schema](./CONFIGURATION.zh.md)、[控制面协议定稿](./design/control-protocol.md)、[CI 与门禁](./design/ci-and-gates.md)、[测试与门禁](./TESTING.zh.md)。

---

## 1. 通用约定

| 项 | 约定 | 证据 |
| --- | --- | --- |
| 编码 | 请求体与响应体均为 UTF-8；响应头 `Content-Type: application/json; charset=utf-8` | `watchdog/control/admin_api.py` `_send()` **[已验证]** |
| 响应包装 | 管理面成功响应为 `{"schema_version": 2, **payload}`；数据面错误体为 `{"error": {"code", "message", "request_id"}}` | **[已验证]** |
| 安全响应头 | `Cache-Control: no-store`、`X-Content-Type-Options: nosniff` | `admin_api.py` `_send()` **[已验证]** |
| 时间戳 | Unix 秒浮点（`time.time()`），经 `clock` 可注入以便测试 | `AdminConfig.clock`、`InferenceLeaseManager.clock`、`GpuResourceCoordinator.clock` **[已验证]** |
| 标识 | `request_id` / `operation_id` / `lease_id` / `instance_id` 均为字符串；`writer_instance_id` 标记写入者实例 | **[已验证]** |
| 修订号 | `revision` 为单调递增整数，每次状态变更 +1 | `commands.py` `_transition()`、`inference_lease.py` `snapshot()` **[已验证]** |

---

## 2. 管理 API（Control Plane）

实现文件：`watchdog/control/admin_api.py`（22148 B）
基准路径：`API_PREFIX = "/admin/v2"` **[已验证]**

### 2.1 认证与来源门禁

| 环节 | 规则 | 失败错误码 |
| --- | --- | --- |
| 来源门禁 | 仅接受回环来源。允许集合 `_LOOPBACK = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})`；判定函数 `peer_is_allowed(peer, allow_non_loopback=False)` | `403 FORBIDDEN`，message `management API accepts loopback sources only` |
| 认证 | 请求头 `Authorization: Bearer <token>`；令牌来自 `AdminConfig.token` 或 `AdminConfig.token_file`；比较用 `hmac.compare_digest`（常量时间） | `401 UNAUTHORIZED`，message `missing or invalid bearer token` |
| 令牌生成 | `ensure_admin_token(token_file)`：文件不存在时 `secrets.token_hex(32)`（64 hex），经临时文件 + `os.open(..., 0o600)` + fsync + `os.replace` 落盘；文件已存在但不是 64 hex 时抛 `ValueError(f"admin token file {token_file} is malformed (expect 64 hex chars)")`（fail closed） | — |
| 请求体上限 | `AdminConfig.max_body_bytes` 默认 `1024*1024`（1 MiB） | `413 PAYLOAD_TOO_LARGE` |
| 审计 | 每个请求先落审计再回包；审计字段：`at`、`actor="admin-api"`、`peer`、`method`、`path`、`request_id`、`instance_id`、`route`、`outcome`；写 `AdminConfig.audit_path`（JSON 行，`ensure_ascii=False`, `sort_keys=True`；写失败静默不阻断） | — |

### 2.2 错误码与 HTTP 状态映射

`ERROR_HTTP_STATUS`（`admin_api.py`）**[已验证]**：

| code | HTTP | code | HTTP |
| --- | --- | --- | --- |
| `BAD_REQUEST` | 400 | `REVISION_CONFLICT` | 409 |
| `UNAUTHORIZED` | 401 | `NOT_SUPERSEDABLE` | 409 |
| `FORBIDDEN` | 403 | `PAYLOAD_TOO_LARGE` | 413 |
| `NOT_FOUND` | 404 | `QUEUE_FULL` | 429 |
| `METHOD_NOT_ALLOWED` | 405 | `INTERNAL` | 500 |
| `BAD_TRANSITION` | 409 | `BAD_STATE` | 409 |
| `DOMAIN_BUSY` | 409 | | |

错误响应体结构：`{"schema_version": 2, "error": {"code", "message", "request_id"}}` **[已验证]**。

### 2.3 路由总表

| 方法 | 路径 | 请求体 / 查询参数 | 成功状态 | 响应结构 |
| --- | --- | --- | --- | --- |
| GET / HEAD | `/admin/v2/status` | 无 | 200 | `{schema_version, revision, writer_instance_id, updated_at, snapshot}` |
| GET / HEAD | `/admin/v2/health` | 无 | 200 | `{schema_version, revision, writer_instance_id, updated_at, health}` |
| GET / HEAD | `/admin/v2/leases` | 无 | 200 | `{schema_version, revision, writer_instance_id, updated_at, leases}` |
| POST | `/admin/v2/leases/{group}/release` | 可选 JSON 体；`fencing_token` 必填 | 200 | `{schema_version, result}` |
| GET / HEAD | `/admin/v2/config` | 无 | 200 | `{schema_version, revision, writer_instance_id, updated_at, config}` |
| PUT | `/admin/v2/config` | JSON 对象 + `If-Match` 头 | 200 | `{schema_version, result}` |
| POST | `/admin/v2/reconcile` | 可选 JSON 对象 | 200 | `{schema_version, result}` |
| POST | `/admin/v2/commands` | JSON 对象 | **202** | `{schema_version, request_id, command}` |
| GET / HEAD | `/admin/v2/commands` | 查询 `domain`、`status` | 200 | `{schema_version, commands, count}` |
| GET / HEAD | `/admin/v2/commands/{request_id}` | 无 | 200 | `{schema_version, request_id, command}` |
| POST | `/admin/v2/commands/{request_id}/cancel` | 无 | 200 | `{schema_version, request_id, cancel, status, command}` |

路径前缀规则：路径必须等于 `/admin/v2` 或以 `/admin/v2/` 开头，否则 `404 NOT_FOUND`（message `unknown path`）**[已验证]**。

### 2.4 逐端点字段

#### 2.4.1 `GET /admin/v2/status`

- 触发器：`hooks["status"]` 未配置 → `404 NOT_FOUND`，message `status snapshot not configured`；钩子返回非 dict → `500 INTERNAL`，message `status provider returned non-object` **[已验证]**。
- 其它方法访问 → `405 METHOD_NOT_ALLOWED`，message `status is read-only` **[已验证]**。
- 响应字段：

| 字段 | 类型 | 来源 |
| --- | --- | --- |
| `schema_version` | int | `snapshot.get("schema_version", SCHEMA_VERSION)` |
| `revision` | int | `snapshot.get("revision", 0)` |
| `writer_instance_id` | str | `snapshot.get("writer_instance_id", cfg.instance_id)` |
| `updated_at` | float | `snapshot.get("updated_at", now)` |
| `snapshot` | object | 钩子原样返回的状态快照 |

#### 2.4.2 `GET /admin/v2/health`

- 钩子缺失时返回默认 `{"overall": "UNKNOWN", "layers": []}` **[已验证]**。
- 响应字段：`revision`、`writer_instance_id`、`updated_at`（同 status 取值规则）、`health`（对象，默认 `{"overall":"UNKNOWN","layers":[]}`）。
- 健康层级语义（规范 §7.5）不得混淆：`Supervisor Health` / `Server Health` / `Model Residency` / `Inference Readiness` / `Proxy Health` / `Resource Health` **[已验证（规范原文）]**。

#### 2.4.3 `GET /admin/v2/leases`

- 钩子缺失时返回 `{}` **[已验证]**。
- 响应字段：`revision`、`writer_instance_id`、`updated_at`、`leases`（对象）。
- `leases` 的内容由 §5 的推理租约协议决定；GPU 租约不在此端点暴露（GPU 租约属 `resources/gpu_coordinator.py` 的文件权威，见 §6）**[已验证]**。

#### 2.4.4 `POST /admin/v2/leases/{group}/release`

- 路径参数 `group`：资源组名（如 `gpu-group-0`）。
- 请求体：可选 JSON 对象。**`fencing_token` 必填且必须是整数**（Python `bool` 也被拒绝）→ 否则 `400 BAD_REQUEST`，message `fencing_token (integer) is required` **[已验证]**。
- 钩子 `hooks["release_lease"](group, fencing_token)`；未配置 → `404 NOT_FOUND`，message `release handler not configured` **[已验证]**。
- 响应：`{schema_version, result}`；钩子无返回值时 `result` 取 `{"released": True}` **[已验证]**。
- 审计额外字段：`group`、`fencing_token` **[已验证]**。

#### 2.4.5 `GET /admin/v2/config` 与 `PUT /admin/v2/config`

- `GET`/`HEAD`：`hooks["get_config"]` 返回 `{revision, writer_instance_id, updated_at, config}`；其它方法 → `405 METHOD_NOT_ALLOWED`，message `config supports GET/PUT` **[已验证]**。
- `PUT` **必须带 `If-Match` 头**：
  - 缺失 → `400 BAD_REQUEST`，message `If-Match revision header is required`；
  - 值解析为整数 revision：先 `strip()`，去引号，再去 `W/` 前缀（`int(raw.strip().strip('"').removeprefix("W/").strip('"'))`）；解析失败 → `400 BAD_REQUEST`，message `If-Match must be an integer revision` **[已验证]**。
- `PUT` 请求体为 JSON 对象（`_json_body(required=True)`）；非 UTF-8 或非 JSON → `400 BAD_REQUEST`（`body is not valid JSON` / `body must be a JSON object`）**[已验证]**。
- 钩子 `hooks["put_config"](body, if_match)`；响应 `{schema_version, result}`；审计记录 `if_match` 与变更键名（`keys`）**[已验证]**。
- **版本兼容**：revision 由 `If-Match` 携带，客户端必须先 `GET` 取当前 revision 再 `PUT`；不匹配时由钩子侧判定并可返回 `REVISION_CONFLICT`（409）**[已验证（错误码存在）]**。

#### 2.4.6 `POST /admin/v2/reconcile`

- 请求体可选 JSON 对象；钩子 `hooks["reconcile"](body)`；响应 `{schema_version, result}` **[已验证]**。

#### 2.4.7 `POST /admin/v2/commands`

请求体字段（全部可选除 `command`）：

| 字段 | 类型 | 必填 | 默认 | 校验与错误 |
| --- | --- | --- | --- | --- |
| `command` | str | 是 | — | 非空字符串；否则 `400 BAD_REQUEST` `command is required` |
| `target` | str | 否 | `"default"` | 非空字符串；否则 `400 BAD_REQUEST` `target must be a non-empty string` |
| `idempotency_key` | str | 否 | 无 | 存在时须为字符串；否则 `400 BAD_REQUEST` `idempotency_key must be a string` |
| `deadline_ms` | number | 否 | 无 | 必须为正数（`bool` 拒绝）；否则 `400 BAD_REQUEST` `deadline_ms must be a positive number`；内部换算 `deadline_sec = deadline_ms / 1000` |
| `fencing_token` | int | 否 | `0` | 必须为非负整数；否则 `400 BAD_REQUEST` `fencing_token must be a non-negative integer` |

- 无 dispatcher 时 → `404 NOT_FOUND`，message `command dispatcher not configured` **[已验证]**。
- 调用 `dispatcher.submit(command=, target=, idempotency_key=, deadline_sec=, fencing_token=)`；`CommandError` 会被映射为同名 code 的 `AdminApiError`（例如 `QUEUE_FULL` → 429）**[已验证]**。
- **成功返回 HTTP 202 Accepted**，响应 `{schema_version, request_id, command}`；`command` 是完整的命令记录（字段见 §3.2）**[已验证]**。
- 审计字段：`command`、`target`、`command_request_id`、`status` **[已验证]**。
- 202 的含义：命令已**受理（accepted）**，不代表已执行。执行状态必须另行轮询 `GET /admin/v2/commands/{request_id}` **[已验证（语义来自 §5.2 status=accepted 与状态机单调性）]**。

#### 2.4.8 `GET /admin/v2/commands`

- 查询参数：`domain`（资源域，形如 `model:default`）、`status`（命令状态）**[已验证]**。
- 响应：`{schema_version, commands: [...], count}`，`count` 等于返回条数 **[已验证]**。

#### 2.4.9 `GET /admin/v2/commands/{request_id}`

- 未找到 → `404 NOT_FOUND`，message `command {rid} not found` **[已验证]**。
- 响应：`{schema_version, request_id, command}` **[已验证]**。

#### 2.4.10 `POST /admin/v2/commands/{request_id}/cancel`

- 调用 `dispatcher.cancel(rid)`；响应 `{schema_version, request_id, cancel, status, command}` **[已验证]**。
- `cancel` 字段取值为三态（见 §3.4）：`cancelled_queued` / `cancel_requested` / `already_terminal:<status>`。

### 2.5 版本兼容说明

| 维度 | 当前状态 | 兼容规则 |
| --- | --- | --- |
| `schema_version` | 2 | 响应恒带该字段；客户端应忽略未知字段、但**不得**忽略 `schema_version` 变化 **[已验证]** |
| 未来版本 | 管理面**不做**自动降级 | `schema_version` 不为 2 时行为由实现决定；命令协议侧对 `schema_version>2` 的配置校验为 error（见 [CONFIGURATION](./CONFIGURATION.zh.md)）**[已验证]** |
| 未知字段 | 响应中多余字段按「透传透读」处理 | 插件面工具返回键是冻结契约，不得改名 **[已验证]** |

---

## 3. 命令协议（Command Protocol）

实现文件：`watchdog/control/commands.py`（13504 B）

### 3.1 持久化与队列

| 项 | 规则 |
| --- | --- |
| 存储形态 | **每命令单文件，目录即队列**：`os.path.join(dir, f"{sequence:08d}-{request_id}.json")` **[已验证]** |
| 原子写 | 临时文件 + fsync + `os.replace` **[已验证]** |
| 队列目录 | 默认 `runtime/commands/`（由 `CommandDispatcher(dir, ...)` 的 `dir` 参数指定）**[已验证]** |
| 序列号 | `_next_seq()` 取目录内 JSON 文件名前缀最大值 +1 **[已验证]** |
| 资源域 | `domain_of(command, target)` = `f"{command.split('.', 1)[0]}:{target}"`，如 `model:default` **[已验证]** |
| 背压 | `max_pending` 默认 `32`；超限 → `CommandError("QUEUE_FULL", f"pending={pending} max={self.max_pending}")` **[已验证]** |
| 幂等 | `idempotency_window_sec` 默认 `60.0` 秒；命中窗口内重复提交返回**既有记录**而非二次执行 **[已验证]** |

### 3.2 命令记录字段（规范 §5.2 Schema，逐字）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `schema_version` | int | 恒为 `2` |
| `request_id` | str | 标识**请求**（客户端生成） |
| `operation_id` | str | 标识**实际操作**（重试复用或显式新建） |
| `idempotency_key` | str / null | 客户端稳定键，60 s 窗口去重 |
| `sequence` | int | 全局单调序列号，落盘为文件名前缀 |
| `command` | str | 命令名（如 `model.load`） |
| `target` | str | 目标（如 `default`） |
| `domain` | str | 资源域，`command 前缀:target` |
| `status` | str | `ACCEPTED` / `RUNNING` / `COMPLETED` / `FAILED` / `CANCELLED` / `UNKNOWN_NEEDS_RECONCILIATION` |
| `created_at` | float | 创建时间 |
| `deadline_at` | float / null | 调用方等待截止；**不代表底层停止** |
| `fencing_token` | int | 资源操作 fencing token |
| `result` | object / null | 成功结果 |
| `error` | object / str / null | 失败信息或取消原因 |
| `writer_instance_id` | str | 写入者实例 |
| `revision` | int | 每次状态迁移 +1 |
| `updated_at` | float | 最后变更时间 |
| `cancel_requested` | bool | 是否已收到取消请求 |
| `history` | array | 每次迁移追加 `{status, at, by}` |

**[已验证]**（逐字来自 `commands.py` 记录构造与 `_transition()`）。

### 3.3 状态机（单调，终态不可倒退）

`_ALLOWED_TRANSITIONS` **[已验证]**：

| 当前状态 | 允许迁移到 |
| --- | --- |
| `ACCEPTED` | `RUNNING`、`CANCELLED`、`FAILED`、`UNKNOWN_NEEDS_RECONCILIATION` |
| `RUNNING` | `COMPLETED`、`FAILED`、`CANCELLED`、`UNKNOWN_NEEDS_RECONCILIATION` |
| `UNKNOWN_NEEDS_RECONCILIATION` | `ACCEPTED`、`RUNNING`、`COMPLETED`、`FAILED`、`CANCELLED` |
| `COMPLETED` / `FAILED` / `CANCELLED` | （空集，不可倒退） |

- 终态集合 `TERMINAL_STATUSES = frozenset({COMPLETED, FAILED, CANCELLED})` **[已验证]**。
- 同资源域并发：域内已有 `RUNNING` 时再 `mark_running()` → `CommandError("DOMAIN_BUSY", f"{domain} 已有 RUNNING {other['request_id']}")` **[已验证]**。
- 重启恢复：`recover()` 把所有 `RUNNING` 置为 `UNKNOWN_NEEDS_RECONCILIATION`，`error="recovered_needs_reconciliation"` **[已验证]**。
- `reconcile(request_id, to_status, result=None, error=None)`：非 UNKNOWN → `CommandError("BAD_STATE", f"reconcile 需 UNKNOWN，现为 {rec['status']}")`；非法迁移 → `CommandError("BAD_TRANSITION", f"UNKNOWN -> {to_status}")` **[已验证]**。

### 3.4 取消三态与超时语义

| 语义 | 取值 | 触发条件 |
| --- | --- | --- |
| 取消排队 | `cancelled_queued` | 当前 `ACCEPTED`，直接转 `CANCELLED`，`error="cancelled_queued"` |
| 请求中止 | `cancel_requested` | 当前 `RUNNING`，置 `cancel_requested=True`，**状态仍为 `RUNNING`**，由执行器协作退出 |
| 已确认停止 | `cancel_confirmed` | 执行器确认停止后调用 `confirm_cancel()` 落 `CANCELLED`，`error="cancel_confirmed"`；非 `RUNNING` 调用 → `CommandError("BAD_STATE", f"confirm_cancel 需 RUNNING，现为 {rec['status']}")` |
| 终态命令 | `already_terminal:<status>` | 对已终态命令请求取消 |

**[已验证]**（`cancel()` / `confirm_cancel()` 实现）。

超时语义：`is_caller_timed_out(request_id)` 判定 `deadline_at is not None and clock() > deadline_at`，**不修改命令状态**；dispatcher 不因超时改状态，客户端须先查 `GET /admin/v2/commands/{request_id}` **[已验证]**。

### 3.5 命令动词命名空间

控制面协议定稿（[design/control-protocol.md](./design/control-protocol.md)）规定的动词 **[已验证（文档）]**：

`server.start` / `server.stop` / `server.restart` / `server.status`、`model.load` / `model.unload` / `model.switch` / `model.cancel`、`inference.cancel`、`config.reload` / `config.update`、`lease.acquire` / `lease.renew` / `lease.release`、`recovery.reconcile`。

---

## 4. 数据面 HTTP / SSE（Data Plane）

实现文件：`watchdog/proxy/data_plane.py`（26951 B）

### 4.1 配置（`DataPlaneConfig`，默认值逐字）

| 字段 | 类型 | 默认值 | 语义 |
| --- | --- | --- | --- |
| `listen_host` | str | `"127.0.0.1"` | 数据面监听地址 |
| `listen_port` | int | `11500` | 数据面监听端口（V1 兼容） |
| `upstream_host` | str | `"127.0.0.1"` | 上游 STRATA 服务地址 |
| `upstream_port` | int | `11515` | 上游端口默认值 |
| `runtime_dir` | str | `"runtime"` | 租约目录的父目录 |
| `lease_manager` | InferenceLeaseManager / None | `None` | 注入的租约管理器；`ensure_lease_manager()` 缺省在 `<runtime_dir>/leases` 创建 |
| `max_request_bytes` | int | `16*1024*1024` | 请求体上限 |
| `connect_timeout_sec` | float | `5.0` | 上游连接超时 |
| `upstream_timeout_sec` | float | `3600.0` | 上游读写超时 |
| `default_model_key` | str | `""` | 未指定模型时的兜底键 |
| `default_model_instance` | str | `""` | 未指定模型时的兜底实例 |
| `request_hook` | callable / None | `None` | 签名 `(body: bytes, ctx: RequestContext) -> Optional[bytes]`；返回 `None` 表示不改写；**抛异常 → 500 且不转发** |
| `response_header_hook` | callable / None | `None` | 签名 `(ctx) -> Dict[str, str]`；用于注入诊断头；**抛异常 → 忽略该钩子，响应照发** |
| `model_selector` | callable / None | `None` | 签名 `(ctx) -> (model_key, model_instance)` |
| `emit_request_id_header` | bool | `False` | 为 `True` 时回写 `X-Watchdog-Request-Id` |
| `health_paths` | tuple[str, ...] | `("/health",)` | 命中即判为 `health` 来源 |
| `lease_policy_heartbeat_sec` | float | `15.0` | 租约心跳落盘间隔 |

**[已验证]**

### 4.2 请求上下文（`RequestContext`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `method` | str | HTTP 方法 |
| `path` | str | 路径 |
| `query` | str | 查询串（无分隔符） |
| `headers` | dict | **键全部小写** |
| `source_class` | str | `user` / `probe` / `health` |
| `request_id` | str | 请求标识 |
| `received_at` | float | 接收时间 |
| `target` | str（property） | `f"{path}?{query}"`，`query` 为空时为 `path` |

**[已验证]**

### 4.3 来源判定（`resolve_clean` / `resolve_unknown` 判定的前提）

`_classify_source(method, path)` 优先级 **[已验证]**：

1. 请求头 `X-Watchdog-Source` 显式声明 `probe` 或 `health` → 采用该值；
2. 否则 `path ∈ health_paths` → `health`；
3. 否则方法为 `GET` / `HEAD` → `probe`；
4. 其余 → `user`。

`user` 来源才会创建**阻塞卸载**的推理租约；`probe` / `health` 单独计量，不刷新用户 `last_activity`、不计入卸载保护（规范 §9、§11）**[已验证]**。

### 4.4 响应与错误

| 场景 | HTTP | code | message |
| --- | --- | --- | --- |
| 路径以 `/admin` 开头 | 404 | `NOT_FOUND` | `no such endpoint`（并计 `metrics.admin_rejected`） |
| 请求体超限 | 413 | `PAYLOAD_TOO_LARGE` | `request body exceeds {max_request_bytes} bytes` |
| chunked 编码非法 | 400 | `BAD_REQUEST` | — |
| `request_hook` 抛异常 | 500 | `INTERNAL` | `request hook failed` |
| 上游连接失败 | 502 | `UPSTREAM_UNAVAILABLE` | `upstream inference service unavailable` |
| 向上游发送失败 | 502 | `UPSTREAM_UNAVAILABLE` | `failed to send request to upstream` |
| 上游无有效响应 | 502 | `UPSTREAM_ERROR` | `upstream did not produce a valid response` |

错误体：`{"error": {"code", "message", "request_id"}}` **[已验证]**。

### 4.5 转发与 SSE 语义

| 项 | 规则 | 证据 |
| --- | --- | --- |
| 请求头过滤 | 逐跳头（`_HOP_HEADERS`，9 项：connection / keep-alive / proxy-authenticate / proxy-authorization / te / trailers / transfer-encoding / upgrade / expect）+ `host` + `content-length` + 所有 `x-watchdog-` 前缀头一律不透传 | **[已验证]** |
| 响应头过滤 | 剥离逐跳头及 `content-length` / `date` / `server` | **[已验证]** |
| SSE 识别 | 上游 `Content-Type` 含 `text/event-stream` → 计 `metrics.sse_requests` | **[已验证]** |
| 流式转发 | `resp.read1(16384)` 逐块读、逐块发，**不缓存完整响应**；每块调用 `mgr.touch(lease_id)`（仅更新内存 `last_activity`） | **[已验证]** |
| 编码转换 | 上游 chunked 响应：客户端 HTTP/1.1 → 继续 chunked；HTTP/1.0 → close-delimited 并置 `close_connection` | **[已验证]** |
| 空体响应 | `HEAD` / `204` / `304` / `1xx` 不转发响应体 | **[已验证]** |
| 诊断头 | 由 `response_header_hook(ctx)` 注入（Context Hook 产出 `X-Context-Compacted` / `X-Context-Recall`） | **[已验证]** |

### 4.6 租约状态流转（数据面侧）

| 事件 | 动作 |
| --- | --- |
| 请求进入 | `mgr.register(request_id, model_key, model_instance, source_class, client_state=CLIENT_CONNECTED, upstream_state=UPSTREAM_IDLE)` |
| 请求已发出 | `set_upstream_state(..., UPSTREAM_ACTIVE)` —— 此后任何异常都按「无法确认停止」保守保护 |
| 正常结束 | `resolve_clean(reason)` → `mgr.release(lease_id, reason)` |
| 客户端断开 | `resolve_unknown("client_disconnect_during_stream", client_state=CLIENT_DISCONNECTED)` → `mgr.mark_upstream_unknown(...)`，并关闭上游连接 |
| 上游流异常 | `resolve_unknown("upstream_stream_error")` |
| 上游尾部异常 | `resolve_unknown("upstream_trailer_error")` |
| 兜底（finally） | `mgr.mark_upstream_unknown(..., reason="internal_error")` |

**[已验证]**。

### 4.7 指标（`DataPlaneMetrics.snapshot()`）

字段：`requests_total`、`requests_by_source`（初值 `{"user":0,"probe":0,"health":0}`）、`sse_requests`、`bytes_in`、`bytes_out`、`rejected_too_large`、`admin_rejected`、`upstream_unavailable`、`upstream_errors`、`client_disconnects`、`hook_errors`、`bad_chunked_requests` **[已验证]**。

`DataPlaneServer.snapshot()` 顶层结构：`{listen: {host, port}, upstream: {host, port}, metrics, leases, events}`，`events` 只保留最近 50 条（`emit_event` 内部保留 200 条）**[已验证]**。

### 4.8 服务生命周期

- `start()` 启动两个线程：`dp-lease-heartbeat`（租约心跳）、`dp-http` **[已验证]**。
- `stop()` 先把仍为 `user` 且非 `RELEASED` 的租约 `mark_upstream_unknown(..., reason="data_plane_shutdown")`，再关闭服务 **[已验证]**。
- Windows 上启用 `SO_EXCLUSIVEADDRUSE`（独占绑定，防端口劫持）**[已验证]**。

---

## 5. 推理租约协议（Inference Lease）

实现文件：`watchdog/proxy/inference_lease.py`（21036 B）
**唯一写入者**：推理活动租约（规范 §4）**[已验证]**。

### 5.1 租约记录字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `lease_id` | str | 租约标识，落盘文件名 |
| `request_id` | str | 关联推理请求 |
| `model_key` / `model_instance` | str | 模型标识 |
| `source_class` | str | `user` / `probe` / `health` |
| `started_at` | float | 登记时间 |
| `last_activity` | float | 最后活动时间（SSE 每 chunk 刷新内存值） |
| `client_state` | str | `connected` / `disconnected` / `unknown` |
| `upstream_state` | str | `idle` / `active` / `unknown` / `closed` / `confirmed_stopped` |
| `state` | str | `ACTIVE` / `STALE` / `RELEASED` |
| `max_request_sec` | float | 绝对上限 |
| `chunk_idle_timeout` | float | 空闲上限 |
| `recovery_protected_until` | float | 崩溃恢复宽限期截止 |
| `confirmed_stopped` | bool | 上游是否已确认停止 |
| `released_at` / `release_reason` | float / str | 释放时间与原因 |
| `writer_instance_id` | str | 写入者实例 |
| `schema_version` | int | 2 |
| `revision` | int | 每次变更 +1 |
| `updated_at` | float | 最后变更时间 |

**[已验证]**

### 5.2 策略默认值（`LeasePolicy`）

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `max_request_sec` | `3600.0` | 请求绝对上限（从 `started_at` 起算） |
| `chunk_idle_timeout` | `300.0` | chunk 空闲上限（从 `last_activity` 起算） |
| `recovery_grace_sec` | `600.0` | 崩溃恢复保守宽限期 |
| `heartbeat_flush_sec` | `15.0` | 心跳落盘间隔 |

**[已验证]**

### 5.3 阻塞判定（`blocks_unload` / `unload_gate`）

`blocks_unload(now)` 为真当且仅当 **[已验证]**：

- `source_class == "user"`（探测与健康流量不阻塞卸载）；且
- 未 `RELEASED` 且未 `confirmed_stopped`；且
- 命中以下之一：客户端仍连接且 `ACTIVE` 且未过绝对上限；`now < recovery_protected_until`；`ACTIVE` 且未过绝对上限与空闲双上限。

`unload_gate(now)` 返回 `{"allowed": bool, "reason": "BUSY" | "OK", "leases": [...]}`；阻塞项含 `lease_id`、`request_id`、`model_instance`、`client_state`、`upstream_state`、`started_at`、`recovery_protected_until` **[已验证]**。

**SSE 空窗不等于空闲**：租约有效期 = `max(last_activity + chunk_idle_timeout, started_at + max_request_sec)` 双上限 **[已验证]**。

### 5.4 落盘与恢复

| 行为 | 规则 |
| --- | --- |
| 落盘路径 | `runtime/leases/{lease_id}.json` |
| 原子写 | 临时文件 `{path}.tmp-{pid}-{thread}` + fsync + `os.replace` |
| 释放 | 状态转 `RELEASED` 后直接 `os.remove(path)` |
| `recover_from_disk()` | 非 `user` 租约直接跳过并删文件；`user` 租约置 `upstream_state=unknown`、`client_state=unknown`，并 `recovery_protected_until = max(现有, now + recovery_grace_sec)`；超过绝对上限者置 `STALE` |
| `reconcile(lease_id, upstream_active)` | `False` → `confirmed_stopped=True`、`upstream_state=confirmed_stopped`、`state=RELEASED`、`release_reason="reconciled_stopped"`；`True` → `upstream_state=active` 并延长宽限；`None` → 维持现状 |
| `sweep(now)` | 超时租约标 `STALE` 并延长宽限，返回受影响 `lease_id` 列表 |

**[已验证]**

### 5.5 统计与快照

- 实例内部统计 `_stats = {"released", "stale", "recovered", "unknown_upstream"}` **[已验证]**。
- `snapshot(now)` 结构：`{schema_version, writer_instance_id, revision, updated_at, lease_dir, policy: {max_request_sec, chunk_idle_timeout, recovery_grace_sec}, leases[], active_count, blocking_count, blocking_lease_ids[], stats}`；`revision` 为各租约 `revision` 之和 **[已验证]**。
- 实例 id 默认 `f"proxy-{uuid.uuid4().hex[:8]}"` **[已验证]**。
- 非法 `source_class` → `InferenceLeaseError("BAD_SOURCE_CLASS", ...)` **[已验证]**。

---

## 6. GPU 租约与 fencing 协议

实现文件：`watchdog/resources/gpu_coordinator.py`（25204 B）

### 6.1 协调域与文件权威

| 项 | 值 |
| --- | --- |
| 协调组 | `gpu-group-0`（默认 `group` 参数） |
| 状态目录 | 默认 `runtime/gpu/`（`state_dir` 参数） |
| 租约文件 | `runtime/gpu/lease-{group}.json` |
| 排队文件 | `runtime/gpu/queue-{group}.json` |
| 审计文件 | `runtime/gpu/audit-{group}.jsonl.json`（保留最近 500 条） |
| fencing 计数器 | `runtime/gpu/fence.ctr`，授予即 +1，**永不复用** |
| 互斥体 | `Local\DSH-StrataWatchdog-GPU-{group}`（`ctypes` `CreateMutexW` + `WaitForSingleObject(5000)`，超时抛 `TimeoutError(f"mutex busy: {self.name}")`；非 Windows 回退进程内锁） |
| 跨会话拓扑 | `cross_session_topology = "NOT_SUPPORTED_UNTESTED"` |

**[已验证]**

### 6.2 租约记录字段（规范 §6.2）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `resource_group` | str | 资源组名 |
| `owner_id` | str | 持有者实例 id（默认 `f"watchdog-{uuid.uuid4().hex[:8]}"`） |
| `model_key` | str | 目标模型 |
| `lease_generation` | int | 租约世代 |
| `fencing_token` | int | 单调递增，永不复用 |
| `acquired_at` / `heartbeat_at` / `expires_at` | float | 时间戳 |
| `process_identity` | object | `{pid, creation_time, executable_path, cmdline_digest}`（`make_process_identity_dict()` 生成，`executable_path` 经 `normalize_path`） |
| `state` | str | `ACTIVE` / `QUARANTINE` / `RELEASED` / `EXPIRED` |
| `schema_version` | int | 2 |
| `writer_instance_id` / `updated_at` / `revision` | str / float / int | 写入者与修订号 |

**[已验证]**

### 6.3 `acquire()` 申请

签名：`acquire(model_key, process_identity_dict, required_peak_mib=None, priority=0, lease_ttl_sec=None, vram_free_mib_override=None)` **[已验证]**

成功返回 `{"granted": True, "lease": {...}}`；同一持有者同一实例重复申请为幂等续约，返回带 `renewed: True` **[已验证]**。

拒绝返回 `{"granted": False, "reason": <枚举>}`，枚举与含义：

| reason | 含义与证据 |
| --- | --- |
| `COORDINATOR_UNAVAILABLE` | 协调器不可用（`healthy()` 失败：状态目录不可写或 `available_probe` 为假）→ **禁止新模型启动与切换**，无「故障放行」旁路（规范 §6.3） |
| `BUSY` | 已有活跃租约；附带 `holder`（`owner_id`、`model_key`、`fencing_token`、`expires_at`）与 `queue_position` |
| `QUARANTINE` | 旧租约已过期但原进程仍存活；`detail="旧租约已过期但原进程仍存活，禁止新持有者启动"` |
| `PEAK_UNDECLARED` | 未声明 `required_peak_mib`（或 ≤ 0），无法做准入判定 |
| `VRAM_UNKNOWN` | 显存采样失败，无法判定 |
| `INSUFFICIENT_VRAM` | 显存不足；`detail` 含 `free_mib` 与 `needed_mib`（`needed = required_peak + peak_reserve_mib`，`peak_reserve_mib` 默认 `1024`） |

**[已验证]**

### 6.4 fencing token 语义

| 操作 | 规则 | 失败 |
| --- | --- | --- |
| `renew(fencing_token, owner_id=None)` | token 不匹配 → `GpuCoordinatorError("STALE_TOKEN", "fencing_token 不匹配当前租约")`；租约非 `ACTIVE` 或已过期 → `GpuCoordinatorError("LEASE_NOT_ACTIVE", f"state={lease.state}")` | 抛异常 |
| `release(fencing_token, owner_id=None, verify_process_exited=True)` | 同样校验 token/owner；`verify_process_exited=True` 且进程仍存活 → 返回 `{"released": False, "reason": "PROCESS_STILL_ALIVE"}`（**不释放**） | 返回值 |
| `verify_token(fencing_token) -> bool` | 校验当前 token 是否有效 | 返回 False |
| `require_valid_token(fencing_token)` | 校验失败即抛 `STALE_TOKEN` | 抛异常 |
| `reap_expired()` | 回收过期租约，返回 `{"reaped": bool, "process_alive": bool, "state": str}`；**仅标记，不擅自释放仍在存活的进程** | 返回值 |
| 重启后 | `_local_token_cache` 不跨重启有效，**必须重新申请租约**（规范 §6.2） | — |

**[已验证]**

### 6.5 进程身份核验

`identity_is_alive(process_identity_dict)`：要求 `pid > 0` 且 `creation_time > 0`，并做 **PID + 创建时间双核验**（防 PID 重用）**[已验证]**。

### 6.6 状态快照

`status()` 返回：`{schema_version, group, coordinator_available, cross_session_topology, fence_counter, lease, lease_active, lease_expired, waiters, writer_instance_id, updated_at}` **[已验证]**。

### 6.7 Windows 原子写陷阱（影响所有租约落盘）

`_atomic_write(path, data, *, replace_attempts=12, replace_backoff_sec=0.01)`：临时文件 + fsync + `os.replace`；遇到 `PermissionError`（Windows `WinError 5`）按上述参数退避重试，**重试耗尽则原样抛出，不吞错** **[已验证]**。历史压测数据：单线程 3000 次零失败、双线程 300 轮命中 146 次（**本轮未重跑**）**[未验证]**。

---

## 7. Context Hook 接口

实现文件：`watchdog/context/hook.py`（13299 B）

### 7.1 构造与参数

`ContextHook(engine, *, chat_paths=None, enabled=True, note=None, max_body_bytes=8*1024*1024)` **[已验证]**

| 参数 | 默认值 | 语义 |
| --- | --- | --- |
| `engine` | 必填 | `watchdog.context.engine.ContextEngine` 实例 |
| `chat_paths` | `None` → `DEFAULT_CHAT_PATHS` | 命中才做压缩 |
| `enabled` | `True` | 关闭压缩时仍做前置规范化（见 §7.4） |
| `note` | `None` | 日志回调 |
| `max_body_bytes` | `8*1024*1024` | 超过则跳过压缩（记日志） |

`DEFAULT_CHAT_PATHS = ("/v1/chat/completions", "/v1/messages", "/chat/completions", "/v1/completions", "/completions", "/completion", "/v1/responses")` **[已验证]**

### 7.2 会话标识解析

`resolve_session_id(headers, body=None) -> str` **[已验证]**：

1. 按 `SESSION_HEADERS = ("x-session-affinity", "x-session-id", "session-id", "x-client-request-id")` 顺序取原始 id；
2. 再按 `SESSION_BODY_KEYS = ("prompt_cache_key", "user")`（键前缀 `body.`）取；
3. 都没有 → `"s-default"`；
4. 有原始 id → `f"{prefix}-{digest}"`；`prefix` 经 `_safe_prefix`（去非 `[A-Za-z0-9._-]` 字符后取前 32）；无前缀时为 `f"s-{digest}"`；
5. `digest = sha256(b"strata-watchdog/context/session/v2\x00" + value).hexdigest()[:24]`。

原始 id **不落盘、不进日志**（只存哈希）**[已验证]**。

### 7.3 调用契约

| 方法 | 签名 | 行为 |
| --- | --- | --- |
| `__call__` | `(body: bytes, ctx: RequestContext) -> Optional[bytes]` | 数据面 `request_hook` 的实现；**吞掉所有异常并返回 `None`**（原样转发），并在 `stats["errors"]` 计数 |
| `handle` | `(body, ctx)` | 实际处理流程（见 §7.4） |
| `response_headers` | `(ctx) -> Dict[str, str]` | 产出诊断响应头（见 §7.5） |
| `info_for` / `clear_info` | `(request_id)` | 存取本次请求的压缩信息（信息表上限 512 条） |

**[已验证]**

### 7.4 处理流程与跳过条件

| 条件 | 结果 | 统计 |
| --- | --- | --- |
| 路径不在 `chat_paths` | 跳过 | `stats["not_chat_path"] += 1` |
| 请求体为空 | 跳过 | `stats["skipped"] += 1` |
| 请求体 > `max_body_bytes` | 跳过（记日志「请求体过大」） | `stats["skipped"] += 1` |
| JSON 解析失败 / 根非 dict / `messages` 非空列表 | 跳过（`/v1/responses` 用 `input` 字段，**不猜不动**） | `stats["skipped"] += 1` |
| `enabled=False` | **仍执行 `engine.normalize(body)` 前置规范化** | `stats["normalized"]` |
| 正常路径 | `engine.compact(body, session_id=..., model=..., max_tokens=...)`，随后 `engine.apply_recall(parsed2, session_id)` | `stats["compacted"]` / `stats["recalled"]` |

`max_tokens` 取请求体的 `max_tokens` 或 `max_output_tokens`，都没有则为 `0` **[已验证]**。

**为什么 `enabled=False` 仍要 normalize**：V1 口径下多条 system 消息不合并会让 Qwen chat template 直接 raise，整请求 500（见 `watchdog/app/wiring.py` 与 `watchdog/context/hook.py` 注释）**[已验证]**。

**召回在压缩之后**：原文一次性作为尾部 user 注入，不进块链签名 **[已验证]**。

### 7.5 诊断响应头

| 头 | 格式 | 产生条件 |
| --- | --- | --- |
| `X-Context-Compacted` | `f"{method} dropped={dropped} {trigger_tokens}->{after_tokens} tokens in {elapsed_sec}s"` | `method` 存在、`dropped` 非 `None`、且本次未 skipped |
| `X-Context-Recall` | `f"injected={','.join(injected)}"` | 有召回注入时 |

**[已验证]**

### 7.6 统计字段

`stats` 初值：`{seen, compacted, aborted, recalled, skipped, errors, not_chat_path, normalized}` **[已验证]**。

---

## 8. 未解决问题 / 待实机验证项

**未解决问题**

1. `control/` 尚未拆出 `operations.py` 与 `auth.py`（规范 §15 建议边界），认证逻辑目前内联在 `admin_api.py`；`app/application.py` 未落地，端到端编排缺失 **[未验证：无法从 V2.1 装配层拉起完整控制面]**。
2. `hooks["put_config"]` / `hooks["get_config"]` / `hooks["reconcile"]` / `hooks["release_lease"]` 四个管理钩子**当前没有默认实现**——`admin_api.py` 只提供调用点，具体语义需上层装配时注入 **[已验证（代码中无默认实现）]**。
3. `GET /admin/v2/leases` 只暴露推理租约；GPU 租约的对外查询面（`GpuResourceCoordinator.status()`）尚未接入管理 API **[未验证]**。
4. `PUT /admin/v2/config` 的 `If-Match` 不匹配时返回何种错误码取决于注入的钩子实现，规范只规定错误码集合含 `REVISION_CONFLICT` **[未验证]**。
5. `docs/adr/011-compatibility-migration.md` 正文写作 `config_compat.py`，实际模块名是 `watchdog/compatibility/v1_config.py` **[未验证：是否已登记 ADR 修订]**。

**待实机验证项**

1. 管理 API 在真实 Windows 上的并发与超时行为（`ThreadingHTTPServer` + `SO_EXCLUSIVEADDRUSE`）**[需实机]**。
2. `AdminApiServer` 与 `DataPlaneServer` 同时运行的端口与线程资源占用（`watchdog/tests/test_plane_isolation.py` 只覆盖单进程内的最小场景）**[需实机]**。
3. 真实 SSE 长流下租约心跳与 `last_activity` 的实际刷新频率 **[需实机]**。
4. `GpuResourceCoordinator` 在真实 RTX 3080 上的 `INSUFFICIENT_VRAM` / `VRAM_UNKNOWN` 分支 **[需实机]**。
5. `fencing_token` 在**跨进程**（两个守夜人同时申请同一资源组）下的双重授权防护 **[需实机]**。
6. Windows 并发 `os.replace` 触发 `PermissionError [WinError 5]` 的复现与退避参数有效性 **[需实机]**。
7. Context Hook 在真实 `/v1/responses`（`input` 字段）请求上的行为与跳过判定 **[需实机]**。
