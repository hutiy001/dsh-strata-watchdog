# A1 — V1 功能基线清单（仓库全量只读盘点）

**V1 BASELINE = upstream d4be612444e6e780dca2d61446f34c479deae903 / 本地 import 2464dbf**

- 盘点对象：`C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog`
- 分支 `feature/strata-watchdog-v2.1`，HEAD = `2464dbf1d7f3b76c85d2f37df7601f500979e730`（唯一提交，工作区干净，提交注记明确写「upstream main d4be6124… via codeload zipball」）
- 盘点日期：2027-01-01。方法：read 全文分段通读 + grep 结构提取；未做任何写操作（本文档除外）。

## 0. 仓库文件清单（27 个受版本控制文件）

| 路径 | 字节 | 说明 |
| --- | --- | --- |
| `index.js` | 22972 | DSH 宿主插件面（542 行） |
| `package.json` | 610 | 插件清单 |
| `cordis.patch.yml` | 445 | bundle 注册补丁 |
| `icon.svg` | 595 | 36×36 图标 |
| `selftest.mjs` | 10038 | 插件离线自检（264 行） |
| `selftest-fixture/{config.json,logs/compaction.jsonl,runtime/heartbeat.json}` | 234/323/409 | 自检夹具 |
| `README.md` | 4467 | 插件根 README（57 行） |
| `docs/DETAIL.md` / `docs/DETAIL.zh.md` | 3905 / 3454 | locale detail 页 |
| `locale/en.json` / `locale/zh.json` | 363 / 335 | meta.title/description/detail |
| `.gitignore` | 223 | 忽略 runtime/logs/_STATE 内容 |
| `watchdog/scripts/watchdog_service.py` | 91903 | 守夜人主进程（2111 行） |
| `watchdog/scripts/strata_lifecycle.py` | 6276 | AI 端生命周期 CLI（167 行） |
| `watchdog/scripts/strata_tokenizer.py` | 29504 | 分词器（BPE/encode/decode，约 553 行） |
| `watchdog/scripts/selftest_strata_blocks.py` | 11648 | 块折叠离线自检（261 行） |
| `watchdog/scripts/selftest_strata_compact_sync.py` | 23725 | 压缩同步离线自检 |
| `watchdog/_local_guardrails/{guardrails,external_state,compact_blocks,compact_archive}.py` | 15711 / 76562 / 20212 / 14120 | 共享护栏模块 |
| `watchdog/config.example.json` | 3648 | 配置模板（122 行） |
| `watchdog/install-watchdog.ps1` | 6079 | 一键安装（134 行） |
| `watchdog/selftest-portable.ps1` | 1601 | 可移植包自检（39 行） |
| `watchdog/README.md` | 4585 | 运行包说明（86 行） |
| `watchdog/{logs,runtime,_STATE}/.gitkeep` | 0 | 目录占位 |

---

## 1. index.js — DSH 插件面（接口契约，重构必须保持兼容）

### 1.1 模块导出与注入

- `export const name = 'dsh-strata-watchdog'`（:17）
- `export const inject = ['tools', 'commands', 'compaction']`（:18）——依赖宿主三项服务。
- `export function apply(ctx, config = {})`（:244）：唯一入口。
- 常量：`DEFAULT_SKILL_DIR = ''`（:22，故意留空）、`LOG_TAIL_MAX = 40`（:23）、`COMPACTION_SAMPLE_MAX = 10`（:24）、`STOP_WAIT_SEC = 40`（:25）、`START_WAIT_SEC = 90`（:26）。
- `apply` 在 `config.skillDir` 缺失时直接 `throw new Error('dsh-strata-watchdog: plugin config must specify skillDir …refusing to guess a machine-specific path')`（:245-250）。**行为承诺：不猜路径。**

### 1.2 与 watchdog 的通信方式（重要契约）

**纯文件 + 一次只读 HTTP，不 spawn 任何进程、不调 strata_lifecycle.py、不写 11500 端口之外的东西：**
- `resolvePaths(skillDir)`（:28-37）派生五个路径：`config.json`、`runtime/request.json`、`runtime/heartbeat.json`、`logs/service.log`、`logs/compaction.jsonl`。
- 读心跳/意图：`readJson`（:39，容忍 UTF-8 BOM :42）；写意图：`writeJsonAtomic`（:50-55，`.tmp` + `rename`）。
- 就绪探测：`probeReady(baseUrl, timeoutMs = 2500)`（:208-226）——`GET {base_url}/models`（base_url 缺省回退 `http://127.0.0.1:11500/v1` :209），判据是 `entries.find((item) => item.status?.resident === true)`（:215）。
- `waitFor(paths, predicate, timeoutSec)`（:228-236）：1500ms 轮询 heartbeat.json。
- 心跳判活：`Boolean(hb.watchdog_alive) && age < 20`（:149，`heartbeatAge` 用 `heartbeat_at` epoch 秒 :90-93）。
- 意图/实况不一致判定：`model_mismatch: Boolean(running && desired && hb.model_key !== desired)`（:176），desired 仅当 `req.action === 'start'` 时取 `req.model_key`（:150）。

### 1.3 四个注册工具（全部 `ctx.effect(() => ctx.tools.register(...))`，:506-509）

所有工具的 `output = { schema: { type: 'string' }, render: … }` 返回单条 `{type:'text'}` ContentBlock；execute 返回 `JSON.stringify(…, null, 2)` 字符串。

**T1 `strata_watchdog_status`**（:253-289）
- 参数：`include_log`(boolean)、`log_lines`(integer 1–40 默认 15，`parseLines` :238-242 钳制)、`probe_ready`(boolean)。
- 返回结构 `collectStatus`（:140-196）顶层键：`skill_dir`、`watchdog{alive,pid,heartbeat_age_sec,idle_timeout_sec,auto_unload_on_idle}`、`server{running,healthy,server_pid,model_key,model_id,uptime_sec,idle_remaining_sec,log_path}`、`intent{action,model_key,desired_model,model_mismatch}`、`ports{proxy,internal,base_url}`、`catalogue{default,entries[]}`（`modelCatalogue` :95-107，每 entry `{key,display,ctx}`，截 12 条 :106）、`compaction{policy,recent[]}`、`message`（人读串 :188-194）。
- `compactPolicy(cfg)`（:109-122）逐键抄出 `proxy.auto_compact` 的 enabled/trigger_ratio/reserve_for_reply/keep_recent_messages/block_min_tokens/summary_max_tokens/summary_timeout_sec/max_rounds/huge_message。
- `summarizeCompaction`（:124-138）字段：ts/model/approx_tokens/trigger_tokens/after_tokens/dropped/rounds/method/elapsed_sec/partial。

**T2 `strata_watchdog_control`**（:291-389）
- 参数：`action`(string required, enum `['start','stop','ping']`)、`model`(string 可选，config models 的 key)。
- `start`（:325-360）：校验 model 在 catalogue（:331-335 报「未知模型…可选模型 key：…」）；写 request.json `{...req, action:'start', model_key:wanted, last_use: now}`（:336-341）；等待 `Math.min(START_WAIT_SEC=90, cfg.lifecycle?.startup_timeout_sec ?? 420)` 秒（:345）直到 `beat.running && beat.model_key===wanted`；再 probeReady。返回 `{action,requested_model,running,model_key,readiness,note}`。
- `stop`（:362-376）：写 request.json `{...req, action:'stopped', last_use:0, model_key:null}`；等 `!beat.running` 最多 40s。返回 `{action,running,unloaded,note}`。
- `ping`（:378-387）：`hb.running` 为假时 throw「STRATA 当前未加载，先执行 start 再 ping」；否则只写 `last_use: now`。返回 `{action,running,idle_timeout_sec,note}`。

**T3 `strata_watchdog_compaction`**（:391-461）
- 参数：`action`(string required, enum `['stats','set']`)、`enabled`(boolean)、`trigger_ratio`(number)。
- `set`（:426-449）：至少要传 enabled 或 trigger_ratio 之一（:427-429）；ratio 界外 throw `trigger_ratio 必须在 0.1–0.99 之间`（:432-434）；**整份 config.json 读入→只改 proxy.auto_compact.enabled/trigger_ratio→writeJsonAtomic 全量回写**（:436-442）——其余键原样保留是承诺（DETAIL.md:29）。返回 `{action,before,after,note}`。
- `stats`（:451-459）：返回 `{action,policy,samples[],note}`，samples 取 compaction.jsonl 末 10 条反序。

**T4 `strata_compact_session`**（:463-504）
- 参数：无（`parameters: {}`）。
- execute 走第二形参 `exec`：`exec?.agent` 缺失 throw「strata_compact_session 需要一个所属会话…」（:477）；`ctx.compaction` 缺失 throw「宿主未提供 compaction 服务」（:478）。
- 调 `ctx.compaction.compactNow(agent, exec.signal)`（:481）；`ManualCompactionError.code` 映射六种文案：`busy/cancelled/changed/summary/commit/persistence`（:484-489）。
- 结果翻译：`{folded_messages: shadowedSeqs.length, released_tokens: shadowedTokenCount, summary_seq: summarySeq, note}`（:495-502）；null 结果返回字符串「没有可压缩的历史（会话还太短，或已无可折叠区间）」（:493）。

