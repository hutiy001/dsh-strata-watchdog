# §17.1 环境记录（自动采集 2027-01-02 08:43 Asia/Shanghai）

> 采集人：V2.1 重构实施会话（G10：逐项证据记录）。此文件为实机验收 §17 台账第 1 项。

## Windows / 账户 / 计划任务
- OS：Microsoft Windows 10 专业版 10.0.19045 build 19045
- 计算机：WIN-20261230PZO，物理内存 63.9 GB
- 账户：WIN-20261230PZO\Administrator（本会话进程 IsAdmin=False；系统账户为管理员组）
- 计划任务：StrataLocalWatchdog，state=Running，LogonType=Interactive，账户=Administrator
  - 动作：`F:\AI\Unsloth\studio\python\cpython-3.13.18-windows-x86_64-none\pythonw.exe` `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\scripts\watchdog_service.py`
- 开发/测试 Python：3.12.10 @ F:\AI\basalt\python312\python.exe（CI §17.1 基线口径一致）
- 计划任务跑的 pythonw 是 3.13.18（线上口径，与开发 3.12.10 并存，须在 §17.2 迁移时复核依赖兼容）

## STRATA（线上现役 V1）
- 技能目录（线上）：C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot
- default 模型：**qwen4-gsq-rco-uncensored-iq3xs**（alias 含 Qwen4-35B-A3B-GSQ-RCO-Uncensored-IQ3_XXS / uncensored-cvec / strata-uncensored）
  - 次模型：qwen4-gsq-rco-official-iq3xs（alias 含 Qwen4-35B-A3B / qwen4-q4km-ngramq8 / strata）
  - 2027-01-02 勘误：早期记录的 qwen4-q6k 已于 2026-12-08 退役（F:\StrataData\home\_retired-20261208-q6k）；以线上 config.json（UTF-8，Python 解析验证）为准
- 引擎：strata.exe，serve 入口：F:/StrataData/components/control/**0.1.75.2**/serve/server.py（cwd 同目录）
- 引擎 run config：F:/StrataData/home/strata-qwen4-gsq-rco-uncensored-iq3xs-cvec.json
- 引擎自带 python：F:/StrataData/components/control/0.1.75.2/python/python.exe
- tokenizer：F:/AI/models/Qwen4-35B-A3B-GSQ-RCO-Official-IQ3_XXS/pack/tokenizer
- 模型权重：F:/AI/models/ 下 GSQ-RCO IQ3_XXS 对应目录（冷启动实测 58–62 s，startup_timeout_sec=420）
- 端口：代理 11500（listen_host=0.0.0.0）→ 内部 11501
- 生命周期：auto_unload_on_idle=true，idle_timeout_sec=300，service_loop_sec=3，engine_exit_timeout_sec=90，ready_path=/v1/models
- peer_autostop：→ llama（peer_dir=C:/Users/Administrator/.workbuddy/skills/llama-local-autopilot，peer_internal_port=18081，timeout_sec=150）
- 采集时进程状态：代理端口 11500 由 pid 10116 监听（现役守夜人）；内部 11501 未监听（模型已卸载，符合空闲回收预期）
- 附注：.dsh\skills 下另有一份 strata-local-autopilot（DSH 侧），线上计划任务用的是 .workbuddy 侧——§17.2 迁移必须确认升级目标与实际运行副本一致

## GPU
- NVIDIA GeForce RTX 3080，驱动 621.47（32.0.16.2147），显存 10240 MiB（nvidia-smi 实测；WMI AdapterRAM 报 4GB 为 32 位上限伪值，不采信）
- 其他 GPU 使用方：llama 侧守夜人（代理 18080/内部 18081）共用同一张卡，互斥由 peer_autostop 保证

## V1 / V2 仓库
- 仓库：C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog（分支 feature/strata-watchdog-v2.1）
- V1 基线 commit：fb7fbef（"V1 baseline sync 2/2"——仓库 watchdog_service.py 与线上基线 A 字节一致；phase A 审计起点 66f379b）
- V2 HEAD：2b28f18 feat(phase-H): V1 脚本 __main__ 段转发 V2 入口（DSH_WATCHDOG_V2=0 回滚开关）；修复端口 0 被 or 兜底改写的 bug；部署布局仿真验证常驻链路
- 线上部署位：C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot（V1 单文件形态，无 watchdog/ 包树）
- 端口/资源组配置：代理 11500、内部 11501、管理面（V2 新增）11502、llama 侧 18080/18081
