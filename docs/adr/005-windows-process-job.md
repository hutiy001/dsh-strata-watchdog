# ADR-005 Windows 进程管理：Job Object + 进程身份核验

- 状态：已采纳
- 日期：2027-01-01
- 关联：规范 §8；ADR-003

## 问题背景

V1 用 `psutil.process_iter` 按名字+命令行匹配杀 strata.exe/python.exe 子树（线上 A `_kill_tree` 一带逻辑，A1 §27），有 PID 重用与误杀风险；守夜人重启后对旧子进程无归属，靠端口探测收养。规范 §8 点名 Job Object。

## 决策

1. `lifecycle/process.py` 用 ctypes 调 `CreateJobObjectW / AssignProcessToJobObject / QueryInformationJobObject / OpenProcess`，不引入 pywin32。
2. 启动 STRATA 子进程树时挂入 Job；**不设 KILL_ON_JOB_CLOSE**（守夜人崩溃不得连坐杀正在推理的 STRATA）。Job 命名 `Global\DSH-StrataWatchdog-{instance_guid}`，守夜人重启后按 `runtime/adopt.json` 记录的 guid `OpenJobObjectW` 重挂，实现跨重启归属。
3. 进程身份四元组：`pid + creation_time + executable_path（规范化）+ cmdline_digest`，任一不符即不认定（防 PID 重用）。终止只允许针对该身份核验通过的树，禁止按进程名批量杀。
4. Job Object 关闭策略显式声明：仅当**主动 stop 命令**路径调用 `TerminateJobObject`；崩溃恢复路径逐个身份核验后再决定收养/终止，不确定身份一律不杀（§8）。
5. 停止完成判据五查（§8）：Server 进程、引擎子进程、端口释放、GPU 租约回收、状态快照更新；显存不要求绝对归零，但差值超过 config 阈值（默认 512 MiB）记 WARN 并附 nvidia-smi 证据解释环境波动。
6. 计划任务要求（§8/§17.2）：账户 SYSTEM 或用户显式声明、BootTrigger+LogonTrigger 双触发、WorkingDirectory 必设、ExecutionTimeLimit 取消（V1 为 72h 强杀，A2 §5）；`install-watchdog.ps1` 相应改写（阶段 G）。

## 考虑过的替代方案

- WMI 事件订阅跟踪子进程：延迟高、System 权限面大，否。
- 父进程即守夜人、靠进程树自然死亡：无法满足"守夜人重启不连坐"，否。
- KILL_ON_JOB_CLOSE 简化清理：牺牲崩溃存活语义，明确否决。

## 取舍与副作用

- Global\ 命名对象需创建者有权限；当前用户会话验证可建，SYSTEM 下同样可用；若受策略限制则退化为"记录子进程四元组 + 逐个收养"，功能不缺失。
- ctypes 绑定增加约 150 行平台代码，可测（G5 用 dummy 子进程矩阵）。

## 验证方法

G5 + §16.1 故障注入：杀守夜人留 STRATA → 重启后按 job/身份收养不重复启动；模拟 PID 重用（短生命周期进程占同名 PID）不误杀；`10×start/10×stop`（§17.3）无残留。

## 重新评估条件

Windows 10 21H2 以下环境占比出现（Job 嵌套语义差异）；或 STRATA 官方提供进程托管接口。