### 1.4 命令

`ctx.commands.register({name:'strata', …})`（:511-541）：一行摘要 `守夜人在线(pid X) · 模型 … · 空闲还剩 Xs · 意图 … 未生效 · 最近压缩 A→B tokens`，`{kind:'success'|'error', text}`。

### 1.5 package.json / cordis.patch.yml / 图标 / locale

- `package.json`：**无 dependencies、无 devDependencies**；`"type":"module"`；`version 1.0.0`；`exports` 三条（`.`→index.js、`./locale/*.json`、`./icon`→icon.svg）；`files` 数组含 watchdog 目录（bundle 打包面）；`dsh.bundle.patch = "./cordis.patch.yml"`（:23-27）。
- `cordis.patch.yml`（全部 8 行）：只 `insert` 一行插件登记 `id: dsh-strata-watchdog` / `name: dsh-strata-watchdog` / `config.skillDir: 'FILL_IN_YOUR_STRATA_WATCHDOG_DIR'` 占位符，注释「Registers the STRATA watchdog supervisor only; no other row is touched」。
- `icon.svg`：36×36 viewBox，深底 `#111827` + 蓝色柱状 `#38bdf8` + 琥珀放大镜 `#fbbf24`，`aria-label="Strata Watchdog"`。
- `locale/zh.json` / `en.json`：`meta.title`（Strata 守夜人 / Strata Watchdog）、`meta.description`、`meta.detail` 分别指 `docs/DETAIL.zh.md` / `docs/DETAIL.md`。

---

## 2. 自测与安装脚本

### 2.1 `selftest.mjs`（264 行，`node selftest.mjs`，共 21 条 record()）

- 用 `mockContext()`（:27-63）伪造 `ctx.tools/commands/compaction/effect`，加载真实 `index.js`（:76）。断言 `mod.name === 'dsh-strata-watchdog'`、`inject` 排序等于 `['commands','compaction','tools']`（:77-78）。
- **目录布局依赖**：`TEST_SKILL_DIR = resolve(root,'selftest-fixture')`（:82）——插件 apply 必须接受任意 skillDir；fixture 内含 `config.json`（models.default=`qwen4-gsq-rco-official-iq3xs`，proxy.auto_compact.trigger_ratio=0.9）、`runtime/heartbeat.json`（proxy_port=11500、internal_port=11501、base_url=`http://127.0.0.1:11500/v1`、`heartbeat_at: 4102444800`（2100 年，永远「新鲜」）、watchdog_alive=true）、`logs/compaction.jsonl` 两条 `kind:"block_fold"` 记录（字段 `before_tokens` 而**无** `approx_tokens`——插件 summarizeCompaction 会给出 approx_tokens:null，检查项只断言 samples 是数组）。
- 红线组（:120-168）：stub `globalThis.fetch` 钉住「`status.value==='loaded'` 但 `resident:false` 必须报未就绪」「resident=true 才就绪且给出 resident_model」「空 data 不得就绪」「ECONNREFUSED→reachable:false」。
- 拒绝路径组（:177-221）：非法 action `/expected one of start, stop, ping/`、越界 ratio `/trigger_ratio 必须在 0\.1–0\.99 之间/`、空 set `/至少要传 enabled 或 trigger_ratio/`、未知模型 `/未知模型/`、无 agent `/需要一个所属会话/`。
- 有副作用红线：注释（:11）「有意不触发 start / stop / set」；唯一例外是 compaction `set` 越界用例在写盘前 throw，不落盘。会话压缩 mock 返回 `{shadowedSeqs:[1,2,3], shadowedTokenCount:4242, summarySeq:99}`（:52-55），断言翻译成 3/4242/99（:226-230）。
- 清单自洽组（:243-257）：package.json 必备字段 name/version/type/exports/files/dsh；patch 里 `- id:` 与 `name:` 匹配包名；zh/en meta.detail 指向存在的文件；README/DETAIL×2/icon/index.js/cordis.patch.yml 全部可读。
- 清理断言（:235-241）：恰好 5 个 `ctx.effect`（4 工具+1 命令），dispose 后 tools/commands 清空。

### 2.2 `watchdog/selftest-portable.ps1`（39 行）

- `$Src = Split-Path -Parent $MyInvocation.MyCommand.Path`（:9）——**必须在 watchdog/ 目录内运行**。
- 必需文件清单（:11-24，13 项，路径含 `scripts\watchdog_service.py` 等 5 个 py、`_local_guardrails\` 4 个 py、`config.example.json`、`install-watchdog.ps1`、`README.md`）。
- `python -m py_compile` 全部 scripts/*.py 与 _local_guardrails/*.py（:30-31）。
- 配置模板检查（:34-37）：JSON 合法，且**不得**出现机器路径 `C:\\Users|F:\\AI|.workbuddy|F:\\StrataData`。
- 不依赖 `_local_guardrails` 的部署位置，仅按相对路径检查源包。

### 2.3 `watchdog/install-watchdog.ps1`（134 行）

- 参数（:39-51）：必填 `SkillDir/ServerPy/StrataHome/ModelConfig/TokenizerDir`；可选 `ModelKey='qwen4-gsq-rco-official-iq3xs'`、`ModelAlias="$ModelKey,Qwen4-35B-A3B,qwen4-q4km-ngramq8,strata"`、`PeerSkillDir=''`（默认取 SkillDir 同级的 `llama-local-autopilot` :83）、`PythonExe='python'`、`TaskName='StrataLocalWatchdog'`、`-SkipTask` 开关。
- 部署布局（:65-74）：目标建 `scripts/ runtime/ logs/ _STATE/` 四个子目录；**`_local_guardrails` 必须复制到 `SkillDir` 的同级目录**（:70-73 注释明确「守夜人通过 SKILL_DIR.parent / "_local_guardrails" 找护栏」）——与 watchdog_service.py:1440/1629/1662 的 `SKILL_DIR.parent / "_local_guardrails"` 拼法互为契约。
- config 生成（:86-108）：读 `config.example.json`，替换 11 个占位符 `{{SKILL_DIR}} {{SERVER_PY}} {{SERVER_CWD}} {{STRATA_HOME}} {{STRATA_COMPONENTS_DIR}} {{MODEL_CONFIG}} {{TOKENIZER_DIR}} {{PYTHON_EXE}} {{DEFAULT_MODEL_KEY}} {{DEFAULT_MODEL_ALIAS}} {{PEER_SKILL_DIR}}`；`SERVER_CWD = ServerPy 的上上级目录`（:78）。**已有 config.json 不覆盖**（:103-105）。写出无 BOM UTF-8（:106）。
- 语法自检（:110-112）：`python -m py_compile watchdog_service.py strata_lifecycle.py`。
- 计划任务（:114-133）：`pythonw.exe`（找不到回退 python.exe）跑 `watchdog_service.py`，`-AtLogOn` 触发，电池允许+重启 3 次/间隔 1 分钟；已存在则 `Set-ScheduledTask` 更新；最后 `Start-ScheduledTask`。

---

## 3. watchdog/scripts/watchdog_service.py（2111 行，约 90KB，主进程）

### 3.1 顶层常量与状态文件（:37-72）

- `SKILL_DIR = Path(__file__).resolve().parents[1]`（:37）；`CONFIG_PATH = SKILL_DIR/"config.json"`（:38）；`REQUEST_PATH = SKILL_DIR/"runtime/request.json"`（:39）；`HEARTBEAT_PATH = SKILL_DIR/"runtime/heartbeat.json"`（:40）；`LOGS_DIR`/`SERVICE_LOG = logs/service.log`（:41-42）；启动即建 `logs/`、`runtime/`（:43-44）。
- 全部 runtime/logs 状态文件（读写方）：
  | 文件 | 常量行 | 写方 | 读方 |
  | --- | --- | --- | --- |
  | `runtime/heartbeat.json` | :40 | watchdog_loop `dump_json`（:1984-2002，每 service_loop_sec=3s） | 插件 index.js、strata_lifecycle.py、对面守夜人 `_peer_alive_for`（:2067） |
  | `runtime/request.json` | :39 | 插件/CLI 写意图；守夜人在 launch（:670-672）与 shutdown（:712-714）回写 | watchdog_loop（:1912）、ensure_loaded 复用路径（:735-737） |
  | `logs/service.log` | :42 | `note()`（:122-128，追加，**无轮转**） | 插件 tail（LOG_TAIL_MAX=40） |
  | `logs/compaction.jsonl` | :59 | maybe_compact 尾部（:1597-1601，追加，无轮转） | 插件 samples（末 10 条） |
  | `logs/blocks_cache.json` | :60 | compact_blocks 块链（经 H.chain_path 注入） | 同左 |
  | `logs/summary_cache.jsonl` | :62 | `_summary_cache_put`（:1053-1063） | `_summary_cache_get`（:1027-1050，内存 `_SUMMARY_MEM` 上限 256 条 :65） |
  | `logs/digest_cache.json` | :63 | `_digest_save`（:1100-1114，`_DIGEST_MAX=64` :1072 超限按 ts+seq 淘汰最新） | `_digest_load`（:1087） |
  | `logs/compact_archive.jsonl` | :67 | compact_blocks 折叠原文归档（经 H.archive_path） | `compact_archive.apply_recall`（:1775-1778） |
  | `logs/images/` | :68 | compact_blocks 图片落盘（经 H.images_dir） | 召回引用 |
  | `logs/recall_ledger.json` | :69 | apply_recall | apply_recall |
  | `logs/server-<时间戳>.log` | :565 | 引擎服务端 stdout/stderr（launch 重定向 :651-661） | 人查/heartbeat.log_path 指针 |
- 进程内状态：`CFG/CFG_MTIME/_CFG_RELOAD_FAILED` 哨兵（:49-52）；`SRV = {"pid","model_id","model_key","started_at","log_path"}`（:53-54，**模型生命周期唯一表示**，落盘面即 heartbeat.json 的 model_key/model_id）；`LOCK`（:55）；`LAST_RELAY={"at"}`（:56）；`_FALLBACK_SEEN`（:57）；`PEER={"last_fail"}`（:491）；`_TOK/_CTX` 缓存（:781-782）。
- `CHAT_PATHS = ("/v1/chat/completions","/v1/messages","/chat/completions","/v1/completions","/completions","/completion")`（:71-72）——注意比 config hotload_on_paths 多一条 `/completions`。
- 六段交接模板：`COMPACT_SECTIONS = ("任务目标","未了请求","硬约束","已完成","当前进度","下一步")`（:76）+ `COMPACT_PROMPT`（:77-92）+ `HUGE_CHUNK_PROMPT`（:94）/`HUGE_REDUCE_PROMPT`（:100）。
- `_NO_PROXY = build_opener(ProxyHandler({}))`（:47）绕开系统 http_proxy；`CREATE_NO_WINDOW=0x08000000` 全子进程统一加（:112）。

### 3.2 进程/端口工具（:158-313）

- `proc_alive`（:158，OpenProcess QUERY_LIMITED）；`cpu_seconds`（:168，GetProcessTimes 100ns→秒）；`port_busy`（:189，connect_ex 0.8s）。
- `kill_tree`（:195-212）：先 `taskkill /PID x /T /F`（30s 超时），失败回退 kernel32.TerminateProcess。
- `engine_pids(name=None)`（:215-251）：`tasklist /FI "IMAGENAME eq …" /FO CSV /NH`，按 models[].engine_image + lifecycle.engine_image（默认 `strata.exe`）并集枚举；:218 注释记录 2026-11-25 修过的 parts[0]/[1] 错位 bug。
- `wait_engines_gone(timeout)`（:254-260）1s 轮询；`port_owner`（:263-280）`netstat -ano` 解析 LISTENING。
- `reap_orphans(force=False)`（:286-313）：60s 节流（`_LAST_REAP` :283/:295）；清内部端口占用者 + 全部残留引擎，等 `engine_exit_timeout_sec`（默认 90）。

### 3.3 配置解析（:319-343）与多模型路由（:351-482）

- `current_cfg()`（:319-334）：按 mtime 热重载；读失败用哨兵保持旧 CFG。这就是「插件 set 后 ≤3s 热重载生效」的实现基础。
- `internal_port()`（:337）= `cfg.server.port`（模板 11501，**必需键**）；`proxy_port()`（:341）= `cfg.proxy.listen_port` 默认 11500。
- `model_table()`（:351-360）：跳过 `default`/`default_note`/非 dict/无 model_id 项；`model_names(key,item)`（:363-367）= key + model_id + 逗号切分 alias 去重。
- `pick_model(body)`（:370-400）：按请求体 model 字段匹配；剥 `strata-` 前缀再配（:384-385）；不中回退 `models.default`（不在 table 则任取第一个），同名只告警一次（:396-399）。
- `active_key()`（:403-405）：SRV.model_key 仍在 table 才算。
- `effective_server(key=None)`（:408-426）：server 段为基线，models[key] 覆盖字段集 `("entry","cwd","config","model_id","env","ctx_size","tokenizer_dir","prompt_overhead_tokens","vision_max_tokens","extra_args","engine_image")`（:421-423）。
- `merged_models(upstream)`（:429-463）：把全部登记 id/alias 合成进 `/v1/models`，一律 `{"value":"loaded", "resident":…}`；**resident 真值判定两行：:444 `it["status"] = {"value": "loaded", "resident": bool(names & active_names)}`（对上游条目）与 :452 `"resident": key == active`（对合成条目）**。附 `meta.n_ctx` 与 `alias_of`。
- `ready_ok(port, timeout=2.0)`（:466-482）：`GET http://127.0.0.1:{port}/v1/models`，任一条 `status.value=='loaded'` 即真。⚠️ 语义辨析：守夜人内部一律以 `internal_port()`（引擎原生口 11501，payload 真实）调用（:730/:760/:1962/:1989）；而 11500 代理口的 value 是被 merged_models 合成的——index.js/README 的 resident 判据针对的是代理口。两者口径不同、各自成立，重构时不能混用。

