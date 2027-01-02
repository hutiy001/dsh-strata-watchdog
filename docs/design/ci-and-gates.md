# STRATA 守夜人 V2.1 —— CI 与回归门禁（阶段 H）

> 规范依据：《DSH STRATA Watchdog V2.1 最终架构基线》**§16「自动化测试与质量门禁」**、**§17「Windows + STRATA 实机验收」**、**§20 阶段表「H CI 与实机验收」**、**§21 最终交付物**，以及 **ADR-011（兼容性/冻结面）**、**ADR-012（轻量部署）**。
> 本文描述 `.github/workflows/ci.yml` 与两个配套工具（`watchdog/scripts/check_frozen_surface.py`、`watchdog/scripts/stage_deploy_layout.py`）**各自锁住什么、失败时先查什么、以及哪些检查 CI 覆盖不了**。
> 运行环境：**跨平台**（GitHub Actions `windows-latest` + `ubuntu-latest`）；依赖仅 **Python 标准库 + Node 内置模块 + GitHub Actions YAML**，无任何第三方包。

---

## 0. 总览：门禁 → job → 产物

| job | 产物 | 锁住的门禁 | 平台 |
|---|---|---|---|
| `frozen-surface` | 冻结面哈希闸（4 项 V1 文件 SHA256 + 字节数；目录不许偷加 `.py`） | ADR-011 §3 | ubuntu |
| `architecture-gate` | G1 架构门禁（导入图无环 + 分层依赖方向 + 模块目录齐备 + 启动入口唯一 + ADR 齐备） | §16 G1 | ubuntu |
| `python-tests` | 语法全量编译 + 单元测试（状态机/租约/fencing/命令/WAL/压缩/平面隔离/基础设施） | §16 G2 + G3 | windows（权威）+ ubuntu（平台中立） |
| `plugin-selftest` | 插件契约自检（4 工具 + 1 命令 + schema + 就绪红线） | §16 G4 / ADR-011 §3 插件侧 | ubuntu |
| `deploy-layout` | 按部署布局搭台 + 两个 strata 回归 + 仓库↔舞台哈希对账 | §16 G8 + G10 的 CI 形态 / ADR-011 §3 布局契约 | windows（权威）+ ubuntu |
| `gate` | 汇总闸（把所有结论收成一个稳定状态检查名，供分支保护用） | §16 退出标准 | ubuntu |

拓扑：`frozen-surface` → `architecture-gate` / `python-tests` / `plugin-selftest` / `deploy-layout` → `gate`。
**冻结面一红，下游四个 job 根本不启动（fail-fast）**——冻结面被改动后，后面所有测试结论都失去意义。

> **job 定义数 ≠ job 实例数**：本工作流定义 **6 个 job**，但 `python-tests` 与 `deploy-layout` 各带 `matrix.os: [windows-latest, ubuntu-latest]`（`fail-fast: false`）→ 一次运行在 GitHub 上展开为 **8 个 job 实例**。实测（run `53200805137`，sha `a7cc22a`）：8 个实例**全部 success**（冻结面哈希闸、架构门禁 G1、Python 单元测试 windows、Python 单元测试 ubuntu、插件自检 Node 20、部署布局 windows、部署布局 ubuntu、CI 汇总闸）。分支保护里 required check 请登记 **「CI 汇总闸」**（唯一稳定名），不要登记带矩阵后缀的实例名。

---

## 1. 为什么必须是双平台（不要改成单平台）

本产品是 **Windows-only**，且这个约束会**传导到测试可移植性**上：

| 位置 | 事实 |
|---|---|
| `watchdog/lifecycle/process.py:29-32` | `ctypes.WinDLL("kernel32", use_last_error=True)` **在 `if IS_WINDOWS:` 里**；非 Windows → `kernel32 = None` |
| `watchdog/resources/gpu_coordinator.py:40-52` | 同上（非 Windows → `_k32 = None`） |
| `watchdog/scripts/watchdog_service.py:116-117` | 同上（`IS_WINDOWS = os.name == "nt"`；非 Windows → `kernel32 = None`） |
| CPython `Lib/ctypes/__init__.py:409-411` | `class WinDLL(CDLL)` **只在 `os.name == "nt"` 下定义** → POSIX 上连 `import` 都 `AttributeError` |
| `watchdog/lifecycle/process.py:119-121` | `_filetime_of` 非 Windows 返回 `None` → `process_identity()` 返回 `None` |
| `watchdog/resources/gpu_coordinator.py:147-158` | `identity_is_alive()` 按 **pid + creation_time 双核验**；拿不到身份 → 判定"进程已死" → 可能**误判租约过期可再授权** |

