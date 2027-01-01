# ADR-003 机器级 GPU 协调：租约 + fencing token

- 状态：已采纳（跨会话拓扑标记"待实测，未过前不支持"）
- 日期：2027-01-01
- 关联：规范 §6；ADR-001、ADR-005

## 问题背景

V1 的 GPU 互斥靠进程内状态 + llama 侧 peer_autostop 脚本互敲（A2：llama 实体已死，机制悬空）。本机 RTX 3080 10240MiB 被 STRATA、ComfyUI 等共享，双守夜人并存是规范明确拓扑（§17.3）。

## 决策

1. 单协调域 `gpu-group-0` = 本机全部 CUDA 设备。协调器 `resources/` 作为守夜人进程内模块实现，**租约状态外置为文件权威**（`runtime/gpu/`），使任何守夜人进程按同一协议申请——协调域跨进程、仲裁逻辑进程内。
2. 租约记录按规范 §6.2 字段：`resource_group / owner_id / model_key / lease_generation / fencing_token / acquired_at / heartbeat_at / expires_at / process_identity{pid, creation_time, executable_path, cmdline_digest}`。
3. **fencing_token 用持久单调计数器**（`runtime/gpu/fence.ctr`，授予即 +1，永不复用）；生效中的生命周期动作必须携带当前 token，申请路径与执行路径双重校验，旧 token 一律拒绝。
4. 租约过期 ≠ GPU 已释放：接管前必须按 `process_identity`（PID+创建时间双核验）确认旧进程已退出，否则 QUARANTINE——拒绝新申请并告警。
5. 崩溃恢复：守夜人重启后本地租约缓存全部作废，必须重新申请（§6.2 明文）。
6. 准入控制输入：config 新增 `gpu_admission.peak_reserve_mib`（按模型量化档显式声明，替代瞬时空闲显存拍脑袋）+ nvidia-smi 采样 + 无法识别的外部占用 → 保守拒绝/延迟/人工确认（§6.2）。
7. Named Mutex（ctypes CreateMutexW，`Local\` 命名空间）只保护 `runtime/gpu/` 文件的毫秒级临界区；**跨 Windows 账户/会话的协调域拓扑实测通过前明确标为不支持**（本机现状守夜人跑在用户交互会话，阶段 C 统一账户后复测，此前 G6 对应子项记 BLOCKED）。
8. 协调器不可用 → 拒绝新模型启动与切换；已运行推理在安全策略下继续（§6.3），无"故障放行"旁路。

## 考虑过的替代方案

- 仅 Global Mutex + 显存空闲探测：瞬时空闲显存在 ComfyUI 波动期假阳性 → 双重授权，违反 §17.3，否。
- 独立协调守护进程：违反 §2.4 轻量部署且新增自身故障域——外置文件状态 + 重仲裁达成同等跨进程语义。

## 取舍与副作用

- 文件租约有毫秒级竞态窗口：mutex 临界区 + `os.replace` 原子改名 CAS 双重收口。
- llama 未来复活必须实现同一协议；peer_autostop 降级为"可选能力、默认关闭"（A3 §5）。

## 验证方法

G6 全项 + 实机 §17.3：双客户端并发申请仅一授权；旧持有者挂起-复活注入后其操作被 fencing 拒绝；Coordinator 重启后新申请走 WAL 重放判定；模拟协调器不可用不放行启动。

## 重新评估条件

多 GPU 分区需求（拆设备子组）；或跨机协调成为刚需时，本 ADR 声明的"不支持拓扑"需重新设计。