### 3.4 llama 互斥（:491-557 + 尾部补丁 :2055-2108）

- `peer_model_alive()`（:508-523）：先读对面 `runtime/heartbeat.json`（running/server_pid），再探 `peer_internal_port`（默认配置 18081）——代理口常开不能判。
- 原版 `maybe_evict_peer(reason)`（:526-557）：enabled 且对面活着且距上次失败 ≥60s 才 `subprocess.run([_peer_python(), script, "stop"], timeout=cfg.peer_autostop.timeout_sec 默认150, CREATE_NO_WINDOW)`；script 默认 `scripts/llama_lifecycle.py`（:536）。
- **模块尾部幂等补丁**（:2055-2108，在 `if __name__` 之前执行）：`if not globals().get("_MULTIPEER_PATCHED")`（:2059）→ 存 `_ORIG_MAYBE_EVICT_PEER`（:2061）→ 重定义 `_peer_alive_for`（:2063-2071，额外认 `hb.engines`）与 `maybe_evict_peer`（:2073-2107）。`peer_autostop.peers` 列表存在则逐个驱逐（`_peer_alive_for` + `PEER.last_fail` 共用 60s 冷却），否则回落原单 peer 实现。注意 :2094 的 subprocess.run 无 text=True（与原版 :542 不同，r.stderr 为 bytes，日志 `%s` 打印不受影响因未拼接 stderr 文本）。调用点在 `launch`（:645）与 `ensure_loaded`（:728），签名不变。

### 3.5 STRATA 服务端拉起/停止

- 命令行构造 `build_cmd(key)`（:563-576）：`[srv["python"], srv["entry"], "--engine", srv.get("engine","strata"), "--config", srv["config"], "--host", srv.get("host","127.0.0.1"), "--port", str(srv["port"])]` + `extra_args`（shlex posix=False，:573-575）。返回 (cmd, log_path=`logs/server-%Y%m%d-%H%M%S.log`)。
- `fix_engine_paths(key)`（:579-626）：模型 config json 的 `exe` 不存在时，按 `cwd/engine/engine-component.json` entrypoint → `cwd/engine/<name>` → `cwd/<name>` 顺序找替代并回写；全失败仅告警按原样启动。`json_load_quiet`（:629-635）。
- `launch(key)`（:638-675）：key 缺省 = active_key 或 models.default；顺序：`maybe_evict_peer` → `fix_engine_paths` → Popen（cwd= srv.cwd 或 SKILL_DIR，env 叠加 srv.env，stdout→新日志 fh，stderr=STDOUT，CREATE_NO_WINDOW）→ 改写 SRV → **回写 request.json `{action:'start', model_key:key, last_use:now}`**（:670-672）→ 刷 LAST_RELAY。
- `shutdown(reason)`（:678-716）：kill_tree(SRV.pid) → 残留 engine_pids 逐个补刀 → `wait_engines_gone(lifecycle.engine_exit_timeout_sec 默认90)` → 内部端口释放轮询（20s 上限、0.5s 步进，:700-707）→ SRV 清空 → `_invalidate_model_caches` → request.json 回写 `{action:'stopped', last_use:0, model_key:null}`。reason 实际取值："request-stopped"/"model-switch"/"idle-timeout"/"watchdog-exit"。
- `server_up()`（:719-720）= SRV.pid 活着。
- `ensure_loaded(body, timeout)`（:723-769）：`pick_model` → 先 `maybe_evict_peer`（拿锁外）→ LOCK 内：已就绪且 model_key 相同→只刷 request.json 返回 True；不同→`shutdown("model-switch")` 继续；没起→端口被占先 `reap_orphans` 再占则放弃返回 False；残留引擎等 `engine_exit_timeout_sec`（超时再 kill + `wait_engines_gone(30)`）→ `launch(want)`。锁外 0.5s 轮询 `ready_ok(internal_port())` 直到 timeout；期间进程死了且端口空则补 launch。timeout 来源：`_do_relay` :1750 传 `float(current_cfg()["lifecycle"]["startup_timeout_sec"])`——**硬索引，config 缺键会 KeyError**（对照 index.js:345 有 `?? 420` 兜底）。

### 3.6 HTTP 服务器与全部路由

只监听 **代理口 11500**（`ThreadingHTTPServer((listen_host 默认 0.0.0.0, listen_port 默认 11500), ProxyHandler)`，main :2024-2040）。11501 是被托管的 serve/server.py 自己的内部口，本进程对它只发起探测/转发，不监听。

