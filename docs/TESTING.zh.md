# TESTING — STRATA 守夜人 V2.1 测试与门禁

> 本文档对应规范 §16（自动化测试与质量门禁）、§17（Windows + STRATA 实机验收）、§18（量化性能与可靠性对比）、§21（最终交付物与完成定义）。
> 覆盖范围：G1–G10 门禁逐条状态、测试运行方式、部署布局舞台要求、Node 插件自测、Windows 并发 `os.replace` 陷阱与回归锁位置、故障注入清单、实机验收项清单。
> 读者：执行验收的工程师、审查人、项目负责人。
> 状态口径（规范 §16 尾句）：**只能使用 PASS / FAIL / BLOCKED / NOT RUN**；**未执行的测试不得标记 PASS；Mock 结果不得冒充真实 GPU/STRATA 实机结果**。
> 相关文档：[架构](./ARCHITECTURE.zh.md)、[接口契约](./API.zh.md)、[配置 Schema](./CONFIGURATION.zh.md)、[迁移方案](./MIGRATION.zh.md)、[CI 与门禁设计](./design/ci-and-gates.md)、[运维脚本](./design/operations-scripts.md)、[ADR-011 兼容与迁移](./adr/011-compatibility-migration.md)。

---

## 1. 门禁总表（G1–G10）

退出标准一列为规范 §16 原文 **[已验证]**；「当前状态」按本轮实测填写，**未执行者一律 NOT RUN / BLOCKED**。

| 门禁 | 测试范围（规范原文） | 退出标准（规范原文） | 当前状态 | 证据 |
| --- | --- | --- | --- | --- |
| **G1** 架构 | 依赖方向、模块边界、启动入口、ADR | 无非法循环依赖；入口行为一致 | **PASS** | 门禁扫描器 `watchdog/scripts/check_architecture.py`（G1.1 导入图 Tarjan SCC 查环 / G1.2 分层依赖方向 / G1.3 十类模块目录齐备 / G1.4 `app/` 启动入口 / G1.5 ADR 齐备）本机实跑 **exit 0**：**扫描模块 44 / 模块目录 12/12 / 循环依赖 0 / 依赖方向违规 0 / 启动入口 `__init__.py,wiring.py` / ADR 数量 12**（`python watchdog/scripts/check_architecture.py`；`--json` 输出机器可读）**[已验证]** |
| **G2** 静态检查 | Python/Node 语法、类型/风格检查 | 全部通过，无未解释错误 | **PASS** | `python -m compileall -q watchdog` 全仓可编译 **[已验证]**；`node --check index.js` / `node --check selftest.mjs` **[已验证]**；「类型/风格检查」目前只有语法编译，**无类型/风格工具** **[未验证]** |
| **G3** 单元测试 | 状态机、租约、fencing、命令、WAL | 核心成功/失败路径覆盖 | **PASS** | `python -m unittest discover -s watchdog/tests -p "test_*.py"` → **Ran 274 tests in 15.247s, OK (skipped=1)** **[已验证]** |
| **G4** 协议契约 | 插件、管理 API、配置/状态 Schema | 请求/响应/错误/版本兼容 | **NOT RUN** | 插件侧 `selftest.mjs` **21/21 PASS**；管理 API / 命令 / 租约 / GPU 协调器的契约由 `test_admin_api.py`(16) + `test_commands.py`(15) + `test_inference_lease.py`(22) + `test_gpu_coordinator.py`(16) + `test_data_plane.py`(14) 覆盖 —— **单测层 PASS，实机协议联调缺证** **[已验证 / 需实机]** |
| **G5** 生命周期 | 进程、模型、恢复、Job Object | 真实身份可核验，无误杀 | **BLOCKED** | 单测覆盖 `test_lifecycle.py`(21) + `test_gpu_coordinator.py` 的身份核验路径 **[已验证]**；**Job Object 真实终止、孤儿收养、端口释放未实机** **[需实机]** |
| **G6** 资源协调 | 多守夜人、过期租约、旧持有者恢复 | 不出现双重授权 | **BLOCKED** | 单测覆盖租约/fencing/QUARANTINE 逻辑 **[已验证]**；**多守夜人真实竞争、跨会话 Mutex 拓扑未实机**（`cross_session_topology = "NOT_SUPPORTED_UNTESTED"`）**[需实机]** |
| **G7** 代理 | HTTP、SSE、断连、Inference Lease | 流式实时，资源正确释放 | **NOT RUN** | `test_data_plane.py`(14) + `test_plane_isolation.py`(2) 用**真实本地 `ThreadingHTTPServer`** 覆盖 —— **单测层 PASS，实机 SSE 时序 / 首 chunk 延迟缺证** **[已验证 / 需实机]** |
| **G8** 上下文 | 压缩、WAL、归档、Manifest、恢复 | 任意提交点故障不丢原文 | **NOT RUN** | `test_context_engine.py`(12) + `test_context_hook.py`(31) + `test_legacy_import.py`(16) + 部署布局下 `selftest_strata_compact_sync.py` **82/82** —— **单测层 PASS，五点位 kill 故障注入缺证**（§6）**[已验证 / 需实机]** |
| **G9** 安全/运维 | 权限、脱敏、磁盘耗尽、日志轮转 | 安全降级、容量有界 | **NOT RUN** | `test_infrastructure.py`(44) 覆盖脱敏/轮转/容量保护，测试 stderr 可见「父目录 fsync 不可用，已降级为文件级 fsync」与「磁盘剩余空间…少于…」的**预期降级输出** —— **单测层 PASS，真实 ACL / 非授权来源 / 磁盘真实耗尽缺证** **[已验证 / 需实机]** |
| **G10** 部署/实机 | 安装、升级、回滚、真实 Windows+STRATA | 逐项证据记录；未执行不得通过 | **NOT RUN** | 运维脚本**沙箱演练**已 PASS（2027-01-02，8 步全 PASS，真实部署位全程未触碰）**[已验证]**；**真实部署位安装/升级/回滚未执行** **[需实机]** |

