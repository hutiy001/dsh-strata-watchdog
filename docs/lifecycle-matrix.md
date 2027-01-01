# 双生命周期转换矩阵（自动生成）

> 来源：`watchdog/lifecycle/fsm.py` 的 `SERVER_TRANSITIONS` / `MODEL_TRANSITIONS`。
> 重新生成：`python -m watchdog.scripts.gen_lifecycle_matrix`。

每条转换定义规范 §7.3 七元契约：触发事件与发起者 / 前置条件与资源要求 / 动作与超时 /
成功证据与 revision / 失败与补偿 / 崩溃恢复 / 对应测试。

## Server Lifecycle

### `start` → STARTING

- 来源状态：FAILED, RECOVERING, STOPPED
- 发起者：控制平面 server.start
- 前置条件：未存在已核验身份的 STRATA 进程；GPU 协调器可用或本机无共享域占用
- 动作与超时：spawn 服务进程并纳入 Job Object；等待健康端口（180.0s）
- 成功证据：进程身份核验通过 + /v1/models 或 status 端点 200
- 失败与补偿：超时/端口占用 → FAILED；不自动重试超过 3 次
- 崩溃恢复：重启后按 process_identity 核对存活进程：确属本实例则认领，否则保持 FAILED/STOPPED
- 测试：test_server_fsm_happy, test_server_start_failure

### `ready` → SERVER_READY

- 来源状态：STARTING
- 发起者：Server Lifecycle（健康探针）
- 前置条件：进程仍存活且身份一致
- 动作与超时：记录 server_ready_at 与 revision（5.0s）
- 成功证据：健康端点 200 且 schema 可解析
- 失败与补偿：端口不应答 → 保持 STARTING 至超时后 FAILED
- 崩溃恢复：启动中崩溃 → 探针失败 → FAILED，转 RECOVERING
- 测试：test_server_fsm_happy

### `stop` → STOPPING

- 来源状态：FAILED, RECOVERING, SERVER_READY, STARTING
- 发起者：控制平面 server.stop / 空闲卸载
- 前置条件：已有有效推理租约时必须等待或拒绝
- 动作与超时：先软停模型，再停止引擎与 Server 进程树（120.0s）
- 成功证据：停止五查全部通过（进程/引擎子进程/端口/GPU 租约/快照）
- 失败与补偿：单查未过 → 升级为受控强停，仍失败 → FAILED 并保留现场
- 崩溃恢复：停止中崩溃 → 下次启动扫描孤儿并归属，身份不符不强杀
- 测试：test_server_fsm_stop

### `stopped` → STOPPED

- 来源状态：STOPPING
- 发起者：Process Manager 停止确认
- 前置条件：进程已退出、端口已释放
- 动作与超时：写 stopped_at（10.0s）
- 成功证据：进程树不存在且端口不可连
- 失败与补偿：残留孤儿 → 报 WARN 并保留租约
- 崩溃恢复：孤儿进程扫描并标记
- 测试：test_server_fsm_stop

### `fail` → FAILED

- 来源状态：RECOVERING, SERVER_READY, STARTING, STOPPING
- 发起者：任何组件健康探针
- 前置条件：失败证据非空（探针失败/超时/进程退出）
- 动作与超时：记录 error（0.0s）
- 成功证据：error 非空
- 失败与补偿：保留现场
- 崩溃恢复：FAILED 作为恢复起点
- 测试：test_server_start_failure

### `recover` → RECOVERING

- 来源状态：FAILED
- 发起者：恢复器 recovery.reconcile
- 前置条件：已定位失败原因
- 动作与超时：清理残留/重发租约申请（30.0s）
- 成功证据：租约获取或明确无占用
- 失败与补偿：重复失败 → 保持 FAILED 等待人工
- 崩溃恢复：核对租约与进程后回 STARTING/STOPPED
- 测试：test_server_start_failure

## Model Lifecycle

### `request_load` → LOAD_REQUESTED

- 来源状态：FAILED, UNKNOWN, UNLOADED
- 发起者：控制平面 model.load 命令
- 前置条件：target 可解析为模型 key
- 动作与超时：校验幂等键、生成 operation_id（5.0s）
- 成功证据：命令已入队且状态落盘
- 失败与补偿：未知模型 → FAILED
- 崩溃恢复：重新读模型目录做一致性校验
- 测试：test_model_fsm_happy

### `wait_resource` → WAITING_FOR_RESOURCE