`ProxyHandler(BaseHTTPRequestHandler)`（:1684-1888）：`protocol_version="HTTP/1.1"`、`server_version="strata-autopilot-proxy"`、`timeout=3600`（:1685-1687）。

| 方法+路径 | handler | 行号 | 语义 |
| --- | --- | --- | --- |
| GET/HEAD `*/v1/models`（且 `wake_on_models_probe`） | `_do_relay` 内联短路 | :1740-1745 | 直接 200 `merged_models({"data": []})`，**不叫醒模型**、不转发 |
| POST/PUT 前缀 ∈ `proxy.hotload_on_paths` | `_do_relay` 主管线 | :1747-1782 | `ensure_loaded`（失败 504 :1750-1752）→ `_apply_guardrails` → `_apply_external_state` → `merge_leading_systems` → `maybe_compact` →（`recall_enabled` 默认 True）`compact_archive.apply_recall` → 转发 |
| 其它方法/路径且 `not server_up()` | `_do_relay` | :1783-1786 | 503 `{"error": "local model not loaded"}`，不打扰模型 |
| 其它方法/路径且引擎在跑 | `_do_relay` 通用转发段 | :1787-1824 | 剥 HOP_HEADERS、Host 改内部端口，转发并回写 |
| OPTIONS 任意 | `do_OPTIONS` | :1887-1888 | 无条件 200 `{}`（不走 _relay） |

- 方法入口：`do_GET` :1872 / `do_POST` :1875 / `do_PUT` :1878 / `do_DELETE` :1881 / `do_HEAD` :1884。`_read_body`（:1702-1718）支持 chunked 请求体；`HOP_HEADERS` 剥接 (:1608-1611)。
- 响应改写头：压缩发生时 `X-Context-Compacted: "<method> dropped=N A->B tokens in Xs"`（:1804-1810）；外置状态注入时 `X-External-State: "injected=… loop_break=… sim=…"`（:1811-1816）。
- **SSE 转发**：`_stream_body`（:1826-1860）——HTTP/1.0 客户端退化为整读整发；否则 `Transfer-Encoding: chunked` **逐块转发**：`read1(16384)` 有多少吐多少（:1837-1843 注释记录 read 与 read1 的憋包实测 3.61s vs 0.30s），每块写 `"%X\r\n"+chunk+"\r\n"` 并 `wfile.flush()`，且**每块刷新 `LAST_RELAY`**（:1850，防长流式被空闲判定误杀）。结束写 `0\r\n\r\n`。即：是逐 chunk 透传，无缓冲整包。

### 3.7 空闲卸载与守夜循环（:1894-2010）

`watchdog_loop()`（main :2038 起为 daemon 线程）每 `service_loop_sec`（默认 3）：
1. 读 request.json：`action != "start"` 且在跑 → LOCK 内 `shutdown("request-stopped")`（:1918-1924）。
2. `action == "start"` 且没跑 → LOCK 内：port_busy→reap_orphans→仍占则跳过；残留引擎 wait_engines_gone；`want = req.model_key or models.default` → `launch(want)`（:1928-1945）。**「插件写意图即可」的落实点在此。**
3. 活跃度三信号取 max（:1947-1971）：服务端进程 CPU 增量 > `cpu_activity_delta_sec`（0.05）、引擎进程 CPU 增量、`req.last_use`、`LAST_RELAY.at`；首次从 not-ready 转 ready 时重置倒计时（:1962-1966）。
4. `auto_unload_on_idle`（lifecycle 键，默认 True，:1907）且 `idle >= idle_timeout_sec`（默认 300，:1908）→ `shutdown("idle-timeout")`（:1973-1979）。
5. 写 heartbeat.json（:1984-2002），键集与 DETAIL.md:9 一一对应：`watchdog_pid, watchdog_alive, heartbeat_at, running, healthy, server_pid, model_id, model_key, internal_port, proxy_port, base_url, uptime_sec, idle_sec, idle_remaining_sec, idle_timeout_sec, auto_unload_on_idle, log_path`（healthy 仅 running 时探测 `ready_ok(internal_port())`）。每 >30s 记一条心跳日志（:2004-2006）。

`main()`（:2016-2050）：load CFG→reap_orphans(force=True)→fix_engine_paths()→起 loop 线程→serve_forever；KeyboardInterrupt 退出前 `shutdown("watchdog-exit")`（:2048-2049）。

### 3.8 上下文压缩管线（:772-1602）

**token 估算**
- 粗估 `approx_tokens`（:884-894）：CJK×0.48 + 其它×0.28 + 1。
- 精确 `exact_tokens`（:969-1006）：懒加载 `tokenizer()`（:791-820，从 `effective_server().tokenizer_dir` 读 vocab.json/merges.txt/token_type.json/tokenizer.json，实例化 `strata_tokenizer.Tokenizer(tokens, merges, types, pre or "qwen35", special_ids)`）；每条 `len(encode(msg_full_text))+12`（:984）；`msg_sig` sha1 进 `_EXACT_TOKEN_LEDGER`（:953-954，上限 8192）；tools schema 同账本（key 前缀 `sc:`）；加 `prompt_overhead_tokens`（默认 64，:1002）；图片按 `vision_max_tokens`（默认 300）×张数（:948/:997）；分词器不可用返回 None→调用方回退粗估。STRATA 无 /tokenize（实测 404，:774-776 注释）。
- `msg_content` 把图片 part 换成 `[图片]` 占位（:845-869，防 base64 进估算/摘要请求）；`tool_call_text` 把 tool_calls 还原进账（:897-922）；`approx_msgs_tokens` 每条 +6、整体 +8（:945-949）。
- `model_ctx()`（:823-842）：优先引擎 `/props`→`default_generation_settings.n_ctx`，按 key 缓存 120s；回退配置 ctx_size，再回退 131072。

**触发与主流程 `maybe_compact(raw, path)`（:1396-1602）**
- 门：`auto_compact.enabled` 且 `path.startswith(CHAT_PATHS)`（:1400）；`len(msgs) < 2` 不动（:1408）。
- `budget = max(1024, ctx - reserve)`，`reserve = max(reserve_for_reply 默认2048, body.max_tokens)`；`line = budget * trigger_ratio(默认0.90)`（:1414-1418）。粗估 < line×0.7 直接放行（:1420-1422）；精确称重仍 ≤ line 放行（:1424-1427）。
- **阶段一：不可变历史块折叠（首选）**（:1434-1465）：`blocks_enabled` 默认 True（:1438，false 强制走滚动兜底做回归对照）；`sys.path.insert(0, SKILL_DIR.parent/"_local_guardrails")`（:1440-1442）→ `import compact_blocks` → **`compact_blocks.fold(msgs, model=model_key, ac=ac, budget=budget, line=line, body=body, H={...})`**（:1444-1454）。H 注入的回调契约：`full_text=msg_full_text, tool_text=tool_call_text, clip=clip_by_tokens, approx=approx_tokens, token_est=approx_msgs_tokens, summarize=lambda t: summarize_transcript(t, model_key, ac), skeleton=dropped_digest, chain_path=str(BLOCKS_PATH), note=note, archive_path=str(ARCHIVE_PATH), images_dir=str(IMAGES_DIR), sections=COMPACT_SECTIONS`。成功则 `info.update(rounds=1, method=binfo["method"], dropped, after_tokens, n_blocks, covered, folded_new, partial, stable_prefix_tokens, distilled)`（:1457-1462）；异常退回阶段一兜底。
- **阶段一兜底：滚动摘要**（:1467-1554）：≤`max_rounds`（默认 3）轮；head 最多取前 2 条 system（:1473）；`goal_anchor`（:1284-1298）取最早 user 原文永远逐字保留；`cut_at = len-1-keep_recent_messages`（默认 4）；`digest_lookup/digest_store` 增量复用已压前缀（:1493-1500/:1517-1532，method 记 "reuse" 或 "summarize+append"）；transcript 截断上限 `min(budget*0.6, summary_input_max_tokens 默认60000)`（:1513-1515）；摘要失败→`dropped_digest` 骨架（:1539-1543）→再不行只写「较早 N 条对话已被移除」（:1545）；重组 = `_head_with_marker(head, marker) + [anchor] + middle + [last]`（:1547-1549；`_head_with_marker` :1330-1344 把标记并入第 0 条 system，规避 Qwen 模板「System message must be at the beginning」500）。
- **阶段二：巨型单条 map-reduce**（:1556-1586）：`huge_message.enabled`；deadline = 进入时刻 + `budget_sec`（默认 300）；两轮扫描，第二轮才允许动 system（`touch_system_only_if_needed` 默认 True，:1561-1566）；`biggest_msg_index`（:1347-1362，min_tokens 默认 8000，多模态 list content 不碰）；`summarize_huge`（:1240-1268：`split_for_summary` 按行聚合切 chunk_tokens=6000，≤max_chunks=30 段各摘 chunk_summary_tokens=384，合并后仍超 `summary_max_tokens×1.5` 再 reduce）；摘要失败 `clip_by_tokens(text, line*0.7)` 标 "trim"；**替换时剥掉 tool_calls 只留其余键**（:1575，防参数原样占上下文）。
- 摘要执行器 `summarize_with(text, model, system_prompt, max_tokens, timeout)`（:1143-1206）：>8000 粗估 token 自动加一次「砍半重试」（:1151-1154）；`cache_summaries` 默认 True 命中 `summary_cache.jsonl`（:1157-1165）；POST 内部端口 `/v1/chat/completions`，temperature 0.1、`chat_template_kwargs={"enable_thinking": False}`（:1178；:1175-1177 注释：`reasoning_budget_tokens=0` 语义相反不可用）；正文空时兜底读 `reasoning_content`（:1189-1191）；全失败返回 `(None, "trim")`。
- 写回：`body["messages"] = out_msgs` 全量重序列化（:1591-1602）+ 追加一条 compaction.jsonl 记录（字段见 :1429-1431/:1457-1462/:1592-1593：ts/model/approx_tokens/trigger_tokens/after_tokens/dropped/rounds/method/elapsed_sec/partial/n_blocks/covered/folded_new/stable_prefix_tokens/distilled/huge_chunks/ctx/budget/reserve/trigger_ratio）。两阶段都没动手则返回原 raw 且不记（:1588-1589）。
- 请求头可观测性：`X-Context-Compacted`（见 3.6）。