**整体结论（规范 §21「最终原则」）**：**代码重构完成不等于项目完成**。G4–G10 均含未实机项（G4/G7/G8/G9 单测层 PASS 但实机证据缺失，故门禁状态记 NOT RUN），故 **V2.1 验收尚未完成**，不得宣称通过。

---

## 2. 测试运行方式

### 2.1 运行时路径（本机实测）

| 运行时 | 路径 | 版本 | 证据 |
| --- | --- | --- | --- |
| Python（DSH 内置） | `C:\Users\Administrator\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe` | 3.12.14 | **[已验证]**（A2 §6 记录 + 本轮实跑） |
| Node（DSH 内带） | `C:\Users\Administrator\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe` | **v24.22.3** | **[已验证]**（本轮 `node --version`） |
| 系统 PATH | **无 node**（`Get-Command node` 无输出） | — | **[已验证]** |
| 守夜人宿主 Python（V1 计划任务用） | `F:\AI\Unsloth\studio\python\cpython-3.13.18-windows-x86_64-none\pythonw.exe` | 3.13.18 | **[已验证]**（A2 §6） |
| STRATA 自带 Python | `F:\StrataData\components\control\0.1.75.2\python\python.exe` | — | **[已验证]**（A2 §6） |

> **强制**：所有自动化命令必须用**绝对路径**调用上述解释器。系统 PATH 无 `node`，直接敲 `node` 会失败。

### 2.2 命令清单（Windows 实机，逐条对应门禁）

```powershell
$py   = "C:\Users\Administrator\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
$node = "C:\Users\Administrator\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
$repo = "C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-strata-watchdog"
Set-Location $repo

# G2 静态检查（Python 语法）
& $py -m compileall -q watchdog

# G3 单元测试（权威腿）
& $py -m unittest discover -s watchdog/tests -p "test_*.py" -v

# G2 静态检查（Node 语法）+ G4 插件契约
& $node --check index.js
& $node --check selftest.mjs
& $node selftest.mjs

# ADR-011 冻结面哈希闸（CI 第一道闸）
& $py watchdog/scripts/check_frozen_surface.py
& $py watchdog/scripts/check_frozen_surface.py --json

# 部署布局舞台 + 两个 strata 回归（G8/G10 的 CI 形态）
& $py watchdog/scripts/stage_deploy_layout.py --dest $env:TEMP\v21-ci-stage --run-selftests

# 仓库 ↔ 舞台 哈希对账（真实部署位要换成实机路径）
powershell -NoProfile -ExecutionPolicy Bypass -File watchdog/scripts/verify-deploy-parity.ps1 `
  -SkillDir "$env:TEMP\v21-ci-stage\strata-local-autopilot" -SourceRoot "$repo\watchdog" -Json