结论：

* **Windows 腿 = 权威腿**：完整 unittest（含 4 个"真实进程身份"用例）、两个 strata selftest、部署布局与哈希对账。
* **Linux 腿 = 平台中立面**：语法编译、剔除 4 个 Windows-only 用例后的其余单测、**两个 strata selftest（阶段 H 修复后已能在 POSIX 上真跑）**、搭台可用性、冻结面闸。

> **阶段 H 修复（2027-01-02）**：上面三处 `ctypes.WinDLL` 原先是**模块级无条件调用**，POSIX 上 `import watchdog_service` 直接 `AttributeError` → 连带两个 strata selftest 在 Linux 腿只能被判 `SKIPPED_PLATFORM`（等于没跑）。现在全部改为 `IS_WINDOWS` 守卫 + `None` 兜底，涉及进程句柄的函数（`proc_alive` / `cpu_seconds` / `kill_tree`）在非 Windows 上**显式返回「不可用」**而不是抛异常。实测（POSIX 模拟）：两个 selftest 在 Linux 语义下 **23/23 与 82/82 全过**，剔除 4 个 Windows-only 用例后的单测 **299 例 OK**。

> **踩坑提醒（已实测）**：`watchdog/tests/test_gpu_coordinator.py` 里 4 个用例**没有** `@unittest.skipUnless(IS_WINDOWS)` 守卫（对比 `test_lifecycle.py:257` 有守卫），因此在 POSIX 上必然失败：
> `test_expired_lease_live_process_quarantines`(:189)、`test_identity_double_check`(:227)、`test_reap_marks_quarantine_for_live_expired`(:237)、`test_multithreaded_acquire_single_winner`(:339)。
> CI 的 Linux 腿用**显式登记名单**剔除它们，并把名单打印成 `PLATFORM-SKIP` 清单。名单是**故意不自动推导**的：以后新增 Windows-only 用例若忘记登记，Linux 腿会红——这是提醒，不是缺陷。

---

## 2. 逐个 job：锁什么 / 对应条款 / 失败先查什么

### 2.1 `frozen-surface`（ADR-011 §3）

**锁的是**：`watchdog/_local_guardrails/` 下 **V1 冻结的 4 个共享护栏文件**必须逐字节未改，且**目录里不许偷偷加 `.py`**。

| 文件 | SHA256 | 字节 |
|---|---|---|
| `compact_archive.py` | `ab5e5b3d91a3d9bcf11e63548ac87ff6071f2e4881fa39241e7fa21ad35aea01` | 14120 |
| `compact_blocks.py` | `093db8bfe6a42ebae4d8e34f7e1d00869607a1c6ab3f5854fa37a1d6cfff7659` | 20212 |
| `external_state.py` | `579223621d6b20f8996c13215268a9f4526dec77b726563f7e05e8beefacc68a` | 76562 |
| `guardrails.py` | `7cfe577853738617bb8606b62457e6bbde98fe4f7145db8e7fdf9a9b571a83b0` | 15711 |

**为什么放第一道**：ADR-011 §3 要求"`_local_guardrails` 4 文件哈希闸"；这 4 个文件同时被 STRATA 与 llama 两边消费（规范 §13「任何共享模块变更同时运行 STRATA 与 llama 回归」）。它们被改动后，**下游所有测试的结论都不可信**（测的是被改过的护栏）。

**基线与"新增 ≠ 改动"**：`watchdog/frozen_hashes.json` 分两段——
* `files`：**4 个 V1 文件必须一字不改**（sha256 + bytes 双校验）；
* `extra_allowed`：**V2 新增共享文件白名单**（当前 `compact_gate.py`、`compact_recall.py`）——**只允许存在，不校验哈希**；清单里列了但还没落地 → **跳过、不报错**（同事落地后自动纳入）。

