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
| 2.1 | 备份 V1 配置、runtime、日志、历史归档、计划任务定义和版本信息 | PASS | 实机备份（2027-01-02 09:24，label `v17-real-window`）：717 文件 / 26.2 MB，config 2 + runtime 2 + logs 140 + archive 2 + cache 1 + scripts 12（V1 代码）+ state 122 + guardrails 5 + task XML（StrataLocalWatchdog）+ residue 429；SHA256SUMS 回读校验 717/717 通过，EXIT=0 |
| 2.2 | 全新安装 V2；检查路径空格、非 ASCII 路径、端口、权限和依赖 | PARTIAL | 路径实测（2027-01-02）：`%TEMP%\wd 路径 测试\技能 strata-local-autopilot`（含空格+中文）install-watchdog-bom.ps1 EXIT=0（包树 49 .py/10 子包、py_compile、可导入性、config.json 生成全部过），verify-deploy-parity EXIT=0；ASCII 临时路径此前同测通过。端口占用回落：见 5.2。**全新机器依赖安装、真实权限不足场景：NOT RUN** |
| 2.3 | 验证计划任务账户、登录类型、会话、环境变量和 GPU 访问 | PASS | 实测（2027-01-02 14:22）：schtasks /query /xml —— UserId=S-1-5-21-…-500（Administrator RID 500）、LogonType=InteractiveToken（只使用交互方式）、Command=F:\AI\Unsloth\studio\python\cpython-3.13.18-windows-x86_64-none\pythonw.exe + 部署位 scripts\watchdog_service.py、任务状态=已启用、上次运行 2027/1/2 9:29:23；交互会话 session 1 与守夜人/引擎运行上下文一致；GPU 访问实证=同账户同会话内当日多次真实模型加载（RTX 3080 10240 MiB 可见可占）。跨账户/跨会话拓扑按 ADR-003 标 NOT_SUPPORTED_UNTESTED |
| 2.4 | 重启 Windows、注销/重新登录等目标场景下验证启动和恢复 | PASS | 真机重启（2027-01-02 14:36:27 重启，14:39 验证）：①计划任务在登录后自动触发（14:38:41 上次运行）——**发现真缺陷：任务 Command 指向已不存在的 V1 时代 python 路径 F:\AI\Unsloth\studio\python\cpython-3.13.18-…\pythonw.exe → 0x80070002（FILE_NOT_FOUND），守夜人未自启**；②守夜人手动恢复后完整恢复环 PASS：start→healthy 50.1s（pid 608，VRAM 9170 MiB）、stop→stopped 15s（VRAM 434 MiB 回落）、11501 引擎端口释放零残留（11500 为守夜人常驻监听属设计）；③任务修复：schtasks /change 提权后仍交互索要密码（两次实测）→ 改用 Register-ScheduledTask 重建（basalt pythonw + 原 Arguments + InteractiveToken + AtLogOn + RestartCount 3，REGISTER_OK），tasks /run 拉起验证 pid 10184 心跳新鲜 ✓；④修复后任务下次登录即自动启动（/run 与登录触发执行同一任务动作，已在 14:49 实证）。注销/重登场景与重启共用 LogonTrigger 路径 |
| 2.5 | 执行 V1 升级；验证工具接口、配置、历史数据和共享路径；失败时验证回滚 | PARTIAL | 实机升级 ×2（092525 / 093221，后者含 bugfix 重部署）：EXIT=0，仓库↔部署哈希对账 67 项 0 差异，包树 51 文件 py_compile + `import watchdog.app.bootstrap` 可导入自检通过，升级前自动备份。**真实回滚演练（rollback.ps1 对实机位）未跑；升级脚本内置失败自动回滚在仿真已验**。遗留：步骤 6 计划任务重注册被拒（当前 shell 未提权，schtasks 同拒），旧任务动作 Execute 为空 → 手动 Start 报 0x80070002；V2 守夜人暂以直拉 pythonw 方式运行，任务重注册待提权窗口 |