```

> Windows PowerShell 5.1 调用 `.ps1` 必须加 `-ExecutionPolicy Bypass`（默认执行策略禁止本地脚本）**[已验证]**。

### 2.3 本轮实测结果

| 命令 | 结果 | 用时 | 备注 |
| --- | --- | --- | --- |
| `python -m unittest discover -s watchdog/tests -p "test_*.py"` | **PASS** — `Ran 274 tests in 15.247s, OK (skipped=1)` | 15.57 s（wall） | 复跑一次为 `Ran 274 tests in 18.190s, OK (skipped=1)`；**测试数与耗时是动态的，验收以当次实际计数 + 跳过项清单为准** **[已验证]**。唯一 skip 的用例未逐条定位 **[未验证]** |
| `python watchdog/scripts/check_frozen_surface.py` | **PASS** — exit 0，「冻结面校验通过（4 项）」 | — | 4 文件 sha256+字节数全对；白名单 `compact_gate.py`「已落地」、`compact_recall.py`「尚未落地（跳过，不报错）」 |
| `node selftest.mjs` | **PASS** — **21/21**，exit 0 | — | 覆盖点见 §4.2 |
| `python watchdog/scripts/stage_deploy_layout.py --dest $env:TEMP\v21-ci-stage --run-selftests` | **PASS** — exit 0 | — | `selftest_strata_blocks.py` 23/23、`selftest_strata_compact_sync.py` 82/82 |
| `python watchdog/scripts/selftest_strata_blocks.py`（**直接在仓库内**） | **FAIL** — 16/23，exit 1 | — | 见 §3.3，**这是布局问题不是回归** |

> stderr 中的「父目录 fsync 不可用，已降级为文件级 fsync：… [Errno 13] Permission denied」与「磁盘剩余空间 … 少于 …」是**测试用例的预期输出**（Windows 降级路径与容量保护路径的正常打印），**不是失败** **[已验证]**。

### 2.4 测试用例分布（`def test_` 计数，13 个文件 / 274 例）**[已验证]**

| 文件 | 用例数 | 覆盖对象 |
| --- | --- | --- |
| `test_infrastructure.py` | 44 | 配置解析/校验/迁移/原子落盘、持久化、事件日志、诊断、可观测 |
| `test_compatibility_intelligence.py` | 39 | V1 兼容投影、护栏/目标/外置状态/思考适配转发 |
| `test_context_hook.py` | 31 | 数据面钩子：规范化、压缩、召回、诊断头 |
| `test_compact_gate.py` | 26 | 压缩质量门禁（`watchdog/_local_guardrails/compact_gate.py`） |
| `test_inference_lease.py` | 22 | 租约登记/心跳/释放/恢复/闸门/泄漏清理 |
| `test_lifecycle.py` | 21 | 双状态机转移契约、进程身份核验 |
| `test_admin_api.py` | 16 | 管理面路由、认证、错误码、审计 |
| `test_gpu_coordinator.py` | 16 | 租约、fencing、准入、QUARANTINE、审计 |
| `test_legacy_import.py` | 16 | 旧状态只读导入、护栏、退出码 |
| `test_commands.py` | 15 | 命令记录、幂等、顺序、取消三态、超时语义 |
| `test_data_plane.py` | 14 | 代理转发、SSE、来源判定、租约联动 |
| `test_context_engine.py` | 12 | 八步事务、WAL/Manifest、恢复 |
| `test_plane_isolation.py` | 2 | 控制面/数据面隔离 |

> 规范 §16.1 要求的「llama 与 STRATA 共享模块同时回归」：llama 侧已无被测实体（A3 §5 R2 修订），回归集合重定义为五项（§4.3）**[已验证]**。

---

## 3. 部署布局舞台（Deployment Layout Stage）

### 3.1 为什么必须搭台

`watchdog/scripts/selftest_strata_blocks.py` 与 `selftest_strata_compact_sync.py` 是 **V1 回归资产**，它们按**部署布局**解析路径，而非仓库布局 **[已验证]**：

```python
SKILL_DIR = Path(__file__).resolve().parents[1]
# 护栏目录解析：SKILL_DIR.parent / "_local_guardrails"
```

部署布局要求（V1 硬契约）：脚本在 `<SkillDir>\scripts\`，护栏在 `<SkillDir>\..\_local_guardrails\`（**必须同级**），配置在 `<SkillDir>\config.json` **[已验证]**。

### 3.2 仓库内直跑的真实结果

| 项 | 实测 |
| --- | --- |
| 命令 | `python watchdog/scripts/selftest_strata_blocks.py`（仓库内直接跑） |
| 结果 | **16/23 通过，exit=1** |
| 失败集中在 | 第 6 节「折叠段边界必须对齐工具簇」、第 7 节「折叠区远大于触发线时首轮须一次折干净」 |
| 根因 1 | 仓库里 `watchdog/_local_guardrails/` **不是** `watchdog/` 的同级兄弟目录 → `SKILL_DIR.parent/"_local_guardrails"` 找不到 |
| 根因 2 | 仓库里 `watchdog/config.json` **不存在**（只有 `config.example.json`） |

**[已验证]**——这是**布局不符**导致的失败，**不是 V2.1 回归**。判定依据：同一脚本在按部署布局搭出的舞台上全绿。

### 3.3 搭台后的结果

| 项 | 实测 |
| --- | --- |
| 命令 | `python watchdog/scripts/stage_deploy_layout.py --dest $env:TEMP\v21-ci-stage --run-selftests` |
| 舞台布局 | `<dest>\<skill-name>\scripts\*.py` + `<dest>\<skill-name>\config.json`（源 `config.example.json`）+ `<dest>\<skill-name>\{runtime,logs,_STATE}` 占位 + `<dest>\_local_guardrails\*.py` |
| 结果 | **EXIT=0** |
| `selftest_strata_blocks.py` | **PASS（exit=0），23/23 通过** |
| `selftest_strata_compact_sync.py` | **PASS（exit=0），82/82 通过** |

**[已验证]**

### 3.4 `stage_deploy_layout.py` 参数与退出码 **[已验证]**

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--dest` | **必填** | 舞台根目录（只读仓库、只写 `--dest`；拒绝 `.workbuddy/skills`、`.dsh/skills` 与根目录） |
| `--skill-name` | `strata-local-autopilot` | 技能目录名 |
| `--repo-root` | 自动推断 | 仓库根 |
| `--no-clean` | 关 | 不清理旧舞台 |
| `--run-selftests` | 关 | 搭台后跑两个 strata selftest |
| `--json` | 关 | 机器可读输出 |