**失败先查什么**：
1. 输出里 `【缺文件】` / `【哈希不符】` / `【多余文件】` 三类前缀分开报——先看是哪一类；
2. `【哈希不符】`：是**真的改了冻结文件**，还是**行尾/BOM/编码**被工具改写了？先 `git diff --stat watchdog/_local_guardrails/` 看改动量；只有维护者明确要改冻结面时才走 `--update --i-understand-this-changes-the-frozen-surface`，并同步修订 ADR-011；
3. `【多余文件】`：是不是新增共享文件忘了登记 `extra_allowed`？登记即可，**不要**删掉同事正在写的文件；
4. `【缺文件】`：是不是文件被 `.gitignore` 掉了没进仓库？检查 `git ls-files watchdog/_local_guardrails/`。

**公开接口**：

```
python watchdog/scripts/check_frozen_surface.py [--json] [--update --i-understand-this-changes-the-frozen-surface]
                                                   [--baseline <path>] [--surface-dir <path>]
```

退出码：`0` 通过 / `1` 门禁失败（三类问题分别报告）/ `2` 参数或环境错误（基线不可读、`--update` 缺确认串）。

### 2.2 `architecture-gate`（§16 G1）

**锁的是**：**结构**本身 —— 导入图无环、分层依赖方向合法（infrastructure ← intelligence ← compatibility ← app）、十类模块目录齐备、启动入口唯一、ADR 齐备（001..012 存在且非空）。

* 脚本：`watchdog/scripts/check_architecture.py`（阶段 H 与同事并行交付，CLI：`--json` / `--repo-root`；退出码 0 通过 / 1 门禁失败 / 2 环境错误）。
* 单测红了可能只是**某条逻辑**坏了；架构门禁红了说明**代码组织**坏了（有人从下层反向 import 上层、或引入了循环依赖）——两者信号必须分开看，所以独立成 job 而不塞进 `python-tests`。

**失败先查什么**：
1. 「循环依赖 > 0」→ 看 JSON 里的环路径，多半是新模块互相 import；
2. 「依赖方向违规 > 0」→ 看违规边（`from app...` 出现在下层模块里），修 import 而不是加豁免；
3. 「模块目录 < 12/12」→ 目录被漏提交（`.gitignore` 命中 `watchdog/intelligence/` 之类）；
4. 「启动入口」不是预期的 `__init__.py, wiring.py` → 入口被改成了第二个；
5. 「ADR 数量 < 12」→ `docs/adr/` 有文件没提交或内容为空。

### 2.3 `python-tests`（§16 G2 / G3）

**锁的是**：状态机、租约与 fencing、命令语义、WAL/归档/Manifest、上下文压缩、GPU 协调、平面隔离、配置与容量保护。

* **G2 静态检查**：`python -m compileall -q watchdog` —— 全仓（含 `scripts/`、`tests/`）语法可编译。
* **G3 单元测试**（Windows 腿，权威）：`python -m unittest discover -s watchdog/tests -p "test_*.py" -v`。
* **G3 单元测试**（Linux 腿）：剔除 §1 的 4 个 Windows-only 用例后全跑。

**失败先查什么**：
1. **先看是哪个平台腿红的**——`windows-latest` 红 = 真回归；只有 `ubuntu-latest` 红 = 多半是"新用例没登记进 Windows-only 名单"或"代码里混进了平台相关调用"；
2. Windows 腿红且只红在那 4 个身份用例 → 检查是不是 `process_identity()` 在 CI 上拿不到身份（容器/权限）；
3. `test_plane_isolation.py` 偶发红 → 是端口/SSE 时序抖动（该用例起真实 `ThreadingHTTPServer` + 线程），重跑确认是否 flaky；
4. `test_gpu_coordinator.py` 的原子写并发用例红 → 关注 `os.replace` 竞争（Windows 上偶发 `PermissionError`）；
5. `test_infrastructure.py` 的容量保护用例红 → 磁盘真的不够时**不应删除任何文件**，红就是行为错误。