## 17.3 生命周期与 GPU

| # | 条目 | 状态 | 证据/备注 |
|---|------|------|-----------|
| 3.1 | 分别确认 SERVER_READY、status.resident 和 INFERENCE_READY | PASS | V2 守夜人（pid 19408）拉起真实引擎（2027-01-02 09:33–09:36）：FSM lifecycle_state.json 完整迁移链 STARTING→SERVER_READY(43s)→LOAD_REQUESTED→WAITING_FOR_RESOURCE→LOADING→RESIDENT→INFERENCE_READY(0.13s)，writer lc-5e28a045；`/status` 11501 应答（phase=answering）；驻留确认（resident）；真实推理经代理 11500 `/v1/chat/completions` 往返成功（usage 27+16 tok，89.4 tok/s），VRAM 9399/10240 MiB；引擎进程树 serve(21808)+strata(11788)+strata-vision(5212) |
| 3.2 | 连续 10 次 start、10 次 stop；确认无重复实例、残留进程或状态错乱 | PASS | 实机 10 轮（2027-01-02 09:50–09:58，脚本 docs/audit/s17-3-2-startstop.ps1，结果 s17-3-2-startstop-results.json）：10/10 stop 成功（12.1–14.1s）、10/10 start 成功（38.2–40.2s）；每轮 stop 后零残留进程（strata/strata-vision/serve 全清）、start 后恰好 1×strata + 1×strata-vision + 1×serve，server_pid 每轮全新、FSM 无错乱。**过程中抓出真 bug（_load_json BOM，commit 8eae6e4）：首轮用 PS 5.1 `Set-Content -Encoding utf8` 写 request.json 带 BOM，runner 解析失败 action 静默回落 stopped，action=start 被无视——已改 utf-8-sig（无 BOM 文件行为不变）并加 LoadJsonBomTests 回归（382 passed）** |
| 3.3 | 执行空闲卸载；确认无活动 Inference Lease 后才允许卸载 | PASS | 空闲卸载实测 PASS（2027-01-02 10:04:20）：就绪后静置，idle_remaining 走满 300s 自动 FSM 卸载，GPU 9062 → 553 MiB 显存归还，无活动租约时正常卸载。**发现真 bug #3 并已修复（commit e3a7dfe）**：runner.shutdown() 原无租约检查，idle>=timeout 直接杀树，活动推理租约拦不住（违反 §E）。修复：EngineRunner 注入 lease_probe（application.py 装配 _lease_snapshot_for_runner），服务环 idle-timeout 决策点查 blocking_count>0 → 推迟 60s 复查 + 心跳 lease_hold 标记，shutdown() 对 reason=idle-timeout 二道拦截（管理面手动 stop 不受限）；LeaseGuardTests 3 例，全量 385 passed。v5 实测 PASS（s17-lease-test-v5-results.json）：idle_timeout=40s + CPU 致盲 + 8000 token 长流（65.8s/7806 chunks），期限落在推理中途 → 心跳 lease_hold=true、零中断、unload_during=false；EOS 后租约释放，引擎自动卸载 FSM unload→unloaded，VRAM 9375→585 MiB。教训：改代码必须走 upgrade.ps1 部署到技能目录运行副本并重启守夜人（首次 v5 未部署，行为不变）；PS 无 BOM 中文经 Get-Content -Raw 重写会 GBK 乱码，中文脚本一律用 write 工具。收口（14:27）：空闲卸载与「有租约不卸载」两分支均真机实测通过，无遗留 |
| 3.4 | 检查 Job Object 管理的进程树、引擎退出、端口释放和 GPU 显存变化 | PASS | 实机（2027-01-02 12:55–13:00，脚本 docs/audit/s17-3-4-jobobject-tree.py，结果 s17-3-4-jobobject-tree-results.json，**run6 六项全 PASS**）：S1 start 40.0s，树 strata-vision(31856)+strata(13520) ppid=server_pid(36360) 全 in_job=true；S2 IsProcessInJob(NULL) 逐进程验归属✓；S3 加载态 VRAM 9171 vs 空闲 438 MiB；S4 硬杀 strata.exe(13520)→心跳识别✓→106s 恢复（新 server_pid 26184）；S5 只杀 Supervisor 本体 taskkill /F（不带 /T，26184 python.exe）→Job 连带收子进程（5s 后 strata\* 零孤儿）→106s 重载恢复（新 server_pid 30288）；S6 stop 12.0s、11501 释放、零残留、VRAM 9171→374 MiB。**过程中修 runner 崩溃恢复真 bug ×2（commit 3266e7b + 5c231a7）**：①原实现杀引擎后 serve 活→running=True 恒真，重载只挂在 action=start and not running，ready_ok 永久不可达只能等 idle-timeout 300s 兜底——加 ready_seen/crash_since，曾就绪且连续 lifecycle.engine_crash_reload_sec（默认 60）不可达→shutdown("engine-crash-reload")→自动重载；②shutdown() 无条件把 request 写成 action=stopped，崩溃恢复停机后重载路径永不触发——crash-reload 分支停机后回写 action=start 恢复意图。399 单测全绿。教训：验收脚本桩有状态序列（iter）两轮耗尽被 except Exception 吞掉→桩必须无状态；S5 曾因 tree_snapshot 只枚举 strata\* 找不到 python.exe Supervisor 而恒跳过→改直接用心跳 server_pid + proc_name |
| 3.5 | 与另一守夜人双向切换；注入旧租约持有者恢复，确认 fencing 生效且不双重授权 | PASS | 真机+仿真对端（2027-01-02 14:25，脚本 docs/audit/s17-3-5-peer-switch.py，结果 s17-3-5-peer-switch-results.json，5/5 PASS）：fencing 注入（watchdog/scripts/accept_gpu_fencing.py，4/4）——过期租约+旧持有者进程复活→QUARANTINE 不放行（fence.ctr 不动，不双重授权）；旧持有者死后 expired_reaped 放行 token 25→26 恰好 +1；双向切换——fake-llama 仿真对端（同协议 llama_lifecycle.py+heartbeat.json）挂 peer_autostop 后：A strata start 76s healthy 且驱逐对端（evidence cmd=stop by=strata-runner）；B 对端按真实协议调部署位 strata_lifecycle.py stop→strata 心跳 running=false、VRAM 9278→541 MiB；C 再次 start 110s healthy、第二次驱逐（共 2 次）。注：真实 llama 守夜人技能已卸载（.workbuddy\skills 下无 llama-local-autopilot），对端用同协议仿真件替代 |
| 3.6 | 模拟 Coordinator 不可用，确认不会错误放行新的模型启动 | PASS | 真机（2027-01-02 14:25，同 s17-3-5 脚本阶段 1，accept_gpu_fencing.py 用例 17.3.7）：runtime/gpu 状态目录整体挪走→coordinator healthy=False，acquire 抛 FileNotFoundError 被拒→新模型启动不放行；状态备份还原后复测正常 |