退出码：`0` 成功 / `1` 失败 / `2` 参数错。POSIX 上因 `ctypes.WinDLL("kernel32")` 不可导入 → 归类 **SKIPPED_PLATFORM**（不是回归失败）**[已验证]**。

### 3.5 仓库 ↔ 舞台哈希对账闸

`watchdog/scripts/verify-deploy-parity.ps1`（**只读，不改**）比对 SHA256 + 文件集合；CI 中对「舞台」对账，实机必须对真实部署位 **[已验证]**：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File watchdog/scripts/verify-deploy-parity.ps1 `
  -SkillDir "<真实部署位>" -SourceRoot "<repo>\watchdog" -Json
```

已知限制：只做 SHA256 + 文件集合比对，**不做语义等价、不做配置键位 diff、不做「部署位是否可运行」** **[已验证]**。

---

## 4. Node 插件自测

### 4.1 运行方式与结果

| 项 | 值 |
| --- | --- |
| 解释器 | `C:\Users\Administrator\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe` |
| 版本 | **v24.22.3** |
| 系统 PATH | **无 node**（必须用绝对路径） |
| 命令 | `node selftest.mjs` |
| 结果 | **PASS — 21/21 通过，exit=0** |

**[已验证]**

### 4.2 21 项断言（逐条取自 `selftest.mjs` 的 `record(...)` 调用）**[已验证]**

| # | 断言名（源码原文） | 断言要点 |
| --- | --- | --- |
| 1 | 注册四个工具 + 一条命令 | `tools.size === 4 && commands.size === 1` |
| 2 | 工具名都是 snake_case 且无保留名 | 匹配 `/^[a-z][a-z0-9_]*$/` 且不等于 `run_code` |
| 3 | 每个工具都有 `output.schema` 与 `render` | — |
| 4 | `render` 返回 `ContentBlock[]` | 数组非空且每项 `type === 'text'` |
| 5 | status 读出真实守夜人状态（proxy 11500） | `status.watchdog.alive` 是布尔且 `status.ports.proxy === 11500` |
| 6 | STRATA 心跳没有 `verdict` 字段时不假装有 | `status.server.verdict === undefined` 且 `health_state === undefined` |
| 7 | 红线：`value=loaded` 但 `resident=false` 必须报未就绪 | `readiness.ready === false` 且 `resident_model === null` |
| 8 | 红线：`resident=true` 才报就绪，并给出真正驻留的模型名 | `readiness.ready === true` 且 `resident_model === 'qwen4-q6k'`（别名不算） |
| 9 | 红线：空 `data` 不得报就绪 | `ready === false` 且 `resident_model === null` |
| 10 | 代理不通时报 `reachable=false`，而不是「可达但未加载」 | `reachable === false` 且 `ready === false` |
| 11 | compaction stats 返回策略与样本 | `policy.trigger_ratio` 是数字且 `samples` 是数组（实测 `trigger_ratio=0.9`） |
| 12 | 拒绝非法 action | 匹配 `/expected one of start, stop, ping/` |
| 13 | 拒绝越界 `trigger_ratio` | 匹配 `/trigger_ratio 必须在 0\.1–0\.99 之间/`（用例传 `0.02`） |
| 14 | `set` 不带参数时报错而不是静默成功 | 匹配 `/至少要传 enabled 或 trigger_ratio/` |
| 15 | 拒绝不存在的模型名 | 匹配 `/未知模型/`（用例传 `__nope__`） |
| 16 | 无 agent 时会话压缩明确报错（不静默成功） | 匹配 `/需要一个所属会话/` |
| 17 | 会话压缩把结果翻译成条数/token/序号 | `folded_messages === 3 && released_tokens === 4242 && summary_seq === 99` |
| 18 | `/strata` 返回 success 摘要 | `cmd.kind === 'success'` 且文本非空 |
| 19 | 四个工具 + 一条命令都在 `ctx.effect` 里注册（可清理） | `effects.length === 5` 且每个 `e.dispose` 是函数 |
| 20 | 释放 effect 后工具与命令都被注销 | `tools.size === 0 && commands.size === 0` |
| 21 | 清单/patch/locale/文档自洽且 files 里声明的文件都存在 | `package.json` 必含 `name/version/type/exports/files/dsh`；`cordis.patch.yml` 含插件名；`locale/zh.json` 的 `meta.detail === 'docs/DETAIL.zh.md'`、`locale/en.json` 的 `meta.detail === 'docs/DETAIL.md'`；`README.md`/`docs/DETAIL.md`/`docs/DETAIL.zh.md`/`icon.svg`/`index.js`/`cordis.patch.yml` 均存在 |

自检夹具目录：`selftest-fixture/`（插件自检用的假技能目录，插件不再内置任何机器相关默认路径，`skillDir` 必须显式传入）**[已验证]**。

### 4.3 冻结面与回归对象（ADR-011）