**注意**：测试文件数会随同事并行新增而变化（阶段 H 起点基线是 162 项；随后新增 `test_compact_gate.py` / `test_infrastructure.py` / `test_compatibility_intelligence.py` 等 → 已到 235+ 项）。**报数时必须注明当时的工作区状态**，不能拿旧基线当结论。

### 2.4 `plugin-selftest`（§16 G4 / ADR-011 §3 插件侧）

**锁的是**：插件契约 —— 4 个 DSH 工具 + 1 个命令的注册/注销、输出 schema、**就绪红线（`status.resident` 而非 `status.value`）**、压缩策略边界、清单/`cordis.patch.yml`/`locale/`/文档自洽。

* `node --check index.js` + `node --check selftest.mjs`（G2，Node 侧）
* `node selftest.mjs` → 21 项

**不跑 `npm ci`**：`package.json` 无 `dependencies` 字段、仓库无 lock 文件；`index.js` / `selftest.mjs` 只用 Node 内置模块（`node:fs/promises`、`node:path`、`node:url`、`node:assert/strict`）。装了反而会失败或无意义。

**失败先查什么**：
1. `node --check` 红 → 纯语法问题，看报错行；
2. `selftest.mjs` 红 → 看它自己打的 `[FAIL] xxx` 行；常见两类：**(a) 清单/patch/locale 文件缺失或改漏**（CI 是干净 checkout，本地脏工作区不会复现），**(b) 就绪判定写成了 `status.value`**（这是 ADR/规范明令的坑，`value` 会被代理恒报 loaded，判就绪会误报）。

### 2.5 `deploy-layout`（ADR-011 §3 布局契约 + §16 G8 / G10 的 CI 形态）

**锁的是**：**部署布局契约**本身。

两个 strata 自检脚本按部署布局解析路径：

```
SKILL_DIR = Path(__file__).resolve().parents[1]     # 技能目录
GUARD     = SKILL_DIR.parent / "_local_guardrails"  # 与技能目录同级的共享护栏
CONFIG    = SKILL_DIR / "config.json"               # 技能目录下的真配置
```

仓库里 `watchdog/` 既不是技能目录，`watchdog/_local_guardrails/` 也不是它的同级兄弟，`watchdog/config.json` 也不存在（只有 `config.example.json`）→ **在仓库内直跑必然失败，这是布局问题不是代码缺陷**。所以 CI 用**搭台**把它变成可跑的形态：

```
<stage>/<skill-name>/scripts/*.py          ← 仓库 watchdog/scripts/*.py
<stage>/<skill-name>/config.json            ← 仓库 watchdog/config.example.json
<stage>/<skill-name>/runtime|logs|_STATE/   ← 占位目录（.gitkeep）
<stage>/_local_guardrails/*.py              ← 仓库 watchdog/_local_guardrails/*.py
```

搭完用 `verify-deploy-parity.ps1`（阶段 G 交付，**只读不改**）对"仓库 ↔ 舞台"做 SHA256 对账——这既是**搭台一致性**检查，也是**该脚本本身可用性**检查。

> **重要**：CI 上**没有真实部署位**。真实部署对账（`.workbuddy/skills/strata-local-autopilot`）**必须在 Windows 实机跑**，见 §4 清单。

**Linux 腿的诚实处理（阶段 H 修复后已改）**：`watchdog_service.py` 的 `ctypes.WinDLL` 现在有 `IS_WINDOWS` 守卫，POSIX 上 `kernel32 = None`，两个 selftest **在 Linux 腿真的能跑**（实测 23/23、82/82）。`stage_deploy_layout.py` 仍保留 `SKIPPED_PLATFORM` 判定作为**最后一道保险**（万一将来又引入无条件 WinDLL），同时 `test -f` 校验舞台四个关键文件确实生成了。**权威结论看 Windows 腿。**