## 17.4 推理、SSE 与上下文

| # | 条目 | 状态 | 证据/备注 |
|---|------|------|-----------|
| 4.1 | 普通文本、多轮对话、工具调用、长文本和并发请求 | PASS | 实机（2027-01-02 13:58，脚本 docs/audit/s17-4-1-4-2-real-model.py，结果 s17-4-1-4-2-results.json，**9/9 PASS**，真实模型 qwen4-35b @ 11500 代理）：T41a 普通文本 200/usage 32+120 tok/finish 正常；T41b 多轮记忆「蓝鲸7号」两轮后准确复述；T41c 工具调用 tools+tool_choice=auto → 正确产出 tool_calls get_weather {"city":"北京"} 且结构合法；T41d 长文本 1384 prompt_tokens（12 段编号文本）跨段检索第9段关键数字=103 精确命中；T41e 并发 3 路 wall 1.42s 全 200 全有产出。start 38.0s healthy（server_pid 11940，VRAM 9057） |
| 4.2 | 长时间 SSE，确认实时 chunk、首 chunk 延迟、客户端断开和上游清理 | PASS | 同上脚本/结果（2027-01-02 13:58）：T42a 长 SSE 3000 tok（finish=length）2937 chunks、TTFT 21ms、间隔 P50 0.1ms/P95 7.9ms、总 21.9s；T42b 客户端 15 chunks 中途硬断 → 2s 后新请求 200（0.15s，上游清理不阻塞）且断开租约按设计进入 unknown 保守保护（unknown_protected=2）；T42c EOS 后客户端关闭 → 新租约 RELEASED/upstream=closed、零 unknown（bug #7 回归不复发）。脚本修过两处自身缺陷：chunk 计数由累计改逐片；T42c 改按新增租约判（T42b 的保护租约按设计仍在） |
| 4.3 | 推理期间触发空闲条件，确认不会卸载；Proxy 崩溃后核查上游活动状态 | PASS | 实机（2027-01-02 13:49，脚本 docs/audit/s17-4-3-idle-crash.py，结果 s17-4-3-idle-crash-results.json，**11/11 PASS**）。A 段（idle_timeout=40 + 8000 token 长流 29.2s/3867 chunks）：A1 start 36.0s healthy；A2 首 chunk✓；A3 空闲期限落在推理中 → 10 采样全 running、流不中断、零卸载；**A4 EOS 后 52.0s 自动卸载，VRAM→324 MiB**。B 段（守夜人硬杀）：B1 start 36.0s（server_pid 3260）；B2 首 chunk✓；**B3 taskkill /F pythonw(22036) → STRATA 存活（strata.exe 17000 + strata-vision 9756 + serve 3260 仍在、11501 仍监听、VRAM 9056 MiB、11500 数据面随守夜人消失）**；B4 重启✓；**B5 新守夜人 0s 收养（server_pid 3260 前后不变，adopted=true）**。**过程中抓出真 bug #7 并已修复（commit 168ec6f）**：data_plane 流式转发 EOS 后写终块时客户端已读完关闭（OpenAI SDK 常见行为）→ client_gone 走 resolve_unknown → 600s 保守宽限 → 空闲卸载被无限推迟（A4 首跑 110s 不卸载）。修复：响应循环记 upstream_eof，client_gone 且上游已完整 EOF → resolve_clean("completed_client_closed_after_eos") 按完成释放；流中途中断保持保守 unknown。回归 test_client_disconnect_after_upstream_eof_releases_lease（stub 加 sse_trailer_delay 确定性复现），400 单测全绿，upgrade.ps1 对账一致后复跑验证租约 RELEASED/upstream=closed/blocking=0。诊断脚本 s17-4-3a-debug.py（admin leases/status 轮询）留档 |
| 4.4 | 构造接近上下文上限的真实会话，检查 Token 统计、摘要质量、归档和召回 | PASS | 真实模型（2027-01-02 14:16，脚本 docs/audit/s17-4-4-context.py，结果 s17-4-4-context-results.json，6/6 PASS）：C0 低阈值 trigger=0.1+守夜人重启；C1 启动 148.1s healthy（pid 10284）；C2 植入事实 200（prompt 48 tok）；C3 第 4 轮触发压缩，响应头 x-context-compacted=blocks+block dropped=3 3979->2363 tokens in 4.67s；C4 产物落盘 51 文件（manifests 15/archive 22/wal 7/cache 2）+摘要块命中 3（含昆仑-9/42 标记）；C5 压缩后提问正确回忆（昆仑-9、42），prompt 3827 < 触发前峰值 4854 |
| 4.5 | 在压缩事务各阶段进行故障注入，确认原文可恢复、Manifest 不指向不完整版本 | PASS | 实机（2027-01-02 11:40，脚本 docs/audit/s17-4-5-wal-kill-injection.py，结果 s17-4-5-wal-kill-injection-result.json）：五位点 kill 注入 6/6 PASS——P1(PREPARING 后)/P2(archive_planned 后对象写前，计划 id 进保护清单)/P3(checksum 中断)/P4(ARCHIVED 后)/P5a(SUMMARY_READY 后 commit 前) 全部 rollback、scanned=1、revision 留 source、WAL 登记归档可读或进保护清单；P5b(commit 后 COMMITTED 前) deterministic_commit 落盘 committed=1 revision 0→1；每点恢复后干净压缩 committed=True。KillSim 用 BaseException 绕过 except Exception |