| 对象 | 状态 |
| --- | --- |
| `watchdog/_local_guardrails/` 4 个冻结文件 | 哈希闸 **PASS**（`check_frozen_surface.py` exit 0）**[已验证]** |
| `watchdog/_local_guardrails/compact_gate.py` | 白名单内，「已落地」 |
| `watchdog/_local_guardrails/compact_recall.py` | 白名单内，「尚未落地（跳过，不报错）」 |
| `watchdog/frozen_hashes.json` | schema_version 1、surface「ADR-011 frozen shared guardrails」、surface_dir `watchdog/_local_guardrails`、files 4 项（sha256 + bytes）、extra_allowed 白名单 |
| 闸的退出码 | `EXIT_OK=0` / `EXIT_GATE=1` / `EXIT_USAGE=2`；刷新基线需 `--update --i-understand-this-changes-the-frozen-surface` |

---

## 5. Windows 并发 `os.replace` 陷阱（真实坑 + 回归锁位置）

### 5.1 现象

Windows 上 `os.replace(tmp, target)` 在目标文件**被其它线程/进程占用**时会抛 `PermissionError [WinError 5]`（Linux 上同名系统调用在多数文件系统上是「覆盖即成功」，不暴露这个差异）**[已验证（代码注释 + 历史压测）]**。

### 5.2 仓库中的处置

| 位置 | 处置 | 证据 |
| --- | --- | --- |
| `watchdog/resources/gpu_coordinator.py` 的 `_atomic_write(path, data, *, replace_attempts=12, replace_backoff_sec=0.01)` | 临时文件 + fsync + `os.replace`；遇 `PermissionError` **退避重试**（12 次 × 0.01 s）；**重试耗尽则原样抛出，不吞错** | **[已验证]** |
| `watchdog/infrastructure/config.py` 的 `save_config_atomic_report` | `os.replace(tmp, target)`；失败时删临时文件后**原样重抛** | **[已验证]** |
| `watchdog/infrastructure/persistence.py` 的 `atomic_write_bytes` | 临时文件 + fsync + `os.replace`；失败删临时文件并抛原异常 | **[已验证]** |
| `watchdog/proxy/inference_lease.py` | 临时文件 `{path}.tmp-{pid}-{thread}` + fsync + `os.replace`（文件名带 pid+线程，避免同线程自撞） | **[已验证]** |
| `watchdog/control/commands.py` 的 `_atomic_write` | 临时文件 + fsync + `os.replace` | **[已验证]** |

### 5.3 回归锁位置