> **豁免是严格的**：`SKIPPED_PLATFORM` 只在失败**能归因到** `ctypes.WinDLL` 缺失时才成立（报错类型是 `AttributeError` 且属性名为 `WinDLL`，或文本含 `has no attribute 'WinDLL'`）；其余失败（断言失败、文件缺失等）一律按 **FAIL** 报出。否则「把任何失败都豁免」会让真回归被绿灯掩盖。

**失败先查什么**：
1. Windows 腿红 → 是**布局搭错**还是**脚本真坏了**？先看日志里 `[搭台] ── 自检 xxx → FAIL`；跑一次 `--json` 看舞台清单；
2. `selftest_strata_blocks.py` 报"23 项里少了几个" → 多半是 `watchdog/_local_guardrails/` 缺文件（门禁会先红）；
3. `selftest_strata_compact_sync.py` 报配置相关错 → 检查 `config.example.json` 是否缺键（**注意：不允许擅自改 `config.example.json`**，要改走 ADR 修订）；
4. 对账红 → 看 `mismatches[]` 里的文件名：仓库 ↔ 舞台同源复制仍不一致，说明**搭台时源目录选错**或**有文件被 `.gitignore` 排除**。

**公开接口**：

```
python watchdog/scripts/stage_deploy_layout.py --dest <目录> [--skill-name strata-local-autopilot]
                                                 [--repo-root <路径>] [--no-clean] [--run-selftests] [--json]
```

退出码：`0` 成功 / `1` 搭建或自检失败 / `2` 参数错误。安全栏：`--dest` 命中 `.workbuddy\skills` 或 `.dsh\skills` → **拒绝执行**（防手滑把线上部署当舞台删掉）；默认清空自己管理的两个子树后重建 → **可重复执行**；**只读仓库、只写 `--dest`**。

### 2.6 `gate`（汇总闸）

把所有 job 的结论收成**一个稳定的状态检查名**（矩阵 job 名会变，分支保护里 required check 会失配）。任一 job 非 `success`（含 `skipped`）→ `::error` + exit 1。

---

## 3. CI job × 门禁 × 条款 对照表

| CI job | 检查内容 | §16 门禁 | 对应 ADR / 规范条款 | 失败影响 |
|---|---|---|---|---|
| `frozen-surface` | 4 个 V1 共享护栏 SHA256+字节数；禁止清单外 `.py` | G1（架构边界）/ G9（共享面） | **ADR-011 §3**；§13「共享模块变更同时跑双项目回归」 | **fail-fast：下游全部不启动** |
| `architecture-gate` | 导入图无环 + 分层依赖方向合法 + 十类模块目录齐备 + 启动入口唯一 + ADR 齐备（12/12） | **G1** | §16 G1；§15 目标目录结构；ADR-011 §3（兼容面不得反向渗透） | 阻断合并 |
| `python-tests`（win） | `compileall` + 完整 unittest（含 4 个进程身份用例） | G2 / G3 / G5 / G6 / G8 | ADR-003（租约+fencing）、ADR-004（双 FSM）、ADR-005（进程身份/Job Object）、ADR-008（WAL/Manifest）、ADR-002（平面隔离） | 阻断合并 |
| `python-tests`（ubuntu） | `compileall` + 剔除 4 个 Windows-only 用例后的其余用例 | G2 / G3（平台中立面） | 同上；ADR-005 的平台边界 | 阻断合并 |
| `plugin-selftest` | `node --check` ×2 + `selftest.mjs`（21 项） | G2 / G4 | **ADR-011 §3**（双项目回归的插件侧）、§12（插件 API 兼容） | 阻断合并 |
| `deploy-layout` | 搭台 → 两个 strata selftest → 仓库↔舞台 SHA 对账 | G4（配置契约）/ G8（压缩语义）/ G10 的 CI 形态 | ADR-011 §3（布局契约 + 哈希对账闸）；§10.3（压缩语义回归） | 阻断合并 |
| `gate` | 汇总 | §16 退出标准 | §20 阶段 H 退出条件 | 阻断合并 |

**未在 CI 中体现、但被单测间接覆盖的门禁**：G7（代理 HTTP/SSE —— `test_data_plane.py` + `test_plane_isolation.py` 用真实本地 `ThreadingHTTPServer` 覆盖，**但非真实 STRATA 上游**）、G9（安全/运维 —— `test_infrastructure.py` 覆盖脱敏/轮转/容量保护）。