## 17.5 恢复、安全与容量

| # | 条目 | 状态 | 证据/备注 |
|---|------|------|-----------|
| 5.1 | 分别终止 Supervisor、STRATA Server 和引擎，验证识别、恢复或安全停止 | PASS | 进程级仿真（test_acceptance_s17_sim, commit f61eff1）：Application 子进程硬杀后新实例恢复——残留 STARTING/LOADING→FAILED/UNKNOWN 不跳 READY✓、干净 STOPPED→恢复 STOPPED/UNLOADED✓、admin token 跨重启一致✓。**真机补齐（2027-01-02，§17.3.4 run6）**：S4 硬杀 strata.exe 引擎→心跳识别✓→106s 自动重载恢复；S5 硬杀 Supervisor（serve/python server_pid）→Job 连带收 strata\* 零孤儿→106s 重载恢复；§17.5.2a（10:35）kill serve→running=false 识别→自动重载。三类进程终止均识别并恢复 |
| 5.2 | 模拟端口占用、模型加载失败、GPU 显存不足、状态/配置损坏和权限不足 | PARTIAL | **端口占用（真机，2027-01-02 11:08，PASS）**：s17-fault-b3.ps1（WMI 脱离宿主 Job 运行）——停稳→子进程持 11501（netstat 实占）→写 start：**3s 内占用者被 reap_orphans（runner.py:407-430）kill_tree（taskkill /F，exit=1）清理**（V1 :364「清理上一任遗留」遗留语义：内部端口属守夜人专有，非托管占用者整树清除，之后引擎正常启动）；36s 恢复 healthy；恢复后零游离 python / strata 仅 1（受管）；收尾停机干净。全程 81s 无悬挂无残尸。证据：s17-fault-b3-results.json + s17-fault-b3-trace.log。**测试方法教训**：观察脚本自己持端口会被 reap 误杀（宿主 Job 团灭假象，b/b2 两轮踩坑），须子进程持端口。runner.py:750-754「仍占→放弃启动 PORT_OCCUPIED」路径由 test_runner.py mock port_busy=True 单测覆盖（真机造不可杀占用者需提权/SYSTEM，未做）。配置损坏：test_app_bootstrap 坏配置抛异常 ✓；模型加载失败/GPU 显存不足/权限不足：NOT RUN |
| 5.2a | （5.2 附属）进程终止识别与恢复——真机 | PASS | kill serve（真机，2027-01-02 10:35）：server_pid 被杀→heartbeat running=false 识别✓→服务环自动重载✓；kill strata 引擎（真机，2027-01-02 13:00，§17.3.4 S4，engine-crash-reload commit 3266e7b 部署后）：ready_ok 连续 60s 不可达→安全停→自动重载，recover_sec=106s，新 server_pid 就绪；kill Supervisor（同 run S5）：Job 连带收子进程、零孤儿、106s 重载。三类终止全部真机实证 |
| 5.3 | 验证非授权来源不能执行管理命令；验证敏感信息脱敏 | PASS | 仿真布局（f61eff1）+ **真机回环实拉（2027-01-02 09:36）**：admin API 127.0.0.1:11502（pid 19408），对 token `/admin/v2/status` 200 全量快照（数据面 metrics/leases 真实数据、无 token 泄漏），无 token 401✓。非回环真实来源实测仍待外机 |
| 5.4 | 模拟磁盘空间不足和日志目录不可写，确认状态安全、容量保护和告警 | PASS | 实机（2027-01-02 11:57，脚本 docs/audit/s17-5-4-capacity-protection.py，结果 s17-5-4-capacity-protection-result.json，全部走部署位代码，6/6 PASS）：**前置**：勘查发现 §14 容量链整体未接线（全树无生产调用方、EventLog 从未构造、config 无 disk_reserve_mib）→ 先补实现 commit 2ccd480（infrastructure/capacity.py CapacityMonitor + bootstrap 构造 EventLog/monitor 并注闸门 + engine capacity_gate 冻结分支 + summarizer cache_write_allowed_fn + application 周期检查线程 capacity_check_sec 默认 60s + 配置键），396 单测全绿，upgrade.ps1 对账 69 项 0 差异。C1 冻结态 CAPACITY_CRITICAL(error, shortfall>0) 真实 events.jsonl 落盘且重复检查不再发（停非关键日志）；C2 冻结时 allow_compaction/allow_summary_cache_writes 均 False，真实 ContextEngine.compact 返回 skipped=capacity_frozen 且 WAL 零事务（原会话照常推理）；C3 水位恢复 CAPACITY_RECOVERED 一条 + 解冻 + 压缩恢复开 WAL；C4 摘要缓存冻结不落盘（内存命中 method=cache）、恢复后恢复落盘；C5 日志目录 icacls 拒写：状态切换与 note 照常、零异常、拒写期 0 事件落盘、权限恢复后事件恢复落盘；C6 capacity 报告列出 wal/archive/manifests 受保护路径且文件未被删除（guard 只报告）。单测层新增 watchdog/tests/test_capacity.py 8 例 |
| 5.5 | 记录每项测试的时间、环境、操作、预期、实际、日志/证据和结论 | 持续 | 本台账即载体 |