### 3.9 Guardrails / External State 接入点

- 顺序固定（:1754-1767 注释）：**护栏 → 外置状态 → system 合并 → 压缩 → 召回**，全部在 ensure_loaded 成功之后、转发之前；压缩 head 保留前 2 条 system 故位置 0 的契约前缀压不掉（:1654-1655 注释）。
- `_apply_guardrails(body, path)`（:1614-1648）：延迟 `from guardrails import run_guardrails`；调 `run_guardrails(payload, path, current_cfg(), log=note, think_off=_think_off)`；`_think_off` 闭包写 `chat_template_kwargs.enable_thinking=False`（:1634-1640）；bytes/dict 同型进出；任何异常原样放行。
- `_apply_external_state(body, path, state_dir)`（:1651-1681）：门 `proxy.external_state.enabled`；延迟 `from external_state import run_external_state`；调 `run_external_state(body, path, cfg, sd, log=note, think_off=_think_off)`，`sd = es_cfg.state_dir or SKILL_DIR/"_STATE"`（:1675，模板值 `{{SKILL_DIR}}/_STATE`）；返回 (body, info)，info 进 X-External-State 头。
- 召回：`from compact_archive import apply_recall`（:1775）→ `apply_recall(body, archive_path=ARCHIVE_PATH, ledger_path=RECALL_LEDGER_PATH, note=note)`（:1776-1778），门 `auto_compact.recall_enabled` 默认 True。
- `merge_leading_systems(raw)`（:1365-1393）：多条字符串 system 合并为第 0 条一条（多模态 list content 原样保留、不重排）；已合规时**字节原样返回**（防打碎前缀缓存，:1381-1382/:1393）。

### 3.10 配置键默认值汇总（代码读取点）

`server.port`（无默认，必需 :338）、`server.python/entry/config/port`（build_cmd :566-571 硬索引）、`proxy.listen_host` 0.0.0.0（:2025）、`proxy.listen_port` 11500（:342/:2026）、`relay_timeout_sec` 3600（:1795）、`hotload_on_paths` []（:1735）、`wake_on_models_probe`（:1742 真值判断，无默认→缺键=不短路）、`auto_compact.*`（见 3.8）、`guardrails.*`（在 guardrails.py 内读）、`external_state.*`（:1659-1675）、`lifecycle.auto_unload_on_idle` True / `idle_timeout_sec` 300 / `service_loop_sec` 3 / `cpu_activity_delta_sec` 0.05（:1907-1910）、`startup_timeout_sec`（**无默认硬索引** :1750）、`engine_exit_timeout_sec` 90（:312/:682/:751/:1940）、`engine_image` "strata.exe"（:232）、`ready_path`（模板有 /v1/models，代码实际写死 :473）、`peer_autostop.*`（:494-557/:2073-2107）。

### 3.11 日志与轮转

- `note()` 只追加 `service.log`（:122-128），compaction.jsonl / summary_cache.jsonl / compact_archive.jsonl / server-*.log 也只追加或按 launch 新建。**整个 V1 没有任何轮转/清理逻辑**（唯一有界的是内存 `_SUMMARY_MEM`≤256、`_DIGEST_MAX`=64、`_EXACT_TOKEN_LEDGER`≤8192）。长期运行文件无界增长是已知债务。

---

## 4. watchdog/_local_guardrails/ 四文件 —— 公开 API 与被使用子集

**总体定位**：llama / strata 两个守夜人共用的护栏模块，部署时必须放在技能目录同级（install-watchdog.ps1:70-73；watchdog/README.md:83）。所有模块零依赖守夜人内部——文本提取/摘要/日志回调全部由宿主经参数注入。除 `strata_tokenizer.py` 外均只用标准库（difflib/json/hashlib/base64/re/threading/os/tempfile/pathlib/time）。

### 4.1 `guardrails.py`（350 行）——循环/思考泛滥/目标偏离护栏

**唯一公开入口**：`run_guardrails(body: dict, path: str, cfg: dict, log=None, think_off=None)`（:270）→ `(body, info|None)`；本函数**永不抛异常**（整体 try :273-350，异常时 `log("护栏异常，原样放行…")` 返回原 body）。
- 门：`cfg["proxy"]["guardrails"].enabled`（默认 **False**，:275；模板显式 true）且 `path.startswith(CHAT_PATHS)`（:53-54，六条与 watchdog_service.py:71-72 逐字相同——**三份复制**：guardrails.py:53、external_state.py:46、watchdog_service.py:71）。
- 三段干预：① 预防规则注入 `_inject_rules`（:230，幂等标记 `RULES_MARK`「【本地模型作业护栏，必须遵守】」:56；只给有 ≥`min_prior_assistant`（默认 1，:288，**文档未列**）条 assistant 历史的请求注入；`detect_repeat=False` 时走 goal_only 只贴目标锚避免与 llama loop_guard 打架）；② 检测 `_repeat_state`（:141，same-tool 优先/相邻同文本）与 `_flood_state`（:170，末尾 4 轮内 ≥2 次 reasoning≥flood_min_chars(400) 且 r≥ratio(3.0)·max(c,1)）；③ 干预 `_gate` 硬纠正（:194，标记 `【作业纠正】`）+ 目标重锚（`【回到最初的任务】` :58）+ 粘性关思考（`_STICKY` dict :250，命中续 `sticky_think_off_turns`（默认 3）轮；关思考动作由调用方 `think_off` 适配器执行）。
- 读的全部 cfg 键（:274-330）：enabled、inject_rules(默认True)、detect_repeat(默认**False**)、repeat_detect_after(2)、text_repeat_min_chars(80)、text_repeat_similarity(0.90)、detect_reasoning_flood(True)、flood_min_chars(400)、flood_ratio(3.0)、reinject_goal(True)、min_prior_assistant(1)、sticky_think_off_turns(3)。**⚠️ 文档字符串 :44 承诺的 `think_off_on_hit` 键在代码中从未被读取**（config.example.json 里该键为死键）。
- 幂等细节：`_append_turn`（:217-227）对话以 assistant 结尾时（prefill/续写）不追加 user 而改写 system——规避 llama.cpp「2 or more assistant messages at the end」400。
- 私有函数清单：`_part_text`(:72)/`_content`(:83)/`_reasoning`(:90)/`_norm`(:97)/`_assistant_texts`(:102)/`_tool_steps`(:116，sig=`name(json-sorted-args[:400])`)/`_similar`(:156，difflib 头尾 1500 字符双段取 min)/`_first_task`(:183，首条 user 截 1600)/`_append_or_insert`(:210)/`_sticky_take/set/clear`(:253/:261/:266)。
- **watchdog 用到的子集**：仅 `run_guardrails`，调用点 watchdog_service.py:1632（延迟 import :1629-1631）。

### 4.2 `compact_blocks.py`（414 行）——不可变历史块折叠引擎