| 锁点 | 归属 |
| --- | --- |
| **退避重试参数与「耗尽不吞错」语义** | `watchdog/resources/gpu_coordinator.py::_atomic_write`（唯一显式实现） |
| **Windows 父目录 fsync 必然 PermissionError → 降级** | `watchdog/infrastructure/config.py::save_config_atomic_report`（`dir_fsync_ok=False`） |
| **临时文件命名带 pid+thread，避免同线程自撞** | `watchdog/proxy/inference_lease.py` |
| **单写者纪律（谁可以写哪个文件）** | ADR-001 / [ARCHITECTURE §6](./ARCHITECTURE.zh.md#6-数据聚合与单一写入者single-writer边界表) |
| 现有相关用例 | `watchdog/tests/test_gpu_coordinator.py`（16 例）、`watchdog/tests/test_infrastructure.py`（44 例）、`watchdog/tests/test_inference_lease.py`（22 例）**[已验证]** |

### 5.4 历史压测数据与当前状态

| 数据 | 值 | 状态 |
| --- | --- | --- |
| 单线程 3000 次 `os.replace` | 零失败 | **[未验证：本轮未重跑]** |
| 双线程 300 轮 | 命中 146 次 `PermissionError` | **[未验证：本轮未重跑]** |
| 当前退避参数 | `replace_attempts=12`、`replace_backoff_sec=0.01` | **[已验证]** |

> 该陷阱的**复现与退避参数有效性**必须由实机压测补证 **[需实机]**。

---

## 6. 故障注入清单（规范 §16.1）

规范 §16.1 原文十类 **[已验证]**；「当前状态」严格按实测填写。

| # | 规范 §16.1 条目 | 当前状态 | 备注 / 落点 |
| --- | --- | --- | --- |
| 1 | start/stop/start 交错提交 | **NOT RUN** | 顺序与冲突语义已由 `test_commands.py` 单测覆盖（PASS）**[已验证]**；未做真实交错杀进程 **[需实机]** |
| 2 | 重复提交同一 idempotency key | **PASS** | `test_commands.py` 幂等窗口用例 **[已验证]** |
| 3 | 命令执行中 Supervisor 崩溃 | **NOT RUN** | `CommandDispatcher.recover()` 把 `RUNNING` 标 `UNKNOWN_NEEDS_RECONCILIATION` 的逻辑已单测覆盖 **[已验证]**；真实崩溃未做 **[需实机]** |
| 4 | GPU 租约过期后旧守夜人恢复 | **NOT RUN** | 单测覆盖 QUARANTINE/fencing 判定 **[已验证]**；真实旧持有者恢复未做 **[需实机]** |
| 5 | Coordinator 重启 | **NOT RUN** | 重启后 `_local_token_cache` 作废须重新申请，逻辑已实现 **[已验证]**；真实重启未做 **[需实机]** |
| 6 | 跨账户/会话尝试竞争资源 | **BLOCKED** | `cross_session_topology = "NOT_SUPPORTED_UNTESTED"`；跨 Windows 账户/会话须实测 Mutex 命名空间、ACL 与计划任务权限（规范 §6.1 末条）**[需实机]** |
| 7 | STRATA Server 或引擎子进程被终止 | **NOT RUN** | **[需实机]** |
| 8 | PID 重用模拟 | **NOT RUN** | 身份四元组（pid + creation_time + executable_path + cmdline_digest）核验逻辑已实现并单测覆盖 **[已验证]**；真实 PID 重用场景未做 **[需实机]** |
| 9 | Job Object 句柄 / 守夜人退出场景 | **NOT RUN** | 不得设 `KILL_ON_JOB_CLOSE`（ADR-005）；`runtime/adopt.json` 跨重启重挂未实机 **[需实机]** |
| 10 | Proxy 在 SSE 中崩溃 | **NOT RUN** | 数据面有 `finally` 兜底 `mark_upstream_unknown(reason="internal_error")` **[已验证]**；真实崩溃未做 **[需实机]** |
| 11 | 客户端断开 | **NOT RUN** | 单测层覆盖 `resolve_unknown("client_disconnect_during_stream")` —— **单测层 PASS，真实 SSE 断流缺证** **[已验证 / 需实机]** |
| 12 | 上游仍运行（崩溃后核查上游活动状态） | **NOT RUN** | `recover_from_disk()` + `recovery_grace_sec=600` 保守宽限已实现 **[已验证]**；真实核查未做 **[需实机]** |
| 13 | **压缩在 WAL PREPARE、归档写入、checksum、摘要版本、Manifest 切换各阶段崩溃** | **NOT RUN** | 五点位 kill 清单见 §6.1 **[需实机]** |
| 14 | 健康探测高频 / 失败 | **NOT RUN** | 单测层覆盖探测不刷新用户 `last_activity`、不计入用户活动租约 **[已验证]**；真实高频探测与恢复风暴未做 **[需实机]** |
| 15 | 磁盘空间不足 | **NOT RUN** | `test_infrastructure.py` 覆盖容量保护路径（stderr 可见「磁盘剩余空间…少于…」预期输出）—— **单测层 PASS，真实磁盘耗尽缺证** **[已验证 / 需实机]** |
| 16 | 日志目录不可写 | **NOT RUN** | 同上 —— **单测层 PASS，真实只读目录缺证** **[已验证 / 需实机]** |
| 17 | 归档损坏 | **NOT RUN** | `ArchiveStore` 的 checksum 校验已实现 **[已验证]**；真实损坏归档恢复未做 **[需实机]** |
| 18 | 配置损坏 | **PASS** | 三条防线（不可读/非 UTF-8/JSON 解析失败/校验 error）均有对应用例；stderr 可见「读取 JSON 失败，已转为默认值」为**用例预期的降级路径打印** **[已验证]** |
| 19 | 权限不足 | **NOT RUN** | **[需实机]** |
| 20 | llama 与 STRATA 共享模块同时回归 | **NOT RUN** | 按 A3 §5 R2 修订：llama 侧已无被测实体，回归对象重定义为五项（§4.3），**本次未执行** **[未验证]** |

### 6.1 压缩事务五点位 kill（专项）

规范 §10.1 八步事务的五个故障注入点 **[已验证]**：

| 注入点 | 事务此刻的状态 | 期望结果（规范 §10.2） | 当前状态 |
| --- | --- | --- | --- |
| ① WAL `PREPARE` 之后 | `PREPARING` | 启动恢复可**安全回滚**到 Revision N；原文不丢 | **NOT RUN** |
| ② 归档写入过程中 | 归档对象不完整 | 归档校验失败 ⇒ `ABORTED`，原会话继续服务；不完整对象成孤儿由清理器回收 | **NOT RUN** |
| ③ checksum 之后 | 归档完整但未复核 | 复核失败 ⇒ 不得提交新 Manifest | **NOT RUN** |
| ④ 摘要写出之后 | `SUMMARY_READY` | 摘要/版本 N+1 已生成但 Manifest 未切换 ⇒ 仍服务 N，N+1 成孤儿 | **NOT RUN** |
| ⑤ Manifest 切换之前 | 指针仍指向 N | 切换前任何故障都必须让会话版本保持 N；**不得丢原文** | **NOT RUN** |

事务状态机：`PREPARING → ARCHIVED → SUMMARY_READY → COMMITTED`，异常 `ABORTED` / `RECOVERY_REQUIRED` **[已验证]**。

> **全部五点位目前均为 NOT RUN**。门禁 G8 的退出标准「任意提交点故障不丢原文」**尚未取得证据**。

---

## 7. 实机验收项清单（规范 §17）

### 7.1 §17.1 环境记录

| 项 | 采集内容 | 本机已知（部分来自 A2 §6 实测） | 状态 |
| --- | --- | --- | --- |
| Windows | 版本 / 补丁 | Windows 10 专业版 `10.0.19045` 64 位 | **已采集** **[已验证]** |
| 账户 / 计划任务 | 运行账户、计划任务设置 | `StrataLocalWatchdog`，InteractiveToken + 内置 Administrator SID；**仅 LogonTrigger**；`ExecutionTimeLimit=PT72H`；`RestartOnFailure 3×PT1M`；无 `WorkingDirectory` | **已采集** **[已验证]** |
| Python | 版本 / 路径 | 守夜人宿主 3.13.18（`F:\AI\Unsloth\…\pythonw.exe`）；DSH runtime 3.12.14 | **已采集** **[已验证]** |
| STRATA | 版本、服务端路径、模型标识、模型文件位置、启动参数 | 根 `F:\StrataData`；control `0.1.74.2` / `0.1.75.2`（`active.json` sha256 `dbdf09a2…c46f1`）；engine `0.1.72` / `0.1.73`（`strata.exe` 232,828,928 / 235,190,272 B）；serve 入口 `control\0.1.75.2\serve\server.py`；模型 `qwen4-gsq-rco-uncensored-iq3xs` 等两个 IQ3_XXS 变体，ctx 131072 | **已采集** **[已验证]** |
| GPU | 型号 / 驱动 / 显存 / 其他占用程序 | NVIDIA GeForce RTX 3080，驱动 621.47，显存 10,240 MiB，采样占用 6,121 MiB（仅桌面/办公软件） | **已采集** **[已验证]** |
| 版本与配置 | V1 commit/config、V2 commit/config、代理端口、资源组配置 | V1 = 线上 A（SHA 前 16 `a8753bc7332d`）；代理 11500；资源组 `gpu-group-0` | **部分采集** **[已验证]** |

### 7.2 §17.2 安装、自启动与迁移

| # | 项 | 状态 | 备注 |
| --- | --- | --- | --- |
| 1 | 备份 V1 配置、runtime、日志、历史归档、计划任务定义和版本信息 | **沙箱 PASS / 实机 NOT RUN** | `backup.ps1` 沙箱演练回读校验 `20/20` **[已验证]**；真实部署位未跑 **[需实机]** |
| 2 | 全新安装 V2；检查路径空格、非 ASCII 路径、端口、权限和依赖 | **NOT RUN** | **[需实机]** |
| 3 | 验证计划任务账户、登录类型、会话、环境变量和 GPU 访问 | **NOT RUN** | **[需实机]** |
| 4 | 重启 Windows、注销/重新登录场景下验证启动和恢复 | **NOT RUN** | **已知风险**：仅 LogonTrigger + 72h 强杀（A2 R4）**[需实机]** |
| 5 | 执行 V1 升级；验证工具接口、配置、历史数据和共享路径；失败时验证回滚 | **沙箱 PASS / 实机 NOT RUN** | 沙箱 8 步全 PASS；真实部署位全程未触碰 **[已验证]** |

### 7.3 §17.3 生命周期与 GPU

| # | 项 | 状态 |
| --- | --- | --- |
| 1 | 分别确认 `SERVER_READY`、`status.resident`、`INFERENCE_READY` | **NOT RUN** |
| 2 | 连续 10 次 start、10 次 stop；确认无重复实例、残留进程或状态错乱 | **NOT RUN** |
| 3 | 执行空闲卸载；确认**无活动 Inference Lease** 后才允许卸载 | **NOT RUN** |
| 4 | 检查 Job Object 管理的进程树、STRATA 引擎退出、端口释放和 GPU 显存变化 | **NOT RUN** |
| 5 | 与另一守夜人双向切换；注入旧租约持有者恢复，确认 fencing 生效且不双重授权 | **BLOCKED**（llama 对端实体已死；需恢复对端或用第二实例） |
| 6 | 模拟 Coordinator 不可用，确认不会错误放行新的模型启动 | **NOT RUN** |

**[全部需实机]**

### 7.4 §17.4 推理、SSE 与上下文

| # | 项 | 状态 |
| --- | --- | --- |
| 1 | 普通文本、多轮对话、工具调用、长文本和并发请求 | **NOT RUN** |
| 2 | 长时间 SSE，确认实时 chunk、首 chunk 延迟、客户端断开和上游清理 | **NOT RUN** |
| 3 | 推理期间触发空闲条件，确认不会卸载；Proxy 崩溃后核查上游活动状态 | **NOT RUN** |
| 4 | 构造接近上下文上限的真实会话，检查 Token 统计、摘要质量、目标/约束保留、归档和召回 | **NOT RUN**（依赖 R5 对照物，见 [MIGRATION §3.5](./MIGRATION.zh.md#35-r5-auto_compact-链路零证据--已升格)） |
| 5 | 压缩事务各阶段故障注入，确认原文可恢复、Manifest 不指向不完整版本 | **NOT RUN**（五点位见 §6.1） |

**[全部需实机]**

### 7.5 §17.5 恢复、安全与容量

| # | 项 | 状态 |
| --- | --- | --- |
| 1 | 分别终止 Supervisor、STRATA Server 和引擎，验证识别、恢复或安全停止 | **NOT RUN** |
| 2 | 模拟端口占用、模型加载失败、GPU 显存不足、状态/配置损坏和权限不足 | **NOT RUN**（配置损坏一项单测层 PASS） |
| 3 | 验证非授权来源不能执行管理命令；验证敏感信息脱敏 | **NOT RUN**（单测层：管理面来源门禁 + 脱敏有覆盖） |
| 4 | 模拟磁盘空间不足和日志目录不可写，确认状态安全、容量保护和告警 | **NOT RUN**（单测层：容量保护路径 PASS） |
| 5 | 记录每项测试的时间、环境、操作、预期、实际、日志/证据和结论 | **NOT RUN**（模板缺失，需先建台账） |

**[全部需实机]**

---

## 8. CI 覆盖与不覆盖（速查）

CI 工作流 `.github/workflows/ci.yml` 的 5 个 job 与门禁映射见 [CI 与门禁设计 §3](./design/ci-and-gates.md#3-ci-job--门禁--条款-对照表)。要点：

| 覆盖 | job | 不覆盖（必须实机） |
| --- | --- | --- |
| 冻结面哈希闸（fail-fast，ubuntu-latest，Python 3.12） | `frozen-surface` | 真实部署位哈希对账（CI 只能对「舞台」对账） |
| 语法全量编译 + 完整 unittest（Windows 腿=权威腿，ubuntu 腿=平台中立面，剔除 4 个 Windows-only 用例） | `python-tests` | GPU fencing 实机、SSE 真实时序、实机压缩端到端、进程树真实终止 |
| `node --check` ×2 + `selftest.mjs`（21 项） | `plugin-selftest` | 计划任务、llama 侧回归（实体已死） |
| 搭台 → 两个 strata selftest → 仓库↔舞台 SHA 对账 | `deploy-layout` | 安装 / 升级 / 回滚（**CI 故意不跑**这三个脚本，会写真实部署位） |
| 汇总闸 | `gate` | V1↔V2 性能对比（§18）、安全审查（§17.5）、断电/注销/重启场景 |

**[已验证]**

---

## 9. 未解决问题 / 待实机验证项

**未解决问题**

1. **G1 扫描器为自研轻量实现**：`watchdog/scripts/check_architecture.py` 走 AST 静态导入图，看不到运行时动态 `import` / 反射注入，也未做注解与类型检查（[CI 与门禁 §7.4](./design/ci-and-gates.md#7-已知限制)）**[已验证]**。
2. **G2 只覆盖语法**：规范要求「类型/风格检查」，当前只有 `compileall` + `node --check`，无类型/风格工具 **[已验证]**。
3. **单测里唯一 skip 的用例未定位**：274 例中 `skipped=1`，未确认跳过原因与影响面 **[未验证]**。
4. **实机验收台账缺失**：§17.2–§17.5 要求「记录每项测试的时间、环境、操作、预期、实际、日志/证据和结论」，当前无台账模板 **[未验证]**。
5. **性能对比（§18）完全未启动**：冷/热启动、卸载时间、首 Token 延迟、SSE、压缩、内存/GPU、恢复、稳定性均无数据 **[未验证]**。
6. **`peer_autostop` 的 llama 对端已死**：§17.3 第 5 项「与另一守夜人双向切换」在当前环境 **BLOCKED**，需要恢复 llama 对端或起第二实例 **[已验证]**。
7. **仓库内直跑 selftest 必然失败**：若开发者不搭台直接跑 `watchdog/scripts/selftest_strata_blocks.py` 会看到 16/23，容易被误判为回归失败；建议在脚本文档顶部加一行提示 **[未验证：未改脚本，冻结面只读]**。

**待实机验证项**（全部为 G5–G10 的补证）

1. §17.2 全链路：真实部署位 `backup.ps1 → upgrade.ps1 → verify-deploy-parity.ps1 → rollback.ps1`。
2. §17.3 生命周期与 GPU：10×start / 10×stop、Job Object 树、端口释放、显存变化、fencing 不双重授权。
3. §17.4 推理与上下文：长 SSE 实时性、接近上限的真实会话、压缩五点位故障注入。
4. §17.5 恢复与安全：终止三类进程、端口占用、显存不足、磁盘耗尽、只读日志目录、非授权来源。
5. §18 V1/V2 性能对比：同硬件同模型同负载，报告 P50/P95 与样本量。
6. Windows 并发 `os.replace` 的 `PermissionError [WinError 5]` 复现与 `replace_attempts=12` 退避参数有效性压测。
7. 计划任务双触发器与取消 `ExecutionTimeLimit=PT72H` 的整改与验证（ADR-005）。
8. 跨账户/会话的 GPU 协调域拓扑实测（`cross_session_topology` 从 `NOT_SUPPORTED_UNTESTED` 变为结论）。
