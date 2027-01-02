# ADR-002 Control Plane / Data Plane 分离与管理通道

- 状态：已采纳
- 日期：2027-01-01
- 关联：规范 §2/§5.1；ADR-006、ADR-010

## 问题背景

V1 单进程单监听（0.0.0.0:11500）同时承载推理代理与管理语义（启停由文件+请求触发、/v1/models 探针带管理副作用，线上 A L1857-1866）。规范要求管理故障不得阻塞既有推理流。

## 决策

1. **进程内双平面、双监听**（仍是模块化单体，符合 ADR-012）：
   - Data Plane：沿用 127.0.0.1:11500 代理（默认从 0.0.0.0 收回环，迁移策略见 ADR-010）。
   - Control Plane：新增 Management API 监听 **127.0.0.1:11502**，独立路由、独立线程、独立认证。
2. **通道选型：HTTP-over-loopback 先行；Named Pipe 列为阶段 G 实测评估项。** 规范 §5.1 要求"优先评估 Named Pipe 并实测 DSH Node.js 运行环境、计划任务账户、会话和 ACL"。ctypes 可实现 pipe server（CreateNamedPipeW + SDDL），但 DSH 插件 Node 侧跨会话连接 SYSTEM 创建的 pipe 的 ACL 行为未实测，且当前计划任务是 InteractiveToken/仅登录触发（A2 §5），跨会话命名空间风险高。HTTP 回环 + Bearer 随机令牌在 Python/Node 双侧零依赖可用，V2.1 先落地；协议层抽象 `CommandChannel` 允许后续增加 pipe 传输，阶段 G 实测通过则补充为可选通道。
3. 认证与防护：`runtime/admin.token`（64 hex 随机，DACL 仅当前用户+SYSTEM），`Authorization: Bearer` 常量时间比较，请求体上限 1 MiB，管理操作全量审计事件。
4. 数据平面读生命周期/租约状态走**进程内受控接口**（模块函数 + 不可变快照），禁止同步调用 Management API；推理路径零管理耦合。

## 考虑过的替代方案

- 仅 Named Pipe：DSH Node `net.connect('\\\\.\\pipe\\…')` 理论可行，但"未实测不得宣告适用"，当前证据不足以作为唯一通道。
- 管理复用 11500 加路由前缀：认证边界与请求体上限无法干净隔离，管理 handler 异常会拖住 relay 线程，否。
- Windows 服务 + SCM 控制接口：把管理面绑死在 SCM 语义上，插件侧不可编程查询，否。

## 取舍与副作用

- 多一个监听端口（11502）与令牌文件；纯回环不扩大防火墙面。
- 双平面同进程：进程级故障共域——接受，规范默认单机；分进程的故障域收益不抵部署复杂度（§2.4）。

## 验证方法

- G4：未授权/错令牌/超体/非回环来源的管理请求全部 401/403/413。
- 实机 §17.5：非授权来源不能执行管理命令。
- 阶段 E 注入测试 `test_admin_stall_not_blocking_relay`：管理面挂起时既有 SSE 流不中断。

## 重新评估条件

DSH 提供官方跨会话 IPC 时重估 pipe；出现多机/远程管理需求时重估进程拆分（届时必须显式安全配置，§5.1）。