**唯一公开入口**：`fold(msgs: list, *, model: str, ac: dict, budget: int, line: float, body: dict, H: dict) -> (新消息列表|None, info|None)`（:155-156）。另导出 `msg_sig(m,H)`（:66，链校验用签名 sha1(role\0full_text\0tool_text)）。
- H 注入契约（:161-163 docstring + 宿主 :1446-1454 实际传参）：必含 `full_text/clip/approx/token_est/summarize/chain_path`；可选 `tool_text/skeleton/note/head_systems/archive_path/images_dir/sections`。
- 算法骨架（对重构等价性最关键）：head=前 `head_systems`(默认 2，:166) 条 system 原样；尾部窗口 `n-keep_recent-1` 向左回退对齐回合边界（:184-194，绝不拆散 assistant(tool_calls)+tool 簇、不留孤儿 tool）；任务锚点=head 后第一条非空 user，截 `anchor_max_tokens`(默认 2000) 永远原文保留（:196-205）；链找回 `_chain_key(model, sigs[:3])`（:80），逐块重放只认签名逐条对上的前缀（:224-238）；**冻结块模板字节不变**——PREAMBLE（:93-98）只贴第 0 块（:105-109 `idx==0` 才拼），块头 `【历史块 B%02d · 折叠 %d 条】`（:101），role=user；全折循环 :314-392（帽：`max_blocks_per_call` 缺省按料量自适应 `max(10, max(line,fold_tokens)/max_chunk+2)` :298-299、时间帽缺省 `min(1800,max(300,max_blocks*45))` :304、单段 `block_max_chunk_tokens`(6000) :285；迟滞：剩料<`block_min_tokens/2` 且已放得下则留到下批 :317-318；段切点对齐 tool 回合 :327-328）；摘要输入统一受 `summary_input_max_tokens` :344-350；成功块即写链（tmp+replace :146-150）+ P1 归档 `compact_archive.archive_segment`（:374-382，失败不影响块链）；摘要失败→**临时骨架块不落链不占 sigs**（:384-392，下轮重试转正）；P5 蒸馏（:242-265，总量超 `block_summary_cap_ratio`(0.15)·line 时折最老块）与结构门禁（:354-360）两处 `from compact_gate import …`——**compact_gate.py 不在本仓库**，独立部署时每次触发都会记「蒸馏/门禁异常（跳过）」后走直通。info 键：method/dropped/n_blocks/covered/folded_new/distilled/partial/stable_prefix_tokens（:403-413；partial 语义 :407-412：碎料不算）。链文件 `{"v":2,"chains":{}}`，`CHAIN_MAX=24` 超限按 ts 淘汰（:32/:141-145）。
- ac 读取键：head_systems、anchor_max_tokens、keep_recent_messages、block_min_tokens、block_max_chunk_tokens、max_blocks_per_call、block_time_budget_sec、block_summary_cap_ratio、block_distill_enabled(True)、summary_gate_enabled(True)、gate_extractive_max_chars(4000)、summary_input_max_tokens。
- **watchdog 用到的子集**：仅 `fold` + H 字典（watchdog_service.py:1440-1454）。

### 4.3 `compact_archive.py`（361 行）——折叠原文归档 / 哨兵召回 / 图片落盘

公开函数全清单：
| 函数 | 行 | 职责 |
| --- | --- | --- |
| `note_noop(_msg)` | :38 | 缺省日志回调 |
| `image_placeholder(part)->str` | :62 | 图片统一占位 `[图片已归档 img=<sha12> bytes=N，可用 recall 找回]`（称量/摘要/归档三视图共用保链 key 稳定） |
| `is_image_part(p)` | :70 | image_url part 判定 |
| `count_images(msg)` | :74 | 数多模态消息张数 |
| `message_view(msg)->str` | :81 | 归档视图：图片只留占位绝不带 base64 |
| `image_token_cost(cfg)` | :97 | 读 `image_max_tokens` 或 `vision_max_tokens`，缺省 `DEFAULT_IMAGE_TOKENS=1024`（:35） |
| `approx_msgs_with_images(msgs, approx_text, cfg)` | :106 | 粗估+图片固定计量的通用组合器 |
| `scrub_msg(msg, images_dir, note)` | :139 | 归档副本：data URI 落 `images/<sha12>.<ext>` 换占位；http(s) 外链不下载（:116-117） |
| `archive_segment(archive_path, images_dir, *, model, chain_key, bid, sigs, seg, note)->int` | :180 | 折叠段逐条追加 JSONL（行 schema `v/ts/model/chain/block="B%02d"/seq/sig/role/images/msg` :195-200）；`_SEEN` 按 sig 去重，写失败回滚内存标记下轮重试（:214-215） |
| `iter_records(archive_path)` | :220 | JSONL 惰性读 |
| `grep(archive_path, pattern, limit=50, chain=None)` | :234 | 正则(坏 pattern 退 escape)关键词搜 |
| `blocks(archive_path, bid=None, chain=None)` | :259 | 列块/取块（B03/3/003 等价） |
| `apply_recall(raw, *, archive_path, ledger_path, note)->(bytes, info|None)` | :313 | **模型哨兵召回主入口**：扫末尾 8 条 assistant 文本+tool 参数的 `【RECALL block=B..】`（`RECALL_RE` :29 大小写不敏感、B 前缀可省）→ 命中块拼「一次性 user 消息」追加到 messages 末尾（用完即弃不进前缀）→ ledger 按 `chain:bid` 去重（:338-341）→ 返回重序列化 bytes + `{"injected":[…]}` |

- **watchdog 用到的子集**：`apply_recall`（watchdog_service.py:1775-1778，门 `recall_enabled` 默认 True）；`archive_segment` 由 compact_blocks 内部经 H.archive_path 调用（compact_blocks.py:376-379）。docstring :12 提到的宿主脚本 **`compact_recall.py`（--grep/--block/--list/--to-file）不在仓库内**——人工召回通道目前无载体。

### 4.4 `external_state.py`（1503 行）——外置任务记忆（契约/进度/摘要/留档）

- 状态文件布局（:12-15）：`_STATE/CONTRACT.md`（任务契约：目标原话+硬约束+完成标准，外部写模型只读）、`_STATE/progress.json`（done/current/pending+evidence）、`_STATE/summary.md`（滚动摘要，每轮基于原文重写）、`_STATE/log/turn-*.md`（每轮原文留档）；换任务时旧文件归档到 `_STATE/archive/`（`_MAX_ARCHIVES=40` :528，`_unique_archive_path` :513）；`_meta.json` 边车（:461-511）记锚定状态与换任务投票。
- 公开函数（其余全 `_` 私有）：`contract_unfilled(contract)->bool`（:430，空模板判定）、`load_state(state_dir)->dict`（:693，读三文件+progress）、`format_prefix(state,c,loop_hit=None)->str`（:774，契约+进度+摘要拼注入文本）、`inject_state(msgs,state,c,loop_hit=None)->bool`（:881，幂等注入位置 0 system；`_split_stable_volatile` :860 把稳定契约留头、易变段挪尾吃前缀缓存）、`detect_loop(msgs,c)->tuple|None`（:907，difflib 相邻 assistant 相似度≥`loop_break.similarity`(0.85)）、`loop_break(msgs,c,log=None)`（:929，注入 `【循环硬中断】` + 重灌契约）、`record_turn(state_dir,body)->bool`（:940，本轮 user/assistant 原文留档）、`auto_maintain_state(state_dir,payload,c,log=None)->dict`（:1208，纯规则零模型：空契约自动锚定 + 滚动摘要重写 + progress 维护；返回 {anchored,summarized,…}）、`run_external_state(body,path,cfg,state_dir,log=None,think_off=None)->(body,info|None)`（:1428，**唯一被守夜人调用的入口**）。
- `run_external_state` 管线（:1458-1500）：record_turn → auto_maintain → load_state → loop_break → inject_state → (break 且 `think_off_on_break`) 关思考；**任何路径必返二元组**（:1429-1435 教训注记）；bytes/str/dict 同型进出（:1496-1500）；全函数体 try 兜底「外置状态绝不能挡住正常请求」（:1501-1503）。
- `_DEFAULTS`（:119-141）：enabled=False、inject_contract/progress/summary=True、record_turns=True、auto_maintain=True、auto_contract_min_chars=30、auto_summary_items=6、split_head_state=True、loop_break{enabled,similarity 0.85,min_chars 80,adjacent,reinject_contract,think_off_on_break 全 True}。
- 工程红线（重构必须原样保留的行为）：`_STATE_LOCK=threading.RLock()`（:54，:49-53 注记 2026-11-28 实测 8 并发写坏 CONTRACT.md）；**留档全量脱敏** `_redact_secrets`（:96-111，九组 `_SECRET_PATTERNS` :73-92 含 PEM/sk-/ghp_/AKIA/bearer/中文口令/key=value；仅落盘面脱敏，发给模型的内容不动 :68-72）；`_write_atomic(redact=True)`（:205）统一落盘口 + `.tmp` 清理（`_cleanup_stale_tmp` :247）；turn 文件名用进程内单调计数防 Windows 15.6ms tick 同名覆盖（:59-63 `_TURN_FILE_SEQ`）；留档上限 `_MAX_TURN_LOGS=300`（:58）、单份 `_MAX_TURN_LOG_CHARS=200_000`（:66）；契约帽 `_MAX_CONTRACT_CHARS=4000`（:360）、进度帽 1200（:365）、前缀帽 `_MAX_PREFIX_CHARS=6000`（:771）；换任务投票 `_TASK_SWITCH_SIM=0.35/_VOTES=2/_MAX_MSGS=6`、重试去重 `_RETRY_DEDUP_SEC=90`（:452-455）；钉住段 `_MAX_PINNED_ITEMS=8/_MAX_PINNED_CHARS=400`（:1085-1086）；ACP 标签剥离 `_ACP_RE`（:1060）。
- **watchdog 用到的子集**：仅 `run_external_state`（watchdog_service.py:1665-1681；state_dir=`external_state.state_dir` 或 SKILL_DIR/_STATE）。

---

## 5. watchdog/scripts/ 其余四脚本 —— 职责与依赖