> G1 早期只靠单测 import 路径间接暴露，**无独立扫描器**；阶段 H 已补上 `architecture-gate` job（`watchdog/scripts/check_architecture.py`），G1 现在有独立结论。

---

## 4. CI 覆盖 vs. CI 不覆盖

### 4.1 CI 覆盖（可在 PR 上自动判定）

| 项 | 覆盖方式 | 结论口径 |
|---|---|---|
| 冻结共享护栏未被改动 | SHA256 + 字节数双校验 | PASS/FAIL，机器可读 |
| 架构边界（依赖方向 / 无循环依赖 / 模块目录 / 启动入口 / ADR 齐备） | `check_architecture.py` | PASS/FAIL，机器可读 |
| 全仓 Python 语法 | `compileall` | PASS/FAIL |
| 全仓单元测试（状态机/租约/fencing/命令/WAL/压缩/代理/平面隔离/配置容量） | unittest（双平台） | PASS/FAIL + 跳过项清单 |
| 插件 4 工具 + 1 命令契约 | `selftest.mjs` | PASS/FAIL（21 项） |
| 部署布局契约（脚本在正确布局下可跑） | 搭台 + 两个 strata selftest | PASS/FAIL（Windows 腿 23/23 + 82/82） |
| 仓库 ↔ 舞台 一致性 & 对账脚本可用性 | `verify-deploy-parity.ps1 -Json` | PASS/FAIL |
| 搭台工具与冻结面闸自身可用性 | 两个新脚本纳入 `watchdog/scripts/`（随 `scripts/*.py` 进舞台） | PASS/FAIL |

### 4.2 **CI 不覆盖**（必须 Windows 实机 + STRATA 跑，状态只能记 PASS/FAIL/BLOCKED/NOT RUN）

| 项 | 为什么 CI 做不到 | 建议操作 |
|---|---|---|
| **真实部署位哈希对账**（`.workbuddy/skills/strata-local-autopilot`） | GitHub runner 上没有部署位；CI 只能对"仓库复制出的舞台"对账（= 搭台一致性，不是部署一致性） | 实机跑 `pwsh -File watchdog/scripts/verify-deploy-parity.ps1 -SkillDir "<真实部署位>" -SourceRoot watchdog -Json` |
| **计划任务**（账户、登录类型、双触发器、工作目录、重启策略） | 需要 Windows 任务计划程序 + 真实账户权限 | §17.2；由 `upgrade.ps1` 安装后实机核验 |
| **GPU fencing 实机**（真显存、旧持有者恢复不双重授权、Coordinator 不可用不放行） | 需要真 GPU + 真 STRATA 引擎 + 真租约竞争 | §17.3；CI 只有 Mock 级单测 |
| **SSE 实时性**（首 chunk 延迟、chunk 间隔、客户端断开后上游清理） | CI 用本地假上游；真实上游才有真实时序 | §17.4 |
| **实机压缩端到端**（接近上下文上限的真实会话：Token 统计、摘要质量、目标/约束保留、归档与召回、Manifest 切换一致性） | 需要真实长会话 + 真实模型 | §17.4 |
| **进程树 / Job Object 真实终止**（引擎退出、端口释放、显存回落） | 需要真进程与真驱动 | §17.3 / §17.5 |
| **安装 / 升级 / 回滚**（`upgrade.ps1`、`backup.ps1`、`rollback.ps1`） | **会写真实部署位**（升级/回滚还涉及旧位带毒残迹隔离） | §17.2 / §19；CI **故意不跑**这三个脚本 |
| **V1 ↔ V2 性能对比**（冷/热启动、卸载、首 Token、SSE、压缩、内存/GPU、恢复、稳定性） | 需要同硬件同负载实测，Mock 不算数 | §18 |
| **安全审查**（管理接口权限、非授权来源拒命令、敏感信息脱敏、最小 ACL） | 需要真实账户与 ACL 场景 | §17.5 / §14 |
| **Windows 环境记录**（版本/补丁、账户、Python 路径、GPU 型号驱动、显存占用方） | 环境事实，只能实机采集 | §17.1 |
| **断电/注销/重启场景下的启动与恢复** | 需要真实重启 | §17.2 |
| **llama 侧回归**（ADR-011 §3 保留的占位通道） | llama 守夜人**已无被测实体**（仅余 `SKILL.md`），实体复活后才启用 | ADR-011 §3 |

