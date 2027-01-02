# A2 · V1 部署漂移与运行环境审计报告（deploy-drift）

- 审计时间：2027-01-01 21:45–21:55 +08:00（只读审计；唯一写入物 = 本报告）
- 约束遵守：未杀任何进程；未写线上守夜人任何文件；未启停 STRATA 模型；diff 中间产物全部在 `%TEMP%\v21-diff-out\`（未进 v21-evidence）
- 行号基准：LF 计数（字节解码），与 ripgrep / python / difflib hunk 头一致。注意 pwsh `Get-Content` 数组索引在同文件上偏移约 +18 行（.NET 分行规则差异），本报告不采用其行号。
- 运行中代码 = 最新 A 确认：计划任务进程 PID 10116 StartTime 2027-01-01 10:14:53，晚于 A 文件 mtime 10:14:24。

---

## 0. 三份副本总览

| 别名 | 路径 | 大小(B) | mtime | SHA256 | 换行 | 行数 |
|---|---|---|---|---|---|---|
| A 线上 | `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot\scripts\watchdog_service.py` | 98,921 | 2027-01-01 10:14:24 | `A8753BC7332D302D2A89126FA6161A7A46A468FCF333550F20C41A37E6C072CE` | LF | 2247 |
| B 仓库 | `C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog\watchdog\scripts\watchdog_service.py` | 91,903 | 2026-12-09 06:15:44 | `E3CBC0B8599AED3869F4631D0C5B37FE3389E586D511C42DE37F7859AEEAC074` | LF | 2111 |
| C 技能镜像 | `C:\Users\Administrator\.dsh\skills\strata-local-autopilot\scripts\watchdog_service.py` | 94,014 | 2026-12-05 09:27:11 | `154F7A93505198B89FCE2C42E57CBCF242ED773A76CF1E90CB51F7911B72512C` | CRLF×2111 | 2111 |
| BK1 | `...scripts\watchdog_service.py.bak-20270101-before-codex-catalog` | 91,903 | 2026-12-09 06:15:44 | 与 B **逐字节相同**（E3CBC0B8…） | LF | 2111 |
| BK2 | `...scripts\watchdog_service.py.bak-20270101-before-codex-tool-trim` | 95,191 | 2027-01-01 09:22:30 | `1138897FECD74CBFDBDB03ABDBB331211CD41922932601034FB11065361EE22E` | LF | 2175 |

漂移链条（BK1==B 使链完全闭合）：
`B(12-09) ═ BK1 ──[变更①codex catalog 01-01 09:22]──> BK2 ──[变更②codex tool trim 01-01 10:14]──> A(现网)`
另有第三件伴生物：`config.json`（10:14:29）与 `config.json.bak-20270101-before-responses-hotload`（12-31 01:44, 5161B）的同步改动，见 §2.3。
diff 工件：`C:\Users\Administrator\AppData\Local\Temp\v21-diff-out\01-B-to-BK2-codex-catalog.diff`（89 行）、`02-BK2-to-A-tool-trim.diff`（102 行）、`03-C-to-B.diff`（空）、`04-C-to-A.diff`（189 行）。

---

## 1. A vs B 完整 diff 语义（7 hunks = 变更① 3 个 + 变更② 4 个；+137 / −1 行）

### 变更①：Codex 模型目录支持（B → BK2，2027-01-01 09:22）

| # | B 侧区间 | A/BK2 侧行号 | 内容 | 意图 | 影响哪条 V1 能力 |
|---|---|---|---|---|---|
| 1 | L33 imports | A L36 | `+ from urllib.parse import parse_qs, urlsplit` | 为解析探针 query 参数做准备 | — |
| 2 | L461（merged_models 尾后） | A L466–522（`def codex_models_catalog` 在 A L467，`return {"models": out}` L522） | 新增 `codex_models_catalog() -> dict` | Codex 桌面端/CLI 的模型管理器只认原生 `{"models":[ModelInfo…]}`，OpenAI 风格 `{"object":"list","data":[…]}` 会让它报 *failed to decode models response*。只列每个 STRATA 模型主 id（不列别名，避免选择器重复项）；default 模型排首位；`context_window/max_context_window=ctx_size(兜底131072)`；`default_reasoning_level="low"`+三档；`truncation_policy={tokens,10000}`；`input_modalities=["text"]`；带 `base_instructions`（Codex 要求每个目录项有基础系统提示，新字段 `model_messages.instructions_template` 与旧字段二选一） | **模型列表端点**（:11500 `/v1/models` 唤醒探针）新增 Codex 目录响应分支 |
| 3 | L1740–1746 | A L1857–1866 | `GET …/v1/models` 且 `wake_on_models_probe` 时：`if parse_qs(urlsplit(path).query).get("client_version"): payload = codex_models_catalog()` else 原 `merged_models({"data": []})`（A L1860 分支判断、L1862 目录、L1864 原路径）；响应改 `ensure_ascii=False` UTF-8 | 用 `?client_version=` 参数区分 Codex 探针与 DSH 探针，DSH 行为不变 | 同上；别名/主 id 的映射仍由代理 pick_model 兜住 |

### 变更②：Codex Apps 工具裁剪（BK2 → A，2027-01-01 10:14）

| # | BK2 侧区间 | A 侧行号 | 内容 | 意图 | 影响哪条 V1 能力 |
|---|---|---|---|---|---|
| 4 | L1707（_apply_guardrails 前） | A L1710–1763（`def _trim_codex_app_tools(body, path)` 在 L1710） | 新函数：读 `proxy.codex_trim_app_tools`（`enabled` 默认 True，`prefixes` 默认 `["mcp__codex_apps__"]`）；仅处理 `…/responses` 路径；从 `tools[]` 删 name 命中前缀的项并计字节；`tool_choice` 指向被裁工具时改 `"auto"`（避免上游 400）；返回 `(new_body, info)`；任何异常原样放行 | 实测 Codex 把账号全部 Apps 连接器（GitHub/Drive/Gmail/日历…）完整 schema 塞进每个 `/v1/responses`：17 个连接器 ≈428KB ≈**11 万 token**，正文才 ~9KB，单独就能撑爆 Qwen4 的 131072 窗口；本地模型完全用不到这些云端工具 | **代理转发链**（热加载→护栏→外置状态→压缩→引擎之前先裁剪）|
| 5 | L1790 | A L1850 | handler `do_*` 入口初始化 `self._codex_trim_info = None` | keep-alive 复用 handler 防串台 | 同 #4 |
| 6 | L1815 | A L1876–1883 | `ensure_loaded` 成功后、`_apply_guardrails` 之前：`body, trim_info = _trim_codex_app_tools(body, path)`；有裁剪则 `note("[codex] 裁剪云端 apps 工具：%d/%d 个，%d → %d 字节…")` | 把裁剪置于护栏/压缩之前，保证后续环节看到的是瘦身后的正文 | 同 #4，日志可观测 |
| 7 | L1878 | A L1948–1952 | 响应加头 `X-Codex-Tools-Trimmed: dropped/total bytes=before->after`，随后清 `_codex_trim_info` | 让客户端/审计一眼看到裁剪量 | 可观测性 |

**实测生效证据**（`...\logs\service.log`）：`2027-01-01 10:15:41 [codex] 裁剪云端 apps 工具：17/30 个，454746 → 41138 字节（省 427722 字节）`（10:15:57 再复现一次）。当天 08:44→10:21 共 4 次按需热加载（33.6–36.1s 就绪）、4 次 idle-timeout 卸载（taskkill-ok/port_freed/engines_gone 全 true）。

### 1.3 config.json 伴生改动（同一批，未入库）

`config.json.bak-20270101-before-responses-hotload` → 部署版 diff 仅两处：
1. `proxy.hotload_on_paths` 增加 `"/v1/responses"`（此前 responses 请求不会触发热加载，#4 的裁剪路径也无从执行——**代码与配置是一个功能的两半**）。
2. `proxy` 新增 `"codex_trim_app_tools": {"enabled": true, "prefixes": ["mcp__codex_apps__"]}`。

仓库侧 `watchdog\config.example.json`（3648B）**不含**这两个键，即模板也未跟进。

---

## 2. C 是什么版本

- **C vs B：unified diff 0 hunks、ratio=1.0000** —— 文本内容与 B 完全一致。字节差 94,014−91,903 = 2,111 = 每行一个 CR（C 是 CRLF）。同目录其余模块同理：`selftest_strata_blocks.py`（差 261=CR 数）、`selftest_strata_compact_sync.py`（差 501）、`strata_lifecycle.py`（差 167）均文本一致；`strata_tokenizer.py` 两侧字节+SHA 全同（`5335632C…`）。
- **C vs A：7 hunks（3+4）、+137/−1、ratio=0.9683** —— 与 (C==B)+变更①② 完全吻合，**C 自身没有任何独立漂移**。
- 结论：C 不比 B「新」也不比 B「旧内容」——它是 12-05 09:27 落盘的同一版本文本，只是 CRLF 序列化；B 的 12-09 06:15 同步对文本零改动、仅做了 LF 规范化（外加时间戳）。
- 但 **C 所在目录不是纯文档镜像**：`.dsh\skills\strata-local-autopilot\` 含完整旧部署残迹 —— `config.json` 14,717B（mtime 12-07，`models.default = qwen4-q6k`，带 `$restored_note`，与现部署的 IQ3_XXS 默认完全不同）+ 4 个 config/SKILL bak + `runtime\heartbeat.json`（**watchdog_pid 4556**，heartbeat_at 1798629543.7 = **2026-12-30 19:19:03 +08**）+ `logs\`（compaction.jsonl 23KB、compact_archive.jsonl 4.09MB、blocks_cache.json 316KB，最后活动 12-26 17:08）+ 11-19 起的 server-*.log + `scripts\ensure_watchdog.py`（10-31 守夜人的守夜人，目标任务名还是旧的 `strata-watchdog`，且无对应计划任务）+ `watchdog_service.py.bak-20261121-before-peer-mutex`（45,582B）。→ `.dsh` 那份在 12-30 之前是真实运行位，12-31 00:28 起才迁到 `.workbuddy`。

---

## 3. 共享模块 `_local_guardrails`

### 3.1 哈希表（`.workbuddy\skills\_local_guardrails` ↔ 仓库 `dsh-strata-watchdog\watchdog\_local_guardrails`）

| 文件 | 大小(B) | mtime（两侧同） | SHA256 | 一致 |
|---|---|---|---|---|
| compact_archive.py | 14,120 | 2026-12-09 06:15:44 | `AB5E5B3D91A3D9BCF11E63548AC87FF6071F2E4881FA39241E7FA21AD35AEA01` | ✅ |
| compact_blocks.py | 20,212 | 2026-12-09 06:15:44 | `093DB8BFE6A42EBAE4D8E34F7E1D00869607A1C6AB3F5854FA37A1D6CFFF7659` | ✅ |
| external_state.py | 76,562 | 2026-12-09 06:15:44 | `579223621D6B20F8996C13215268A9F4526DEC77B726563F7E05E8BEEFACC68A` | ✅ |
| guardrails.py | 15,711 | 2026-12-09 06:15:44 | `7CFE577853738617BB8606B62457E6BBDE98FE4F7145DB8E7FDF9A9B571A83B0` | ✅ |

diff 摘要：**零差异**（四文件字节全同）。`.workbuddy` 侧仅多 `__pycache__`（compact_archive/external_state/guardrails 三个 cpython-313.pyc，2026-12-31 21:14:41 = 新部署位首跑时编译；**compact_blocks 无 pyc** —— 折叠路径 12-31 以来从未被 import）。公开 API：`guardrails.run_guardrails`、`external_state.run_external_state`（47 个 def 含 `_redact_secrets`）、`compact_blocks.fold`、`compact_archive.apply_recall` —— 与 A 的四处 import 一一对应。
注意：llama SKILL.md 引用的 `tests/`、`review_guard.py`、`compact_recall.py`、`compact_gate.py`、`state_cli.py`、`selftest_auto_state.py`、`selftest_archive.py` 在**两处均不存在**。

### 3.2 C（.dsh 副本）如何解析 import —— sys.path 逻辑（A/B 同码）

所有共享模块导入统一按「技能目录的兄弟目录」解析：

```python
# watchdog_service.py（A 行号）
L38:  SKILL_DIR = Path(__file__).resolve().parents[1]
L860: sys.path.insert(0, str(Path(__file__).resolve().parent))   # tokenizer() 内懒加载 strata_tokenizer（同目录）
L1499–1502:  _gd = str(SKILL_DIR.parent / "_local_guardrails"); sys.path.insert(0,_gd); import compact_blocks      # 阶段一不可变块折叠
L1688–1691:  guard_dir = str(SKILL_DIR.parent / "_local_guardrails"); from guardrails import run_guardrails
L1778–1781:  guard_dir = str(SKILL_DIR.parent / "_local_guardrails"); from external_state import run_external_state
L1902–1905:  _gd = str(SKILL_DIR.parent / "_local_guardrails"); from compact_archive import apply_recall            # P1 召回
```

- 从 A 运行 → 解析到 `C:\Users\Administrator\.workbuddy\skills\_local_guardrails` ✅ 存在。
- 从 C 运行 → 解析到 `C:\Users\Administrator\.dsh\skills\_local_guardrails` ❌ **不存在**（实测目录缺失）。四处 import 各自包在 try/except 里「异常，原样放行」→ **不报错、静默失去护栏/外置状态/块折叠/召回四层能力**。
- `.dsh\skills\` 下另有 codex-cloud-gateway 的兄弟位问题不存在（其 gateway.py 与本审计无关，仅记录 mtime 2027-01-01 09:59，与 codex 改动同晨）。

---

## 4. llama 守夜人消费者确认 → 回归测试应该对什么跑

- `C:\Users\Administrator\.dsh\skills\llama-local-autopilot\` = **仅 SKILL.md**（175,913B，2026-12-09 21:31:09）+ 11 个 SKILL.md.bak，无任何 scripts/config/runtime。
- watchdog 脚本**不在** SKILL.md 内嵌，全部是路径引用：L93 `$svc = "C:\Users\Administrator\.workbuddy\skills\llama-local-autopilot\scripts\watchdog_service.py"`；任务名 `llama-watchdog`（L67/L94–L104 注册命令）；共享模块按绝对路径 `C:/Users/Administrator/.workbuddy/skills/_local_guardrails/…` 引用（L184/L229/L234）。
- 实机核查：`Get-ScheduledTask` 全表仅 `StrataLocalWatchdog` 一个相关任务，**无 llama-watchdog**；`18080/18081 无监听`；`C:\Users\Administrator\.workbuddy\skills\` 只有 `codex-cloud-gateway / strata-local-autopilot / _local_guardrails` 三目录——llama 运行位整体已消失（全盘检索 `llama-local-autopilot` 目录仅命中 .dsh 文档位）。
- 部署副本全图：`watchdog_service.py*` 在本机共 9 处 —— A 系 3（A+BK1+BK2）、C 系 2、仓库 1（`dsh-strata-watchdog`）、开发位 1（`default-workspace\plugins-src\dsh-strata-watchdog`，watchdog_service.py 与 B 同 SHA）、V1 证据快照 3（`v21-evidence\v1-deployed\`，与 A 系同 SHA）。
- **回答「双项目回归测试应该对什么跑」**：llama 侧在本机已无被测实体，「双项目/两侧同步」名存实亡。可跑集合应为：
  1. 仓库插件 bundle：`dsh-strata-watchdog\selftest.mjs`（10KB）+ `index.js`（22,972B cordis 工具面）；
  2. watchdog 载荷：`watchdog\scripts\selftest_strata_blocks.py` + `selftest_strata_compact_sync.py`（B 系，LF，可直接跑）；
  3. 共享模块：`watchdog\_local_guardrails` 4 文件（与部署位哈希闸）；
  4. **新增**「仓库 ↔ 部署 A」哈希对账闸（当前必红，见 R1——这正是回归集最该抓的第一条）；
  5. llama 侧只剩文档：要么把 SKILL.md 的双侧承诺条目列入删除/重写清单，要么恢复一个真 llama 对端再谈双项目。

---

## 5. 计划任务 StrataLocalWatchdog（XML：`v21-evidence\v1-deployed\task.xml`）

- 文件本身 **UTF-16 LE（FF FE BOM），3,016B** —— read 工具按二进制拒绝，须用 `Get-Content -Raw`（pwsh 自动转码）。
- RegistrationInfo.Description：`STRATA 守夜人：按需加载/卸载本地模型，暴露 OpenAI 兼容代理 :11500`；URI `\StrataLocalWatchdog`。
- **账户**：`<UserId>S-1-5-21-1468000522-1423940375-2654791832-500</UserId>`（内置 Administrator SID）；**登录类型 `InteractiveToken`**；XML 未写 RunLevel（查询侧显示 Limited，即非最高权限）。
- **触发器**：仅 `<LogonTrigger/>`（登录触发，无 boot、无 recurrence）。
- **动作**：`pythonw.exe`（3.13.18 Unsloth）+ 引号包裹的 A 路径；**无 `<WorkingDirectory>` 元素**（脚本自身全用 `__file__` 绝对路径，实测无害）。
- **失败策略**：`RestartOnFailure Count=3 Interval=PT1M`；`MultipleInstancesPolicy=IgnoreNew`；`ExecutionTimeLimit=PT72H`（查询侧）；`DisallowStartIfOnBatteries/StopIfGoingOnBatteries=false`；`UseUnifiedSchedulingEngine=true`；IdleSettings `PT10M/PT1H/StopOnIdleEnd=true/RestartOnIdle=false`。
- 风险要点：72h 硬超时到点被杀后，**只有下次交互登录才会再拉起**（唯一触发器是 Logon）；RestartOnFailure 仅在非零退出码时生效，被 `Stop-Process -Force` 杀掉的场景任务态是 Ready/正常退出 → 不重启（ensure_watchdog.py 的 docstring 记载这正是当年翻车根因，而该补救脚本如今只躺在 .dsh 旧目录且未注册）。

---

## 6. 运行环境记录（规范 17.1，能采尽采）

| 项 | 实测值（2027-01-01 21:46–21:53 采样） |
|---|---|
| OS | Microsoft Windows 10 专业版 `10.0.19045`，64 位；`Win32_OperatingSystem.InstallDate = 2026-12-30 19:39:58`（与 12-31 迁移到 .workbuddy 的时间线吻合，未深究成因） |
| GPU | NVIDIA GeForce **RTX 3080**，驱动 **621.47**，显存 10,240 MiB，当前占用 6,121 MiB；`--query-compute-apps` 只有桌面/办公软件（explorer/SW/DSH/Codex 桌面端等，N/A 粒度），**无 strata.exe/llama**——采样时模型未加载 |
| Python①（守夜人宿主） | `F:\AI\Unsloth\studio\python\cpython-3.13.18-windows-x86_64-none\pythonw.exe / python.exe` → **3.13.18** |
| Python②（DSH runtime） | `C:\Users\Administrator\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe` → **3.12.14**（本审计 diff 脚本所用） |
| Python③（STRATA 自带） | `F:\StrataData\components\control\0.1.75.2\python\python.exe`（config `server.python`，存在性 ✅） |
| 端口 | `11500 LISTENING 0.0.0.0 ← PID 10116 pythonw`（即 A 进程，StartTime 10:14:53）；**11501 未监听**（内部服务按需起）；18080/18081 未监听 |
| STRATA 安装 | 根 `F:\StrataData`（components / home / models / packs / install / spill / _update_stage …）；control：`0.1.74.2`、`0.1.75.2`，`control\active.json` → `{"version":"0.1.75.2","sha256":"dbdf09a2…c46f1"}`；engine：`0.1.72`、`0.1.73`（均 `-windows-x86_64-cuda-cuda13`，strata.exe 232,828,928 / 235,190,272 B；engine 目录无 active.json，由 server.py 择版——未深入）；`app-settings.json`：`data_dir=C:\Users\Administrator\Documents\Strata`；`shell-prefs.json`：`port:0, tray:false, language:zh`；serve 入口 `control\0.1.75.2\serve\server.py` ✅ |
| config.json 部署版 | 5,307B，CRLF，UTF-8 合法 JSON（早前终端乱码只是 GBK 显示问题），mtime 10:14:29。顶层键 `$comment / models / server / proxy / lifecycle / peer_autostop`。models：两个 IQ3_XXS 变体，default=`qwen4-gsq-rco-uncensored-iq3xs`，均 ctx 131072、tokenizer_dir=`F:/AI/models/Qwen4-35B-A3B-GSQ-RCO-Official-IQ3_XXS/pack/tokenizer`、prompt_overhead 64、vision_max 300。server：port 11501 host 127.0.0.1。proxy：`listen_host=0.0.0.0` `listen_port=11500` `relay_timeout_sec=3600`，hotload_on_paths 6 条（含新增 `/v1/responses`），`wake_on_models_probe=true`，`codex_trim_app_tools={enabled:true, prefixes:[mcp__codex_apps__]}`，`auto_compact`（enabled, trigger_ratio **0.9**, reserve 2048, keep_recent 4, block_min 1500, summary_max 1024, summary_timeout 180, gate+distill on, extractive 4000, cap 0.15, input_max 60000, cache true, max_rounds 3, huge_message 8000/6000/384/30/300s），`guardrails`（repeat/flood/reinject/think_off 全 on，sticky 3），`external_state`（enabled，state_dir=`…\.workbuddy\skills\strata-local-autopilot\_STATE`，loop_break sim 0.85）。lifecycle：idle 300s 卸载、循环 3s、startup 420s、engine_exit 90s、ready_path `/v1/models`。peer_autostop：enabled=true，`peer_dir=C:/Users/Administrator/.workbuddy/skills/llama-local-autopilot`（**已不存在**），peer_script=`scripts/llama_lifecycle.py`，peer_internal_port=18081，timeout 150。**脱敏说明：全键值扫描无任何 api key/token/secret/password 类字段需要脱敏**（名字含 token 的键均为计数/路径） |
| runtime 目录 | 2 文件：`heartbeat.json`（453B，21:48:53 更新：watchdog_pid 10116, alive true, running/healthy false, idle_remaining 300, base_url http://127.0.0.1:11500/v1）；`request.json`（67B，10:21:08：`{"action":"stopped","model_key":null,"last_use":0}`） |
| logs 目录 | **133 文件 / 683KB**。`service.log` 360,788B，最后行 `2027-01-01 21:49:11 心跳 running=False idle=0s/300s`（30s 一条心跳）；132 个 `server-*.log`（每次引擎加载一份，12-31 00:28–00:29 连续 4 份小文件=迁移日重试痕迹）；**无 compaction.jsonl / blocks_cache.json / summary_cache.jsonl / digest_cache.json / compact_archive.jsonl / recall_ledger.json**，`images\` 空目录 → 自 12-31 部署以来 auto_compact 折叠链路一次都没实际跑过 |
| _STATE 目录 | 活跃：`CONTRACT.md`、`summary.md`（1-1 00:07）、`_meta.json`、`archive\` 39 个 turn 文件 + CONTRACT/SUMMARY 快照（12-31 21:14 → 1-1 00:07）→ external_state 自动维护真实在写 |
| scripts\__pycache__ | `watchdog_service.cpython-312.pyc`（10:14:34，改动后用 3.12 做的语法检查）、`cpython-313.pyc`（12-30 23:27，旧代码运行编译）、strata_lifecycle/strata_tokenizer 313 pyc |
| 插件 bundle 双副本 | `plugins-src\dsh-strata-watchdog`（31 文件）vs 仓库 `dsh-strata-watchdog`（30 文件）：watchdog 载荷全同；差异仅 `cordis.patch.yml`（445B vs 476B，hash a1125627… vs e41fe9e0…）与 plugins-src 独有的 `watchdog\install-watchdog-bom.ps1`（6,082B） |
| V1 证据快照 | `v21-evidence\v1-deployed\` 已含 A+BK1+BK2+config+task.xml+guardrails 4 文件+pycache（与源同 SHA）；同级已有 A1-repo-inventory.md（37KB，另有 agent 负责） |

---

## 7. 结论表 —— 漂移风险清单

| # | 风险 | 事实（证据位置） | 影响 | 建议处置 |
|---|---|---|---|---|
| R1 | **线上功能未回仓（最高优先）** | A 比 B 多 7 hunks/+137 行（codex catalog + tool trim），config 多 2 键，仓库 `config.example.json` 也没有；链条 BK1≡B→BK2→A 完全可复现（§1） | V2.1 若以 B 为基线重实现，Codex 桌面接入能力（模型目录 + 11 万 token 工具裁剪）直接回归归零；现网行为与仓库审计全部失真 | 先把 A+config 的差异以两个 commit 回写仓库（对应 .bak 两次），再让 V2.1 基于回仓后的版本；把「仓库↔部署哈希对账」做成回归闸 |
| R2 | **「双项目」前提失效** | llama 技能只剩 .dsh 文档 SKILL.md（176KB）；无 llama-watchdog 任务、无 18080/18081 监听、`.workbuddy\skills\llama-local-autopilot` 目录不存在；config `peer_autostop.peer_dir` 与 A 尾部 L2191–2244 多 peers 补丁全部悬空（当前 peers 未配置→回退单 peer 逻辑且恒判对面不在跑，无实害但规则已死） | 回归测试计划若按双项目排会空转；单卡互斥的设计意图（10GB 卡放不下两模型）失去被守护对象 | 回归范围重定义为 §4 五项（bundle + 载荷 + 共享模块 + selftest + 仓库↔部署闸）；SKILL.md 的双侧同步条款列入 V2.1 文档重写清单或恢复真 llama 对端 |
| R3 | **C 旧部署位可被误启用** | `.dsh\skills\strata-local-autopilot\` 保有完整旧 config（default qwen4-q6k）与 runtime/logs；12-30 前它还真实跑过（heartbeat pid 4556）。且其 `SKILL_DIR.parent/_local_guardrails` 解析在 .dsh 位指向**不存在**目录，四层护栏会静默降级（§3.2） | 任何人再从 .dsh 注册任务 → 旧默认模型 + 无护栏无外置状态无折叠的守夜人，且**不报错** | 归档或删除 .dsh 的 config/runtime/logs 残迹，只留 SKILL.md 文档位；V2.1 安装器应校验 guardrails 目录存在而非 try/except 吞掉 |
| R4 | **守护脆弱性：0.0.0.0 + 仅登录触发 + 72h 时限** | task.xml：InteractiveToken/Administrator SID/LogonTrigger 唯一触发/ExecutionTimeLimit PT72H/RestartOnFailure 只对非零退出码生效（§5）；proxy.listen_host=0.0.0.0 无鉴权 | 72h 到点强杀后端口 11500 死到下次登录（无人值守重启即断供）；0.0.0.0 把未鉴权代理暴露到局域网（本机 Clash/防火墙状态未验证） | listen_host 收 127.0.0.1；给任务加开机触发+循环触发或恢复 ensure_watchdog 型哨兵；V2.1 部署清单里固化这组设置 |
| R5 | **auto_compact 链路零证据** | 部署 logs 无任何 compaction/blocks/archive 产物，compact_blocks 连 pyc 都没有（§6）；trigger_ratio 0.9 从未触达 | V2.1 宣称继承的「压缩代理」在 V1 现网从未端到端跑过，回归时无基线数据可比 | 回归计划里安排一次可控超窗对话实测，产出 compaction.jsonl 基线再谈重构 |
| R6 | 小项：工具与卫生 | task.xml 是 UTF-16（普通 read 判二进制）；pwsh Get-Content 行号与本行号系差 ~18 行；plugins-src↔仓库 cordis.patch.yml 已分叉、-bom.ps1 只活在 plugins-src；v1-deployed 快照混入 __pycache__ pyc | 影响后续 agent 读取方式与「仓库=真源」假设 | diff/读取统一 python 字节解码；cordis.patch.yml 以 plugins-src 为准回并仓库；证据快照剔除 pyc |

**总体判断**：A→B 漂移干净可逆（两段变更动机、边界、实测证据齐全，无第三段暗改）；真正的风险不在 diff 本身，而在 (a) 漂移未入库、(b) 双项目前提已死、(c) 旧部署位带毒可复活。

---
*审计脚本：`%TEMP%\v21_diff_audit.py`、`v21_env_audit2.py`、`v21_env_audit3.py`；diff 产物：`%TEMP%\v21-diff-out\01..05.diff`。*