### 5.1 `strata_lifecycle.py`（167 行）——AI/脚本侧生命周期 CLI
- 定位：与守夜人**同套文件协议**的命令行入口（写 runtime/request.json 意图、读 runtime/heartbeat.json 实况），供 AI 端与 llama 守夜人互斥调用；**没有 start 子命令**（唤醒只能靠发推理请求或写意图，符合「守夜人负责拉起」的单向控制设计）。
- `WATCHDOG_STALE_SEC=40`（:37）、`STOP_TIMEOUT_SEC=150`（:40）；`status_payload`（:89-103）键：watchdog_live/running/healthy/model_id/server_pid/internal_port/proxy_port/base_url/idle_sec/idle_remaining_sec/auto_unload_on_idle/desired_action/log_path。
- 子命令（:158-160 dispatch）：`stop`（:106 写 `{action:"stopped",last_use:0,model_id:None}` 后轮询心跳 150s；退出码 0=卸载成功/6=超时/8=守夜人死并提示先查计划任务）、`status`（0=在跑否则 9）、`ping`（须 hb.running 否则 9；有效则写 last_use）。
- 依赖：纯标准库 + heartbeat/request/三个 JSON 文件布局；被 llama 侧与人工排障使用，watchdog_service.py 反过来以同构方式驱逐 llama 的 `llama_lifecycle.py`（:536）。⚠️ watchdog/README.md:58 声称「插件通过 scripts/strata_lifecycle.py 与守夜人通信」——**不实**，index.js 从不触碰此脚本（见第 7 节）。

### 5.2 `strata_tokenizer.py`（553 行）——byte-level BPE 分词参考实现
- 定位：GGUF 元数据（tokenizer.ggml.model=gpt2、248,320 tokens、247,587 merges、pre=qwen35、chat_template）从权重分离到 pack 的 `tokenizer/` 目录后，本模块是唯一读回器；C++ 移植以它为对拍基准（docstring :1-15）。决定性性质 `decode(encode(s))==s` 精确往返。
- 关键对象：`bytes_to_unicode`（:32 GPT-2 256 字节→可打印映射）、`QWEN35_PATTERN`（:63-71，从 llama.cpp llama-vocab.cpp L396 抄录，`\p{M}` 是命门 :60-62）、`DEEPSEEK3_PATTERNS`（:78-83，序列式切分 `_sequence_findall` :86）、`pre_tokenizer_kind`（:109）、`UnknownPreTokenizer`（:105，未知 pre **拒绝加载**而非回退 :125-129）、`Tokenizer(tokens,merges,token_types=None,pre="qwen35",special_ids=None)`（:120-122；方法 encode/decode/…，另有 from_gguf 装载与 PromptEncoder :421 前缀增量编码）、win32 下 `sys.modules["_wmi"]=None` 规避 CPython 3.12 WMI AV（:18-21）。**第三方依赖 `import regex`（:29）**——违反 README「仅标准库」承诺（第 7 节）。
- 依赖关系：watchdog_service.py `tokenizer()`（:791-820）从 tokenizer_dir 读 vocab.json/merges.txt/token_type.json/tokenizer.json 实例化本模块 `Tokenizer`，仅用于 `exact_tokens`；任何异常（缺 regex、缺文件）→ 返回 None → 粗估回退（:817-819）。被 selftest_strata_compact_sync 以 `WD.tokenizer=lambda: None` 旁路。

### 5.3 `selftest_strata_blocks.py`（261 行）——块折叠离线自检
- importlib 加载 watchdog_service 为 WD（:39-42），把 SUMMARY_CACHE/DIGEST_PATH/BLOCKS_PATH/COMPACT_LOG 指到 tmp（:45-50），stub note/model_ctx(=98304)/exact_tokens(=0)/summarize_with→假六段（:51-79）；CFG 含 blocks_enabled/block_min_tokens 1500/block_max_chunk_tokens 6000/max_blocks_per_call 30/block_time_budget_sec 300、gate 与 distill 关闭（:55-65）。
- 七组用例：全折 n_blocks≥4+链文件存在+锚点保留（:120-130）、同历史复用字节等值零自调（:132-138）、增量只压新尾 prefix≥0.75 且调用≤2（:140-146）、blocks_enabled=false 走旧路（:148-155）、merge_leading_systems 三条 system 合并/合规时字节直通/多模态不动（:157-186）、tool 簇边界不产孤儿 tool 消息（:188-235）、首折不因碎料误报 partial（:237-250）。退出码 0/非 0（:258-261）。依赖**真实** `SKILL_DIR.parent/_local_guardrails/compact_blocks.py`——同样只在部署布局下可跑。

### 5.4 `selftest_strata_compact_sync.py`（501 行）——「与 llama 压缩对齐」7 项加固回归
- 隔离方式同 5.3（:54-64：`WD.model_ctx=lambda:98304` 注释「strata 侧 model_ctx() 无参」、`WD.tokenizer=lambda:None` 逼粗估路径），触发线 `_line=(98304-2048)*0.9`（:149）；history(n,with_tools) 构造器（:116-134）。
- 九节锁死：① 称重口径——tool_call_text/msg_full_text/tools_schema_text 必须把 arguments 与 schema 入账，并断言旧口径<新口径×0.75（:151-192）；② `_head_with_marker` 永不造第二条 system（含块折叠与旧滚动两路）（:194-217）；③ 巨型单条改写后 **tool_calls 必须摘除**（:219-250，断言标记串「原文过长已按」）；④ goal_anchor 任务原文两路都不进摘要（:252-278）；⑤ digest_lookup/digest_store 最长前缀复用+换模型隔离+`_DIGEST_MAX` 上限（:280-316）；⑥ 摘要缓存——`_summary_key` 四要素敏感、成功写盘/清内存后仍可查、**失败不写缓存**（stub `_NO_PROXY.open` 直测真实 summarize_with :333-351）、二次命中 method=cache 且不再发 HTTP（:353-382）、`cache_summaries=false` 时不命中（:384-398）；⑦ dropped_digest 骨架含工具返回/调用参数/发言、空历史空串、`_norm_args` JSON 键序归一、摘要器全挂时 method=trim 且 wire 留骨架清单（:400-432）；⑧ `summary_input_max_tokens=3000` 在块折叠与滚动兜底**两条路径同口径截断**（:434-458）；⑨ 源码字符串契约防回退：watchdog_service.py 必须含 def tool_call_text/msg_full_text/tools_schema_text/goal_anchor/dropped_digest/_head_with_marker/digest_lookup/digest_store、summary_cache.jsonl、digest_cache.json，**不得**再现 `head + [{"role": "system", "content": marker}]` 裸追加，H 字典必须含字面量 `'"tool_text": tool_call_text'` 与 `'"skeleton": dropped_digest'`；config.json 必须含 cache_summaries=true、summary_input_max_tokens、trigger_ratio==0.9「两侧对齐」（:460-488）。
- 退出码 0 全绿/1 任一 FAIL（:496-501）。**依赖三项**：真实 watchdog_service.py 源串（第 9 节）、部署布局的 `_local_guardrails/`（:35/:486 读 compact_blocks 源码）、**SKILL_DIR/config.json**（:478——仓库里只有 config.example.json，故本脚本在 checkout 内直接跑必然 FileNotFoundError，只能在安装后的技能目录跑）。

---

## 6. watchdog/config.example.json 键名树（122 行，全部默认值）

```
models
  default = {{DEFAULT_MODEL_KEY}}
  {{DEFAULT_MODEL_KEY}}: alias(4 别名串), model_id, engine="strata",
    engine_image="strata.exe", entry={{SERVER_PY}}, cwd={{SERVER_CWD}},
    config={{MODEL_CONFIG}}, env{STRATA_DATA_DIR, STRATA_COMPONENTS_DIR,
    STRATA_HOME, PYTHONUTF8="1"}, ctx_size=131072, tokenizer_dir,
    prompt_overhead_tokens=64, vision_max_tokens=300
server: python, engine, engine_image, entry, cwd, config,
  host="127.0.0.1", port=11501, ctx_size=131072
proxy: enabled=true, listen_host="0.0.0.0", listen_port=11500,
  relay_timeout_sec=3600,
  hotload_on_paths=[/v1/chat/completions, /v1/completions, /v1/messages,
    /chat/completions, /completion],           # 注意：无 /completions，代码 CHAT_PATHS 有
  wake_on_models_probe=true,
  auto_compact: enabled=true, trigger_ratio=0.9, reserve_for_reply=2048,
    keep_recent_messages=4, block_min_tokens=1500, summary_max_tokens=1024,
    summary_timeout_sec=180, summary_gate_enabled=true,
    gate_extractive_max_chars=4000, block_distill_enabled=true,
    block_summary_cap_ratio=0.15, summary_input_max_tokens=60000,
    cache_summaries=true, max_rounds=3,
    huge_message: enabled=true, min_tokens=8000, chunk_tokens=6000,
      chunk_summary_tokens=384, max_chunks=30, budget_sec=300,
      touch_system_only_if_needed=true
    # 模板缺失但代码会读的键：blocks_enabled(默认true), block_max_chunk_tokens,
    #   max_blocks_per_call, block_time_budget_sec, recall_enabled(默认true),
    #   head_systems(compact_blocks 默认2), anchor_max_tokens(默认2000)
  guardrails: enabled=true, detect_repeat=true, detect_reasoning_flood=true,
    reinject_goal=true, think_off_on_hit=true, sticky_think_off_turns=3
    # think_off_on_hit 是死键：guardrails.py 从不读；模板也未列 min_prior_assistant(默认1)
  external_state: enabled=true, state_dir={{SKILL_DIR}}/_STATE,
    inject_contract=true, inject_progress=true, inject_summary=true,
    record_turns=true, auto_maintain=true, auto_contract_min_chars=30,
    auto_summary_items=6, split_head_state=true,
    loop_break: enabled=true, similarity=0.85, min_chars=80, adjacent=true,
      reinject_contract=true, think_off_on_break=true
lifecycle: auto_unload_on_idle=true, idle_timeout_sec=300, service_loop_sec=3,
  startup_timeout_sec=420, cpu_activity_delta_sec=0.05,
  engine_image="strata.exe", engine_exit_timeout_sec=90, ready_path="/v1/models"
  # ready_path 代码从不读（写死 /v1/models）
peer_autostop: enabled=true, peer_name="llama", peer_dir={{PEER_SKILL_DIR}},
  peer_script="scripts/llama_lifecycle.py", peer_internal_port=18081,
  timeout_sec=150, $note
  # 尾部三方互斥补丁支持 peers:[{...}] 列表，模板未示例
```