- 来源状态：LOAD_REQUESTED
- 发起者：Lifecycle Service
- 前置条件：GPU 协调器可用（协调器故障时禁止放行）
- 动作与超时：向 GPU Resource Coordinator 申请租约（600.0s）
- 成功证据：租约有效且 fencing_token 匹配
- 失败与补偿：租约申请失败 → FAILED 或保留 WAITING 等释放
- 崩溃恢复：重启后重新申请租约，不得凭本地缓存继续
- 测试：test_model_fsm_happy

### `load` → LOADING

- 来源状态：WAITING_FOR_RESOURCE
- 发起者：Lifecycle Service
- 前置条件：Server 为 SERVER_READY；持有有效 GPU 租约
- 动作与超时：调用 STRATA 加载目标模型（600.0s）
- 成功证据：加载请求已受理
- 失败与补偿：上游报错 → FAILED
- 崩溃恢复：LOADING 中崩溃 → UNKNOWN，核对 status 后落定
- 测试：test_model_fsm_happy

### `resident` → RESIDENT

- 来源状态：LOADING
- 发起者：Model Lifecycle（驻留探针）
- 前置条件：Server 可用；目标 model identity 匹配；资源租约有效
- 动作与超时：记录 model instance、load_timestamp、revision（2.0s）
- 成功证据：STRATA status.resident == true 且 model identity 匹配
- 失败与补偿：字段缺失或身份不匹配 → UNKNOWN/DEGRADED，不得报告 READY
- 崩溃恢复：重启后先探针核对驻留，禁止直接置 RESIDENT
- 测试：test_resident_requires_identity_evidence, test_resident_field_missing_is_unknown

### `inference_ready` → INFERENCE_READY

- 来源状态：RESIDENT
- 发起者：Model Lifecycle（受控 1-token 探针）
- 前置条件：驻留证据仍有效
- 动作与超时：发一次受控最小推理探针并记录证据（30.0s）
- 成功证据：探针返回 200 且产生 >=1 token
- 失败与补偿：探针失败 → 回落 RESIDENT/DEGRADED，不得报 READY
- 崩溃恢复：重启后重新探针
- 测试：test_resident_is_not_inference_ready

### `unload` → UNLOADING

- 来源状态：FAILED, INFERENCE_READY, RESIDENT, UNKNOWN, UNLOADED
- 发起者：控制平面 model.unload / 空闲卸载
- 前置条件：无有效推理租约（有效租约存在返回 BUSY）；fencing_token 有效
- 动作与超时：调用 STRATA 卸载模型资源（不关 Server）（120.0s）
- 成功证据：status.resident == false 或 service 端口已释放
- 失败与补偿：卸载失败 → 保持 UNLOADING 重试，超时 → FAILED
- 崩溃恢复：UNLOADING 中崩溃 → UNKNOWN，核对引擎进程与租约
- 测试：test_unload_does_not_stop_server

### `unloaded` → UNLOADED

- 来源状态：UNLOADING
- 发起者：Model Lifecycle
- 前置条件：驻留证据为假
- 动作与超时：释放 model instance 与推理租约残留（5.0s）
- 成功证据：status.resident == false
- 失败与补偿：残留 → 保持 UNLOADING
- 崩溃恢复：核对 status 与进程
- 测试：test_unload_does_not_stop_server

### `fail` → FAILED

- 来源状态：INFERENCE_READY, LOADING, LOAD_REQUESTED, RESIDENT, UNKNOWN, UNLOADING, WAITING_FOR_RESOURCE
- 发起者：任何组件健康探针
- 前置条件：失败证据非空（探针失败/超时/租约被拒）
- 动作与超时：记录失败原因（0.0s）
- 成功证据：失败原因非空
- 失败与补偿：保留现场
- 崩溃恢复：FAILED 允许重新 request_load 或 unload
- 测试：test_resident_field_missing_is_unknown

### `unknown` → UNKNOWN

- 来源状态：INFERENCE_READY, LOADING, LOAD_REQUESTED, RESIDENT, UNLOADING, WAITING_FOR_RESOURCE
- 发起者：崩溃恢复 / 证据缺失
- 前置条件：恢复/证据缺失事件已发生且原因可记录
- 动作与超时：记录 UNKNOWN 与待核对原因（0.0s）
- 成功证据：状态落盘
- 失败与补偿：禁止自动推断 READY
- 崩溃恢复：核对 status.resident 与模型身份后转 RESIDENT/UNLOADED/FAILED
- 测试：test_resident_field_missing_is_unknown