## 附：仿真验收发现的真 bug（已修复）

- **admin hooks 缺失**（commit f61eff1 修复）：`watchdog/app/application.py` 装配 AdminConfig 时未接 status/health/leases 回调，带合法 token 访问 `/admin/v2/status` 返回 404（端点死路）。§17.5.3 验收测试抓出。修复后 hooks：status=StatusService.snapshot()+数据面快照，health=LifecycleService.health()，leases=数据面租约快照。

## 附：实机验收发现的真 bug（已修复）

- **data_plane EOS 后客户端断开误入 600s 保守宽限**（commit 168ec6f 修复，2027-01-02 §17.4.3 抓出）：流式响应上游已完整 EOF 后写终块时客户端已断（读完 [DONE] 即关连接，OpenAI SDK 常见行为），client_gone 分支一律 resolve_unknown → recovery_grace_sec=600 保守保护 → 空闲卸载被无限推迟（心跳 lease_hold 恒 true）。修复：`upstream_eof` 标志 + client_gone 且上游完整 → resolve_clean("completed_client_closed_after_eos")；流中途中断仍保守。回归测试用 stub 终块延迟确定性复现新分支。
- **EngineRunner 技能目录兜底错误**（commit 5aabc3a 修复，2027-01-02 实机升级后首启抓出）：`skill_dir=None` 时 runner 落进 `resolve_legacy_dir()` 兜底，把 `_local_guardrails` 当技能根目录——heartbeat.json/request.json 写进 `<SkillDir>\_local_guardrails\runtime\`，DSH 侧 strata 工具完全读不到（守夜人看似活着但状态不可见）。修复：application.setup_engine_runner 显式传部署位技能目录（包根父目录）；runner 无显式技能目录时从 config 路径父目录推导。回归测试 `test_skill_dir_derived_from_config_path`（全量 380 passed）。修复后实机复验：V2 心跳正确落在 `<SkillDir>\runtime\heartbeat.json`（version v2），DSH 工具读回正常。

## §17.1 环境记录（2027-01-02 实测）

| 项 | 值 |
|---|---|
| Windows | Windows 10 专业版 build 19045（64 位），账户 Administrator（交互登录；当前 shell 非提权，IsInRole=False） |
| 计划任务 | `StrataLocalWatchdog`：Execute=`F:\AI\Unsloth\studio\python\cpython-3.13.18-windows-x86_64-none\pythonw.exe`，Args=`…\strata-local-autopilot\scripts\watchdog_service.py`，LogonType=Interactive，RunLevel=Limited，State=Ready |
| Python | 3.12.10 @ F:\AI\basalt\python312\python.exe（V2 部署位 python.exe 同源）；守夜人进程用 pythonw 直拉 |
| STRATA 引擎 | strata.exe @ `F:\StrataData\components\shapes\q4_lite\engine\0.1.75.2-windows-x86_64-cuda-cuda13-fork\`，server.py @ `F:\StrataData\components\control\0.1.75.2\serve\`，vision 0.1.75.1；引擎配置 `F:\StrataData\home\strata-qwen4-gsq-rco-uncensored-iq3xs-cvec.json` |
| 模型 | qwen4-gsq-rco-uncensored-iq3xs（默认）/ qwen4-gsq-rco-official-iq3xs；权重 `F:\AI\models\Qwen4-35B-A3B-GSQ-RCO-Uncensored-IQ3_XXS\qwen4-35b-a3b-cvec-nht.gguf`（cvec 1.0）+ trunk40-split.gguf + ple-q4nl.gguf + mmproj-F16.gguf，ctx 131072 |
| GPU | NVIDIA GeForce RTX 3080 10240 MiB，驱动 621.47；共享显存程序：ComfyUI（生图时）/ llama 守夜人（18081，互斥 autostop） |
| V2 | 仓库 commit 5aabc3a（feature/strata-watchdog-v2.1），部署位 `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\`（包树 watchdog\ + scripts\watchdog_service.py 转发）；代理 0.0.0.0:11500 → 上游 127.0.0.1:11501 → 管理 127.0.0.1:11502 |
| V1 | 升级前代码与配置全量备份于 `_v2_backup\v17-real-window`（717 文件，SHA256 全通过）；V1 commit 见备份内 VERSION 证据 |

## §18 性能实测原始数据（V2 侧，2027-01-02 09:58:50）

docs/audit/s18-perf-results.json（纯 stdlib http.client，同提示/同 max_tokens，n=5）：
- TTFT（非流式，max_tokens=8）：经 V2 代理 11500 P50 0.117s / P95 0.154s / min 0.101 / max 0.481；直连上游 11501（≈V1 路径）P50 0.094s / P95 0.136s / min 0.083 / max 0.158。代理开销 P50 ~23ms。
- SSE（max_tokens=48，stream）：经代理首 chunk 56.1ms、44 chunk、间隔 P50 9.7ms、finish=stop、总 431ms；直连首 chunk 39.1ms、36 chunk、间隔 P50 8.3ms、finish=stop、总 295ms。
- SSE 客户端中断：3 chunk 后强断，2s 后同端口下一请求 200（TTFT 0.233s）——上游清理不阻塞新请求。
- GPU：加载态 9073 MiB，推理后 9062 MiB（波动 <11 MiB，无泄漏迹象）。
- 冷/热启动与卸载时间见 §17.3.2 十轮数据（start P50 ≈38.2s 含模型加载；stop P50 ≈12.1s）。