---

## 7. docs 行为承诺 vs 代码 —— 嫌疑点清单

按风险降序（README.md=根、WREADME=watchdog/README.md、DETAIL=docs/DETAIL.md+.zh 同构）：

1. **WREADME:58「插件通过 scripts/strata_lifecycle.py 与守夜人通信」— 不实**。index.js 全文只写文件（request.json/heartbeat.json/config.json/logs）+ 一次 GET /v1/models 探测（index.js:208-226），从不引用 strata_lifecycle.py。文档误导了耦合方向。
2. **WREADME:85「就绪判据 GET /v1/models 里 data[0].status.value=='loaded'」与 README.md:20 / DETAIL.md:17 的 resident 判据自相矛盾**。11500 代理口的 value 是 merged_models 合成的恒真值（watchdog_service.py:444/:452），按 :85 的说法判就绪会永远「就绪」；正确口径是插件用的 `status.resident===true`（index.js:215）。
3. **compact_gate / compact_recall 两个被引用模块不在仓库**：compact_blocks.py:249/:356 `from compact_gate import distill/gate_summarize`，且 `block_distill_enabled`、`summary_gate_enabled` 代码默认 True（compact_blocks.py:245/:354）；compact_archive.py:12 宣称的宿主脚本 compact_recall.py 也不存在。独立部署（技能目录旁没有 llama 侧带 compact_gate 的共享 _local_guardrails）时蒸馏与结构门禁**静默降级**（异常被 catch 只记日志），人工召回通道无载体。
4. **在仓库 checkout 内无法原地运行/自测**：watchdog_service.py:1440/1629/1662/1772 全部取 `SKILL_DIR.parent/"_local_guardrails"`（= 仓库根/_local_guardrails，不存在；仓库副本在 watchdog/_local_guardrails），原地跑时护栏/块折叠/外置状态/召回四链路会**整体静默失效**；selftest_strata_compact_sync.py:35/:478 还额外要求已安装的 `config.json`。整个 V1 的可运行形态只有「install-watchdog.ps1 部署后」，与 selftest-portable.ps1 的「源包自检」不是同一件事——重构验收必须分别定义两种布局下的通过标准。
5. **README.md:57「仅标准库」承诺被 strata_tokenizer.py:29 `import regex` 打破**（第三方包；好在 tokenizer() 有 try/except 回退粗估，watchdog_service.py:817-819，不至于崩）。
6. **WREADME:9「自愈重启」无对应代码**：watchdog_loop 只在 action=start 且没跑时 launch（:1928-1945），引擎在跑期间进程崩溃只能等下一轮 ensure/loop 重拉，且 README.md:19/DETAIL.md:19 明确 STRATA 心跳无 self_heal_restarts 字段——「自愈」措辞过度承诺。
7. **WREADME:17 列出的 `references/` 目录不存在**；**WREADME:67 提到的工具名 `strata_local_status/stop/start` 与实际注册名 `strata_watchdog_*` 不符**（index.js:253/:291/:391）。
8. **config.example.json 键面滞后于代码**：auto_compact 缺 blocks_enabled、block_max_chunk_tokens、max_blocks_per_call、block_time_budget_sec、recall_enabled、head_systems、anchor_max_tokens 的示例（代码默认值见第 3/4 节）；guardrails 段的 `think_off_on_hit`（模板有、guardrails.py 从不读）是死键。
9. **停止等待口径不一致**：插件 `STOP_WAIT_SEC=40`（index.js:25）vs CLI `STOP_TIMEOUT_SEC=150`（strata_lifecycle.py:40）——同一停服动作两个入口判定时限差近 4 倍，文档未提。
10. **startup_timeout_sec 健壮性不对称**：watchdog_service.py:1750 硬索引（缺键 KeyError → 热请求 500），index.js:345 却有 `?? 420` 兜底；配置模板缺该键时两边行为分叉。
11. 小项：`lifecycle.ready_path`（模板:119）代码从不读（ready 探测路径写死 `/v1/models`，watchdog_service.py:473/:1989）；模板 hotload_on_paths 少 `/completions`（CHAT_PATHS 六条 vs 模板五条），走 `/completions` 的请求既不热唤醒也不压缩；selftest-fixture/logs/compaction.jsonl 用 `before_tokens` 字段名，而 summarizeCompaction 输出取 `approx_tokens`（index.js:124-138）→ 插件对 fixture 显示 null（自检只断言 samples 是数组，未锁字段，属弱断言）。

---

## 8. V1 工具接口清单（对外契约表）

| 工具/命令名 | 入参 | 返回关键字段 | 来源 |
| --- | --- | --- | --- |
| `strata_watchdog_status` | `include_log?:bool`, `log_lines?:int(1–40,d15)`, `probe_ready?:bool` | `{skill_dir, watchdog{alive,pid,heartbeat_age_sec,idle_timeout_sec,auto_unload_on_idle}, server{running,healthy,server_pid,model_key,model_id,uptime_sec,idle_remaining_sec,log_path}, intent{action,model_key,desired_model,model_mismatch}, ports{proxy,internal,base_url}, catalogue{default,entries≤12}, compaction{policy{9键},recent≤10}, message}`；include_log 附 log_tail | index.js:253-289（collectStatus:140-196、compactPolicy:109-122、summarizeCompaction:124-138） |
| `strata_watchdog_control` | `action:"start"|"stop"|"ping"`(required), `model?:str` | start→`{action,requested_model,running,model_key,readiness,note}`（readiness 走 GET {base_url}/models 的 resident 判定）；stop→`{action,running,unloaded,note}`；ping→`{action,running,idle_timeout_sec,note}`；未注册 action throw | index.js:291-389（probeReady:208-226、waitFor:228-236） |
| `strata_watchdog_compaction` | `action:"stats"|"set"`(required), `enabled?:bool`, `trigger_ratio?:number(0.1–0.99)` | stats→`{action,policy,samples≤10,note}`；set→`{action,before,after,note}`（整读整写 config.json 仅改 proxy.auto_compact 两键）；越界/空 set throw | index.js:391-461 |
| `strata_compact_session` | 无 | `{folded_messages,released_tokens,summary_seq,note}` 或「没有可压缩的历史…」；compactNow 六类错误码 busy/cancelled/changed/summary/commit/persistence 映射中文 | index.js:463-504 |
| `/strata` 命令 | 无 | 单行摘要 `{kind:'success'|'error',text}` | index.js:511-541 |
| （代理口 HTTP 面，非 DSH 工具）`11500` | OpenAI/Anthropic 兼容体 | 转发/合成；`X-Context-Compacted`、`X-External-State` 两个可观测头；未加载 503、唤醒超时 504 | watchdog_service.py:1730-1824 |
| （文件协议）`runtime/request.json` | 写方：插件/CLI | `{action:"start"|"stopped",model_key,last_use}`——守夜人 3s 轮询消费；守夜人 launch/shutdown 会回写覆盖同键 | watchdog_service.py:39/:670-672/:712-714/:1912-1945 ↔ index.js:325-387 |
| （文件协议）`runtime/heartbeat.json` | 读方：插件/CLI | `watchdog_alive/running/healthy/model_key/proxy_port/internal_port/base_url/idle_remaining_sec/…`（17 键，见 3.7 表） | watchdog_service.py:1984-2002 ↔ index.js:140-196、strata_lifecycle.py:89-103 |

## 附：重构兼容性红线（浓缩）

1. **四工具名+入参 enum+返回 JSON 键名**是宿主/其它 agent 依赖的公开面（第 8 节前 4 行）；locale meta、detail 路径、`/strata` 命令名同属清单契约。
2. **两个 runtime 文件的键语义**（request.json 意图字段、heartbeat.json 17 键）跨 index.js / strata_lifecycle.py / watchdog_service.py / 对面 llama 守夜人四方共用，改任一边即破坏互斥与面板。
3. **H 注入字典字面量与源码串契约**（`"tool_text": tool_call_text`、`"skeleton": dropped_digest`、summary_input_max_tokens 双语义截断 :344-350/:1513-1515）被 selftest_strata_blocks / selftest_strata_compact_sync 第 9 节锁死——重构 watchdog_service.py:1446-1454 或 compact_blocks.fold 签名时必须同步过这两套自检。

