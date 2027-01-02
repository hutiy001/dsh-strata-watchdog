# §17 实机验收台账（STRATA Watchdog V2.1）

> 依据：《DSH_STRATA_Watchdog_V2.1_Final_Architecture_Baseline_实施与实机验收规范》§17。
> 规则（G10）：逐项证据记录；**未执行的测试不得标 PASS；Mock 结果不得冒充真实 GPU/STRATA 实机结果**。
> 状态口径：PASS / FAIL / BLOCKED（写明阻塞条件）/ NOT RUN。
> 环境：见 [acceptance-17.1-environment.md](acceptance-17.1-environment.md)。

## 17.1 环境记录 — PASS（2027-01-02 08:43）

已采集：OS/账户/计划任务/Python、STRATA 版本路径模型标识启动参数、GPU 型号驱动显存、
V1 commit(fb7fbef)/V2 HEAD(2b28f18)/端口与资源组配置。见上表链接文件。

## 17.2 安装、自启动与迁移

| # | 条目 | 状态 | 证据/备注 |
|---|------|------|-----------|
| 2.1 | 备份 V1 配置、runtime、日志、历史归档、计划任务定义和版本信息 | NOT RUN | 待安装窗口执行（ps-scripts 产物 backup_upgrade_rollback.ps1） |
| 2.2 | 全新安装 V2；检查路径空格、非 ASCII 路径、端口、权限和依赖 | PARTIAL | 路径实测（2027-01-02）：`%TEMP%\wd 路径 测试\技能 strata-local-autopilot`（含空格+中文）install-watchdog-bom.ps1 EXIT=0（包树 49 .py/10 子包、py_compile、可导入性、config.json 生成全部过），verify-deploy-parity EXIT=0；ASCII 临时路径此前同测通过。端口占用回落：见 5.2。**全新机器依赖安装、真实权限不足场景：NOT RUN** |
| 2.3 | 验证计划任务账户、登录类型、会话、环境变量和 GPU 访问 | NOT RUN | 需真实迁移窗口 |
| 2.4 | 重启 Windows、注销/重新登录等目标场景下验证启动和恢复 | NOT RUN | 需重启机器（用户窗口） |
| 2.5 | 执行 V1 升级；验证工具接口、配置、历史数据和共享路径；失败时验证回滚 | NOT RUN | 需安装窗口 |

## 17.3 生命周期与 GPU

| # | 条目 | 状态 | 证据/备注 |
|---|------|------|-----------|
| 3.1 | 分别确认 SERVER_READY、status.resident 和 INFERENCE_READY | NOT RUN | 需真实 STRATA 引擎 |
| 3.2 | 连续 10 次 start、10 次 stop；确认无重复实例、残留进程或状态错乱 | NOT RUN | 需真实引擎；仿真布局已完成 1×start/stop 冒烟（app 层单测+部署布局仿真） |
| 3.3 | 执行空闲卸载；确认无活动 Inference Lease 后才允许卸载 | NOT RUN | 需真实引擎 |
| 3.4 | 检查 Job Object 管理的进程树、引擎退出、端口释放和 GPU 显存变化 | NOT RUN | 需真实引擎 |
| 3.5 | 与另一守夜人双向切换；注入旧租约持有者恢复，确认 fencing 生效且不双重授权 | NOT RUN | 需两个真实守夜人（strata+llama）窗口 |
| 3.6 | 模拟 Coordinator 不可用，确认不会错误放行新的模型启动 | NOT RUN | 可在仿真布局做进程级模拟 |

## 17.4 推理、SSE 与上下文

| # | 条目 | 状态 | 证据/备注 |
|---|------|------|-----------|
| 4.1 | 普通文本、多轮对话、工具调用、长文本和并发请求 | NOT RUN | 需真实模型 |
| 4.2 | 长时间 SSE，确认实时 chunk、首 chunk 延迟、客户端断开和上游清理 | NOT RUN | 需真实模型 |
| 4.3 | 推理期间触发空闲条件，确认不会卸载；Proxy 崩溃后核查上游活动状态 | NOT RUN | 需真实模型 |
| 4.4 | 构造接近上下文上限的真实会话，检查 Token 统计、摘要质量、归档和召回 | NOT RUN | 需真实模型（与 phase-H-perf 同窗口） |
| 4.5 | 在压缩事务各阶段进行故障注入，确认原文可恢复、Manifest 不指向不完整版本 | NOT RUN | 五点位 kill 注入需真实 WAL 目录 |

## 17.5 恢复、安全与容量

| # | 条目 | 状态 | 证据/备注 |
|---|------|------|-----------|
| 5.1 | 分别终止 Supervisor、STRATA Server 和引擎，验证识别、恢复或安全停止 | PARTIAL | 进程级仿真（test_acceptance_s17_sim, commit f61eff1）：Application 子进程硬杀后新实例恢复——残留 STARTING/LOADING→FAILED/UNKNOWN 不跳 READY✓、干净 STOPPED→恢复 STOPPED/UNLOADED✓、admin token 跨重启一致✓。真实引擎/Supervisor 终止：NOT RUN |
| 5.2 | 模拟端口占用、模型加载失败、GPU 显存不足、状态/配置损坏和权限不足 | PARTIAL | 端口占用：部署布局仿真实测（WinError 10013，V2 装配失败→回落 V1，无双重绑定）✓；配置损坏：test_app_bootstrap 坏配置抛异常 ✓；其余 NOT RUN |
| 5.3 | 验证非授权来源不能执行管理命令；验证敏感信息脱敏 | PASS（仿真布局） | test_acceptance_s17_sim（f61eff1）：真实 HTTP 往返——无 token 401/错 token 401/对 token 200/命令提交 202 且可查✓；回环门禁拒非回环来源✓；snapshot() 与审计 JSONL 均不含 token✓。**注意：本条在仿真布局闭环（门禁逻辑与传输层为真实代码路径）；非回环真实来源实测仍待实机窗口** |
| 5.4 | 模拟磁盘空间不足和日志目录不可写，确认状态安全、容量保护和告警 | NOT RUN | |
| 5.5 | 记录每项测试的时间、环境、操作、预期、实际、日志/证据和结论 | 持续 | 本台账即载体 |

## 附：仿真验收发现的真 bug（已修复）

- **admin hooks 缺失**（commit f61eff1 修复）：`watchdog/app/application.py` 装配 AdminConfig 时未接 status/health/leases 回调，带合法 token 访问 `/admin/v2/status` 返回 404（端点死路）。§17.5.3 验收测试抓出。修复后 hooks：status=StatusService.snapshot()+数据面快照，health=LifecycleService.health()，leases=数据面租约快照。