> 规范 §16 尾句：**「所有测试结果必须标记 PASS、FAIL、BLOCKED 或 NOT RUN。未执行的测试不得标记 PASS；Mock 结果不得冒充真实 GPU/STRATA 实机结果。」**
> 本 CI 的结论只覆盖 §4.1；§4.2 全部为 **NOT RUN（CI）**，需实机补证后才能宣称 V2.1 验收完成（§21「最终原则」）。

---

## 5. 失败排查速查（按症状）

| 症状 | 先查 | 常见原因 |
|---|---|---|
| `frozen-surface` 绿但 `python-tests` 红 | 哪个平台腿 | Windows 腿红 = 真回归；仅 Linux 腿红 = 新 Windows-only 用例未登记 |
| `architecture-gate` 红 | JSON 里的 `cycles[]` / `violations[]` / `missing_dirs[]` | 新模块反向 import 上层 / 互相 import 成环 / 目录漏提交 / ADR 文件空 |
| `deploy-layout` Windows 腿红 | `[搭台] ── 自检 xxx → FAIL` 段 | 布局搭错 / 护栏缺文件 / `config.example.json` 缺键 |
| `deploy-layout` 对账红 | JSON 的 `mismatches[]` | 搭台源选错 / 文件被 `.gitignore` 排除 |
| `plugin-selftest` 红 | `selftest.mjs` 的 `[FAIL]` 行 | 清单/patch/locale 漏改；就绪判据误用 `status.value` |
| `gate` 红但所有子 job 绿 | `needs.*.result` | `needs` 列表与 job 名不一致 |
| CI 排队久 | job `timeout-minutes` | 15/10/5 分钟上限 |

---

## 6. 本地复现 CI 的命令（Windows 实机，DSH 内置 Python/Node）

```powershell
# 冻结面闸
python watchdog/scripts/check_frozen_surface.py
python watchdog/scripts/check_frozen_surface.py --json

# 架构门禁（G1）
python watchdog/scripts/check_architecture.py
python watchdog/scripts/check_architecture.py --json

# 语法 + 单元测试（Windows 权威腿）
python -m compileall -q watchdog
python -m unittest discover -s watchdog/tests -p "test_*.py" -v

# 搭台 + 两个 strata 回归（部署布局契约）
python watchdog/scripts/stage_deploy_layout.py --dest $env:TEMP\v21-ci-stage --run-selftests

# 仓库 ↔ 舞台 哈希对账（对舞台；真实部署位要换成实机路径）
powershell -NoProfile -ExecutionPolicy Bypass -File watchdog/scripts/verify-deploy-parity.ps1 `
  -SkillDir "$env:TEMP\v21-ci-stage\strata-local-autopilot" -SourceRoot "<repo>\watchdog" -Json

