# ADR-004 生命周期：Server / Model 双状态机正交建模

- 状态：已采纳
- 日期：2027-01-01
- 关联：规范 §7；ADR-009、ADR-011

## 问题背景

V1 单一 `status` 语义混谈三件事：STRATA 进程在否、`status.resident` 真否、能否推理；`merged_models` 把 resident 直接塞进模型列表（线上 A L444/L452），插件判 `resident===true`（index.js:215）而文档/CLI 另有 `value=='loaded'` 口径（A1 不一致项 #2）。规范 §7 要求双状态机且每转换有契约。

## 决策

1. 两台状态机按 §7.1/§7.2 建模，互不隐含：
   - Server FSM：`STOPPED → STARTING → SERVER_READY → STOPPING → STOPPED`；异常 `FAILED → RECOVERING → {STARTING|STOPPED}`。
   - Model FSM：`UNLOADED → LOAD_REQUESTED → WAITING_FOR_RESOURCE → LOADING → RESIDENT → INFERENCE_READY → UNLOADING → UNLOADED`。
2. **`status.resident == true` 且模型身份匹配是进入 RESIDENT 的唯一成功证据**；字段缺失/身份不符 → `UNKNOWN/DEGRADED`，禁止猜测 READY。SERVER_READY 不推进 Model FSM；模型 UNLOADED 不要求 Server STOPPED。
3. 每条边登记七元组（§7.3：触发事件与发起者 / 前置条件含资源租约 / 动作与超时 / 成功证据与 revision / 失败与补偿 / 崩溃 reconcile / 测试锚点），落在 `lifecycle/transitions.py` 声明式表 + `docs/lifecycle-matrix.md`（阶段 C 交付）；状态机引擎拒绝表外转换。
4. INFERENCE_READY 判据：受控 1-token 探针成功（限频与非干扰约束见 ADR-009），与 RESIDENT 分列展示。
5. 健康聚合（§7.5）：`HEALTHY / DEGRADED / UNAVAILABLE` 仅为汇总视图，保留底层原始状态与转换原因，聚合值不得覆盖组件状态。

## 考虑过的替代方案

- 合并为一台状态机：resident 与服务进程耦合，重启 Server 会被误判"模型已卸载"——与 V1 状态错乱事故模式同源，否。
- 引入 python-transitions 库：新依赖换少量样板，违反 stdlib-only（ADR-012），否。

## 取舍与副作用

- 展示层需同时投影两台状态机 + 聚合健康：V1 心跳 17 键契约经兼容映射满足（ADR-011），新字段只增不改名。
- 状态机表驱动使新增状态（如 PAUSED）成本集中在矩阵一处。

## 验证方法

G3：全矩阵转换测试（合法边通过、非法边拒绝、resident 缺失→UNKNOWN）；G5/实机 §17.3：分别核验 SERVER_READY、resident、INFERENCE_READY 三态时序差并留证。

## 重新评估条件

STRATA 若原生提供分阶段就绪回调（替代轮询采样），LOADING→RESIDENT 边的超时与 reconcile 策略重估。