# 插件自检
node --check index.js
node --check selftest.mjs
node selftest.mjs
```

> 本机若只有 Windows PowerShell 5.1（无 `pwsh`），调用 `.ps1` 必须加 `-ExecutionPolicy Bypass`（默认执行策略禁止本地脚本）；GitHub runner 自带 `pwsh`，CI 里同样保留 `-ExecutionPolicy Bypass` 以策安全。

---

## 7. 已知限制

1. **测试数是动态的**：同事并行新增测试文件 → 计数每次不同。CI 结论以"当次运行的实际计数 + 跳过项清单"为准，**不要**把某个固定数字当验收标准。
2. **Linux 腿是"平台中立面"，不是完整跑**：那 4 个进程身份用例的结论**只能**来自 Windows 腿；Linux 绿 ≠ 跨平台兼容。
3. **CI 的哈希对账对的是"舞台"，不是"部署位"**：它证明的是搭台工具 + 对账脚本可用，不能替代真实部署对账。
4. **G1（架构）扫描器由同事并行交付**：`watchdog/scripts/check_architecture.py`（阶段 H 期间落地），已接为独立 `architecture-gate` job。局限：它做的是 **AST 静态导入图**分析，看不到运行时动态 import（`importlib`/`__import__`）与反射式注入。
5. **`verify-deploy-parity.ps1` 只做 SHA256 + 文件集合比对**：不做语义等价、不做配置键位 diff、不做"部署位是否可运行"。
6. **`--update` 只刷新已登记项的哈希**：它**不会**自动把新文件加进 `files`（防止悄悄扩大冻结面）；新增共享文件必须人工登记到 `extra_allowed`。
7. **`extra_allowed` 里的文件不校验哈希**：这是刻意的（新增文件仍在并行开发），代价是**新文件的回归完全依赖各自单测**（`test_compact_gate.py` 等），冻结面闸对它们无约束力。
8. **CI 不覆盖任何会写真实部署位的脚本**：`upgrade.ps1` / `backup.ps1` / `rollback.ps1` 属实机验收项，误跑会破坏线上安装。
9. **YAML 语法自检依赖本机是否有 `yaml` 模块**：DSH 内置 Python 不带 PyYAML；本机用系统 Python 3.12（带 PyYAML）解析通过（`yaml ok`），CI 里由 GitHub Actions 自身解析。未安装 PyYAML 的机器只能人工核对缩进（**不要 pip install**）。
10. **`architecture-gate` 依赖同事的文件**：若 `watchdog/scripts/check_architecture.py` 未随本次提交进入仓库，该 job 会因"文件不存在"红——这是刻意的 fail-fast（比静默跳过好），提交通知里必须包含该文件。
11. **POSIX 腿的平台豁免必须严格**：只有能归因到 `ctypes.WinDLL` 缺失的失败才算 `SKIPPED_PLATFORM`；断言失败、文件缺失等一律 FAIL。否则"把任何失败都豁免"会让真回归被绿灯掩盖。
12. **POSIX 腿的「能跑」靠 `IS_WINDOWS` 守卫维持**（阶段 H 修复）：三处 `ctypes.WinDLL` 都改成 `IS_WINDOWS` 守卫 + `None` 兜底。若将来有人把某处改回无条件调用，POSIX 腿会立刻红（selftest import 失败 → `stage_deploy_layout.py` 报 FAIL 而非跳过）。**注意这条「红」只在 Linux 腿出现**，Windows 腿照常绿 —— 所以 Linux 腿不能删。
13. **POSIX 模拟器不是 CI 的一部分**：`watchdog/tests/posix_sim_harness.py` 只用于**本机**（无 WSL/docker）验证 POSIX 语义，不被任何 CI job 调用，也**不是**平台的权威替代 —— 权威是 GitHub Actions 的 ubuntu-latest 腿。

---

## 8. 相关文件

| 文件 | 作用 |
|---|---|
| `.github/workflows/ci.yml` | CI 工作流（**6 个 job 定义**：frozen-surface / architecture-gate / python-tests / plugin-selftest / deploy-layout / gate；其中 `python-tests` 与 `deploy-layout` 各带 2 平台矩阵 → 一次运行展开为 **8 个 job 实例**） |
| `watchdog/scripts/check_architecture.py` | G1 架构门禁（阶段 H 并行交付，**只读，不改**） |
| `watchdog/scripts/check_frozen_surface.py` | 冻结面哈希闸（新建） |
| `watchdog/frozen_hashes.json` | 冻结面基线（4 冻结文件 + 新增白名单）（新建） |
| `watchdog/scripts/stage_deploy_layout.py` | 部署布局搭台工具（新建） |
| `watchdog/scripts/verify-deploy-parity.ps1` | 仓库 ↔ 部署/舞台 哈希对账（阶段 G 交付，**只读，不改**） |
| `watchdog/scripts/selftest_strata_blocks.py` / `selftest_strata_compact_sync.py` | 两个 strata 回归脚本（**只读，不改**） |
| `docs/design/operations-scripts.md` | 备份/升级/回滚/对账脚本说明（阶段 G） |
