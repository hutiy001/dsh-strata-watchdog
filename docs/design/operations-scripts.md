# STRATA 守夜人 V2.1 —— 部署运维脚本（备份 / 升级 / 回滚 / 哈希对账闸）

> 规范依据：《DSH STRATA Watchdog V2.1 最终架构基线》**§19「V1 迁移、升级和回滚」**与 **§17.2「全新安装与升级验证」**。
> 本文描述 `watchdog/scripts/` 下的四个 PowerShell 运维脚本。所有脚本只使用**标准 PowerShell + 系统自带命令**，不引入任何第三方模块。
> 运行环境：**Windows PowerShell 5.1**（脚本文件以 **UTF-8 with BOM** 保存，避免 5.1 读取无 BOM 中文脚本时乱码）。

---

## 0. 脚本总览

| 脚本 | 路径 | 职责 | 是否写盘 |
|---|---|---|---|
| 备份 | `watchdog/scripts/backup.ps1` | 分段备份部署态 + 回读校验 + 清单 | 只写备份目录，**只读**源文件 |
| 升级 | `watchdog/scripts/upgrade.ps1` | 前置检查 → 备份 → 隔离旧残迹 → 部署 → 配置迁移 → 计划任务 → 对账验证 →（失败）自动回滚 | 写部署位（`-DryRun` 时零写入） |
| 回滚 | `watchdog/scripts/rollback.ps1` | 隔离 V2 数据 → 还原 V1 文件 → 还原计划任务 → 最小验证 | 写部署位 |
| 对账闸 | `watchdog/scripts/verify-deploy-parity.ps1` | 仓库 ↔ 部署 SHA256 对账，CI 门禁语义 | **完全只读** |

调用方式统一为：

```powershell
powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\<name>.ps1 [-参数 值]
```

所有脚本内部 `$ErrorActionPreference = 'Stop'`，所有路径操作使用 `-LiteralPath`（避免路径中的 `[` `]` 被解释为通配符）。

### 布尔参数的坑（PS 5.1 限制）

Windows PowerShell 5.1 的 `powershell -File <script> -Param <value>` **无法把命令行参数绑定到 `[bool]` 形参**——所有值都按 `System.String` 传入，于是报：

```
Cannot process argument transformation on parameter 'X'.
Cannot convert value "System.String" to type "System.Boolean".
```

因此本套脚本里所有布尔开关都声明为 **`[string]`**（`true` / `false` / `1` / `0` / `yes` / `no` / `on` / `off`，大小写不敏感），脚本内部用 `ConvertTo-Bool` 解析成独立的布尔变量。

```powershell
# 正确（-File 调用）
powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\rollback.ps1 -RemoveExtraFiles true

# 错误（PS 5.1 下会抛参数转换异常）
powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\rollback.ps1 -RemoveExtraFiles $true
```

`[switch]` 形参不受此限制（`-SkipTask` / `-DryRun` / `-SkipResidue` / `-AllowDirty` / `-Json` / `-Quiet` 都是 switch，按 `-SkipTask` 形式传即可）。

---

## 1. `backup.ps1` —— 备份

### 1.1 参数

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `-SkillDir` | string | `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot` | 现行部署技能目录 |
| `-BackupRoot` | string | `<SkillDir>\..\_v2_backup` | 备份根目录（与技能目录同级） |
| `-Label` | string | 本地时间戳 `yyyyMMdd-HHmmss` | 本次备份子目录名；仅允许字母数字 `.` `_` `-` |
| `-IncludeOldResidue` | string | `'true'` | 是否一并备份旧部署残迹（带毒位）。见下方「布尔参数的坑」 |
| `-OldResidueDir` | string | `C:\Users\Administrator\.dsh\skills\strata-local-autopilot` | 旧部署残迹目录 |
| `-TaskName` | string | `StrataLocalWatchdog` | 计划任务名 |
| `-RepoRoot` | string | 空（自动探测） | git 仓库根，用于记录分支 / SHA / 工作区状态 |

### 1.2 备份目录布局

```
<BackupRoot>\
└── <Label>\
    ├── config\      config.json、config.json.bak-*        ← 配置
    ├── runtime\     runtime\*（心跳、请求账本）            ← 运行时（不含 runtime\context）
    ├── logs\        logs\*（服务日志、服务器日志）         ← 日志（不含归档/缓存文件）
    ├── archive\     logs\compact_archive.jsonl
    │                logs\summary_cache.jsonl               ← 历史归档（V1 可读）
    ├── cache\       logs\blocks_cache.json                 ← 缓存（V1 可读）
    ├── state\       _STATE\*                                ← 用户数据（契约 / 摘要 / 元信息）
    ├── scripts\     scripts\*                               ← 部署位现行 Python 代码
    ├── guardrails\  ..\_local_guardrails\*.py              ← 共享护栏（同级布局契约）
    ├── v2data\      runtime\context\{wal,archive,manifests,
    │                blocks,cache,recall}\*                  ← V2.1 专属数据（备份留存，回滚不还原）
    ├── task\        StrataLocalWatchdog.xml                ← 计划任务定义 XML
    ├── version\     deployment-info.json                   ← 版本信息（分支/SHA/工作区/工具版本）
    ├── residue\     <OldResidueDir>\*                      ← 旧部署残迹（可选）
    ├── SHA256SUMS.txt                                     ← sha256sum 风格清单（每行 "<HASH>  <段>/<相对路径>"）
    ├── manifest.json                                      ← 机器可读清单
    └── rollback-report-<stamp>.txt                          ← 回滚时生成
```

每段内保留「相对基目录」的路径，因此回滚可以**原位还原**到正确的子目录（不会把文件平铺到技能目录根）。

### 1.3 行为

1. **只读源文件**：全程不删除、不移动、不改写任何源文件内容。
2. **计划任务定义**：`Export-ScheduledTask -TaskName <TaskName>` 导出 XML 到 `task\`。任务不存在时**记录说明**（`task` 段 count=0）而**不是报错退出**。
3. **复制即校验**：每个文件复制后立即比对「源 SHA256 == 备份 SHA256」，不一致直接抛错终止。
4. **回读校验**：全部复制完成后写 `SHA256SUMS.txt`，再**逐个回读备份文件**重算哈希与清单比对。任一不一致 ⇒ 标 FAIL 且**退出码非 0**。
5. **清单 `manifest.json`**：包含源路径（`skill_dir` / `backup_root` / `backup_dir`）、文件数（`file_count`）、总字节（`total_bytes`）、UTC 时间戳（`created_utc`）、机器名（`machine`）、git 分支与 SHA（`git`，探测不到记 `unknown`）、计划任务状态（`task`）、旧残迹统计（`residue`）、各段统计（`sections`）与逐文件明细（`files[]`：段/相对路径/源路径/字节/哈希）。

### 1.4 退出码

| 码 | 含义 |
|---|---|
| 0 | 备份完成且回读校验通过 |
| 1 | 校验失败（哈希不一致 / 复制异常） |
| 2 | 参数错误（技能目录不存在、标签非法、备份目录不可写等） |

---

## 2. `upgrade.ps1` —— 升级

### 2.1 参数

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `-SkillDir` | string | `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot` | 部署技能目录 |
| `-SourceRoot` | string | 脚本所在目录的上一级（= 仓库 `watchdog/`） | 仓库侧源根（含 `scripts\` 与 `_local_guardrails\`） |
| `-BackupLabel` | string | 空 | 复用哪次备份（跳过新建备份，直接以该备份为回滚基线） |
| `-SkipTask` | switch | 关 | 跳过计划任务注册/更新 |
| `-DryRun` | switch | 关 | 只检查与打印计划，**不修改任何文件** |
| `-OldResidueDir` | string | `C:\Users\Administrator\.dsh\skills\strata-local-autopilot` | 旧部署残迹（带毒位） |
| `-SkipResidue` | switch | 关 | 完全跳过残迹检测与隔离 |
| `-TaskName` | string | `StrataLocalWatchdog` | 计划任务名 |
| `-PythonExe` | string | `python` | 用于语法自检的 Python |
| `-AllowDirty` | switch | 关 | 允许 git 工作区不干净时继续 |
| `-ServerPy` / `-StrataHome` / `-ModelConfig` / `-TokenizerDir` / `-ModelKey` / `-ModelAlias` / `-PeerSkillDir` | string | 见脚本 | 新建 `config.json` 时用于替换 `{{...}}` 占位符 |

### 2.2 固定执行顺序（§19）

1. **前置检查**
   - **git 工作区状态**：**载荷范围**（`watchdog/scripts/*.py`、`watchdog/_local_guardrails/*.py`、`watchdog/config.example.json`）有未提交改动（含**新增的未跟踪文件**）⇒ **报告并中止**（不覆盖用户未提交改动）；其余脏文件只 WARN 并记录。`-AllowDirty` 可放行**全部**情况（载荷脏也放行），放行时 WARN 逐项列出被放行的改动。
   - **源文件齐全**：`scripts/watchdog_service.py`、`scripts/strata_lifecycle.py`、`scripts/strata_tokenizer.py`、`_local_guardrails/` 下 4 个 `.py`、`config.example.json`、`install-watchdog.ps1`、`README.md`，以及 **ADR-013 决策 1 的 V2 包树必需项**：10 个子包各自的 `__init__.py` + 入口 `app/bootstrap.py`（缺任意一个 ⇒ 退出码 2，未做任何改动）。
   - **V2 包树源结构齐全**（ADR-013 决策 1）：包根 + 10 个子包目录（`adapters` `app` `compatibility` `context` `control` `infrastructure` `intelligence` `lifecycle` `proxy` `resources`）必须在源根下存在。为什么要单独查目录：源侧包树不全时步骤 4 只会「少复制」（只 WARN），要等到步骤 7b 在部署位自检才炸 —— 那时备份已建、部署已改，回滚代价大得多；这里先拦。
   - **Python 可用**。
   - **py_compile 全量语法自检**：`watchdog/scripts/*.py` 与 `watchdog/_local_guardrails/*.py`。
2. **自动备份**（先备份再动任何东西）。`-BackupLabel` 指定时复用既有备份（不存在 ⇒ 退出码 2）。
3. **隔离旧部署残迹**：检测 `-OldResidueDir`；存在则把其中 `config.json`、`runtime/`、`logs/`、`scripts/` 等**先复制进备份目录，再重命名为 `disabled-` 前缀**（原文件不丢，**不能静默复活**），并写 `residue-isolated.txt` 逐条记录动作。
4. **部署新文件**
   - `scripts/*.py` → `<SkillDir>\scripts\`
   - `_local_guardrails/*.py` → `<SkillDir>\..\_local_guardrails\`
     **必须同级**——这是 V1 的硬布局契约：守夜人按 `SKILL_DIR.parent/_local_guardrails` 解析护栏。
5. **配置迁移**
   - `<SkillDir>\config.json` **已存在 ⇒ 不覆盖**（保留用户调参），只做「读时兼容」检查并报告：列出**未知字段**与**缺失的必需段**。
   - 不存在 ⇒ 由 `config.example.json` 生成，替换占位符：
     `{{SKILL_DIR}}` `{{SERVER_PY}}` `{{SERVER_CWD}}` `{{STRATA_HOME}}` `{{STRATA_COMPONENTS_DIR}}` `{{MODEL_CONFIG}}` `{{TOKENIZER_DIR}}` `{{PYTHON_EXE}}` `{{DEFAULT_MODEL_KEY}}` `{{DEFAULT_MODEL_ALIAS}}` `{{PEER_SKILL_DIR}}`。
   - **配置里的未知字段必须保留并报告，不静默丢弃**。
6. **计划任务**：注册/更新 `StrataLocalWatchdog`
   - 动作：`pythonw.exe` + `<SkillDir>\scripts\watchdog_service.py`
   - 触发器：**登录时**
   - 设置与现有安装一致：`-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval 1min`
   - `-SkipTask` ⇒ 跳过。
7. **验证**：调用 `verify-deploy-parity.ps1`（仓库 ↔ 部署哈希对账）。不一致 ⇒ **升级失败 ⇒ 自动调用 `rollback.ps1`** 回滚到升级前的备份，并给出明确失败原因。
8. **日志**：全程写 `<BackupRoot>\upgrade-<timestamp>.log`，每步带 `PASS/FAIL/SKIP` 与实际执行动作。

### 2.3 退出码

| 码 | 含义 |
|---|---|
| 0 | 升级成功（对账全部一致） |
| 1 | 升级失败（已自动回滚；若回滚也失败则需人工介入） |
| 2 | 参数 / 前置检查失败（**未做任何改动**） |
| 3 | 干跑完成（`-DryRun`，仅报告，未修改任何文件） |

### 2.4 失败回滚路径

```
upgrade.ps1
  ├─ 步骤 7 对账失败
  ├─→ rollback.ps1 -SkillDir <SkillDir> -BackupLabel <升级前备份标签>
  │     ├─ 隔离 V2 数据 → <BackupRoot>\post_v2_data\<timestamp>\
  │     ├─ 还原 config/runtime/logs/archive/cache/state/scripts/guardrails
  │     ├─ 还原计划任务定义（Register-ScheduledTask -Xml）
  │     ├─ 验证：哈希与 SHA256SUMS.txt 一致 + py_compile + 任务存在
  │     └─ 写 rollback-report-<timestamp>.txt
  └─→ upgrade 退出码 1
```

回滚失败时**备份目录仍然保留**，日志中明确打印备份路径，交人工介入。

---

## 3. `rollback.ps1` —— 回滚

### 3.1 参数

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `-SkillDir` | string | `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot` | 部署技能目录 |
| `-BackupLabel` | string | 空 | 备份标签（与 `-BackupRoot` 组合定位） |
| `-BackupPath` | string | 空 | 直接指定备份目录（优先于 `-BackupLabel`） |
| `-BackupRoot` | string | `<SkillDir>\..\_v2_backup` | 备份根目录 |
| `-KeepV2Data` | string | `'true'` | 是否隔离保留 V2 新增数据（规范要求：回滚**不得删除** V2 历史归档/事务证据） |
| `-RemoveExtraFiles` | string | `'false'` | 是否把「备份集之外的多余文件」移入隔离区（默认只报告，不动文件） |
| `-SkipTask` | switch | 关 | 不恢复计划任务定义 |
| `-TaskName` | string | `StrataLocalWatchdog` | 计划任务名 |
| `-PythonExe` | string | `python` | py_compile 验证用的 Python |

### 3.2 行为

1. **先隔离 V2 数据**（在还原文件之前）
   - V2 新增数据 = `<SkillDir>\runtime\context\` 下的 `wal / archive / manifests / blocks / cache / recall`。
   - 处理方式：**先复制**到 `<BackupRoot>\post_v2_data\<timestamp>\`，**再从部署位移除**原目录，并写 `COMPATIBILITY-NOTICE.txt` 说明数据兼容边界。
   - **不删除**任何历史归档或事务证据；只是从 V1 可见范围内移走。
2. **还原文件**：从备份的 `config / runtime / logs / archive / cache / state / scripts / guardrails` 段原位还原（`scripts` 段 ⇒ 还原成 V1 版 Python；`guardrails` 段 ⇒ 还原到 `<SkillDir>\..\_local_guardrails\`）。
   - `v2data` 段**不还原**到 V1 位（V1 无法读取），只在隔离阶段保留副本。
3. **多余文件检测**：以「本次备份实际包含的文件」反推部署位应有的文件集合，扫描受管目录（`scripts` / `_local_guardrails` / `runtime` / `logs` / `_STATE`），把不在集合内的文件判为「升级新增物」。
   - 默认**只报告、不删除**。
   - `-RemoveExtraFiles $true` ⇒ **移动**（非删除）到 `<BackupRoot>\post_v2_data\extra_<timestamp>\`，证据保留。
4. **还原计划任务定义**：`Register-ScheduledTask -TaskName <TaskName> -Xml <备份 XML> -Force`（`-SkipTask` 则跳过）。
5. **最小验证**
   - 还原后的文件哈希与备份 `SHA256SUMS.txt` 逐项一致；
   - `py_compile` 语法自检通过；
   - 计划任务存在。
6. **回滚报告** `<BackupRoot>\<Label>\rollback-report-<timestamp>.txt`，含逐段还原统计、多余文件清单、V2 数据隔离路径与兼容边界说明。

### 3.3 退出码

| 码 | 含义 |
|---|---|
| 0 | 回滚完成且验证通过 |
| 1 | 还原失败 / 还原后验证失败（哈希不一致、py_compile 失败等） |
| 2 | 参数错误（备份目录不存在、缺 `SHA256SUMS.txt`、未指定标签等） |

---

## 4. `verify-deploy-parity.ps1` —— 仓库 ↔ 部署哈希对账闸

### 4.1 参数

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `-SkillDir` | string | `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot` | 部署技能目录 |
| `-SourceRoot` | string | 脚本所在目录的上一级（= 仓库 `watchdog/`） | 仓库侧源根 |
| `-Json` | switch | 关 | 输出机器可读 JSON |
| `-Quiet` | switch | 关 | 只输出结果与退出码，不打印逐项明细 |

### 4.2 比对范围

1. 仓库 `watchdog/_local_guardrails/` 4 个 `.py` ↔ 部署 `<SkillDir>\..\_local_guardrails\` 4 个 `.py`
2. 仓库 `watchdog/scripts/*.py` ↔ 部署 `<SkillDir>\scripts\*.py`

每项输出：文件名、仓库 SHA256、部署 SHA256、状态、字节数。

状态枚举：

| 状态 | 含义 |
|---|---|
| `MATCH` | 两侧哈希一致 |
| `DIFF` | 两侧都存在但哈希不一致 |
| `MISSING_DEPLOY` | 仓库有、部署缺 |
| `MISSING_REPO` | 部署有、仓库无（部署位残留了不该存在的文件） |

### 4.3 退出码（CI 门禁语义）

| 码 | 含义 |
|---|---|
| 0 | 全部一致 |
| 1 | **有任何差异**（DIFF / MISSING_DEPLOY / MISSING_REPO） |

### 4.4 `-Json` 输出结构

```json
{
  "ok": true,
  "checked": 13,
  "mismatches": [],
  "items": [
    { "group": "guardrails", "file": "compact_archive.py", "status": "MATCH",
      "repo_path": "...\\watchdog\\_local_guardrails\\compact_archive.py",
      "deploy_path": "...\\skills\\_local_guardrails\\compact_archive.py",
      "repo_sha256": "AB5E...", "deploy_sha256": "AB5E...",
      "repo_bytes": 14120, "deploy_bytes": 14120 }
  ],
  "source_root": "...\\dsh-strata-watchdog\\watchdog",
  "skill_dir": "C:\\Users\\Administrator\\.workbuddy\\skills\\strata-local-autopilot",
  "exit_code": 0
}
```

**stdout 纯净性**：带 `-Json` 时，脚本把 JSON 写到 **stdout**，所有人类可读提示（含 `[通过]` / `[失败]` 结论行）改写到 **stderr**。因此可以直接：

```powershell
$json = & powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\verify-deploy-parity.ps1 -Json -Quiet | ConvertFrom-Json
```

不带 `-Json` 时提示照常走 stdout（`Write-Host`）。

> **实现陷阱（已修）**：PowerShell **变量名大小写不敏感**，局部变量 `$json` 与开关参数 `$Json` 是**同一个变量**。若在 JSON 分支里写 `$json = $obj | ConvertTo-Json ...`，赋值会把 JSON 字符串强制转换成 `SwitchParameter`，抛
> `Cannot convert value "System.String" to type "System.Management.Automation.SwitchParameter"`。
> 正确写法是用**不同名**的局部变量（如 `$jsonText`）。这是本脚本 JSON 输出的真实历史缺陷，修复记录见 §8。

### 4.5 CI 用法

```yaml
# 以门禁语义挂在 CI 的「部署前 / 部署后」检查节点
- name: 仓库↔部署 哈希对账
  shell: pwsh
  run: |
    powershell -ExecutionPolicy Bypass -File .\watchdog\scripts\verify-deploy-parity.ps1 `
      -SkillDir "C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot" -Json -Quiet
# 退出码 0 = 通过；1 = 存在差异，CI 应失败并阻断
```

该脚本**只读**，不修改任何文件，因此可以随时在 CI 或人工检查中反复运行。

---

## 5. 数据兼容边界（V1 ↔ V2.1）

| 数据 | V1（`watchdog_service.py`）可读性 | 处理方式 |
|---|---|---|
| `config.json` | 可读 | 升级**不覆盖**；回滚从备份原样还原 |
| `runtime\heartbeat.json` 等 | 可读 | 备份 / 原位还原 |
| `logs\compact_archive.jsonl`、`logs\summary_cache.jsonl` | 可读（历史归档） | 备份 / 原位还原 |
| `logs\blocks_cache.json` | 可读（缓存） | 备份 / 原位还原 |
| `_STATE\*` | 可读（用户数据） | 备份 / 原位还原 |
| `runtime\context\wal` | **不可读** | 隔离保存，不还原到 V1 位 |
| `runtime\context\archive` | **不可读** | 同上 |
| `runtime\context\manifests` | **不可读** | 同上 |
| `runtime\context\blocks` / `cache` / `recall` | **不可读** | 同上 |

**边界说明**：V1 守夜人不认识 WAL / Manifest / Recall 数据结构，也不读 `runtime\context\` 下的任何文件；V2.1 的 context 引擎是唯一写入者。因此回滚到 V1 后这些数据对 V1 **不可见、不可读**，但已完整隔离保存到 `post_v2_data\<timestamp>\`（含 `COMPATIBILITY-NOTICE.txt`），重新升级到 V2.1 后可由 V2 的恢复流程（`recover()`）按 WAL + Manifest 证据重新接管。**该目录不得删除**——它承载 V2 的事务证据与历史归档。

---

## 6. §19 条款 ↔ 实现对照

| §19 条款 | 实现位置 |
|---|---|
| 在独立分支操作；记录 V1 SHA、分支、工作区状态和原安装路径 | `backup.ps1` → `version/deployment-info.json` + `manifest.json`；`upgrade.ps1` 步骤 1 的 git 检查 |
| 备份 config、runtime、logs、归档、缓存、计划任务定义和用户数据，并验证备份可读 | `backup.ps1` 全部 12 段 + `SHA256SUMS.txt` 回读校验 |
| 先完成 V1 功能基线和工具接口清单；任何差异都记录 | `version/` 段基线哈希 + `upgrade.ps1` 配置迁移差异报告（未知字段 / 缺失段） |
| 旧状态文件先只读导入，由 V2 对应聚合写入者生成新快照；不得多个组件同时写旧文件 | 备份只读复制旧文件；`upgrade.ps1` 步骤 3 隔离旧残迹而非就地续写 |
| 配置迁移保留未知字段并报告；不静默丢弃字段 | `upgrade.ps1` 步骤 5：已有 `config.json` 不覆盖，未知字段与缺失必需段全部列出 |
| 升级失败停止 V2，按回滚脚本恢复 V1 运行所需文件；V2 新增数据保留独立副本 | `upgrade.ps1` 步骤 7 → 自动调用 `rollback.ps1`；`rollback.ps1` 的 V2 数据隔离段 |
| 只有在所有消费者迁移并通过回归后，才可提出删除旧兼容路径的 PR | 本文不涉及删除；`upgrade.ps1` 从不删除任何旧兼容路径 |
| 回滚不得删除 V2 产生的历史归档或事务证据 | `rollback.ps1`：`Copy-Item` 后再 `Remove-Item`，且写入 `COMPATIBILITY-NOTICE.txt`；多余文件也只「移动」不删除 |
| 若 V1 无法直接读取 V2 数据，必须明确隔离保存并说明数据兼容边界 | 见 §5 与 `post_v2_data\<timestamp>\COMPATIBILITY-NOTICE.txt` |

§17.2 覆盖点：备份 V1 配置 / runtime / 日志 / 历史归档 / 计划任务定义 / 版本信息（`backup.ps1`）；验证计划任务定义（`task\` 段 XML + `rollback.ps1` 的 `Register-ScheduledTask -Xml` 还原）；执行 V1 升级与失败回滚（`upgrade.ps1` 步骤 7 自动回滚链路）。

---

## 7. 已知限制

1. **计划任务注册需要管理员权限**。普通会话下 `Register-ScheduledTask` 对 `StrataLocalWatchdog` 返回「拒绝访问」；`upgrade.ps1` 将其记为 **WARN 而非阻断**，需人工以管理员身份补注册。
2. **旧残迹备份体积大**。默认 `-IncludeOldResidue true` 会把 `.dsh` 带毒位（约 429 文件 / 21 MB）一并只读复制进备份；磁盘紧张时可传 `-IncludeOldResidue false`。
3. **git 脏检查的载荷范围是白名单式的**：只有 `watchdog/scripts/*.py`、`watchdog/_local_guardrails/*.py`、`watchdog/config.example.json` 算「载荷脏」。其它未提交改动只 WARN，不阻断（否则脚本自身无法部署）。
4. **`-DryRun` 不做备份**，因此干跑期间没有可回滚基线；真实执行前会自动新建带时间戳的备份。
5. **回滚不会自动清理「升级新增」的脚本文件**，只报告；需要显式 `-RemoveExtraFiles true` 才会移入隔离区（移动而非删除）。
6. **计划任务的账户 / 登录类型 / 环境变量 / GPU 访问**等深度验证依赖 `Export-ScheduledTask` 导出的 XML 与人工审阅，脚本只做「导出 + 存在性 + 还原」三件事。
7. **重启 / 注销重登场景**的启动与恢复验证需要人工触发，本套脚本不代劳。
8. **`-AllowDirty` 会同时覆盖「载荷脏」**。仓库正在开发时（新增 `scripts\*.py` 等未提交文件），升级会被 git 闸拦住；加 `-AllowDirty` 可放行，但**会真的把未提交的文件部署到运行位**，请确认后再用。
9. **布尔参数一律用字符串传**（见 §0）。`-IncludeOldResidue $true` 这种写法在 PS 5.1 的 `-File` 调用下会直接抛参数转换异常。

---

## 8. 沙箱演练记录（2027-01-02）

演练环境：`$env:TEMP\wd-final3\strata-local-autopilot` + 同级 `_local_guardrails`（假 V1 技能目录，含 `config.json` / `runtime\heartbeat.json` / `logs\{watchdog.log,compact_archive.jsonl,blocks_cache.json}` / `_STATE\summary.md` / 3 个假 `scripts\*.py` / 4 个假 `_local_guardrails\*.py` / `runtime\context\{wal,archive,manifests,blocks,cache,recall}` 各 1 文件）。
**真实部署位 `C:\Users\Administrator\.workbuddy\skills\strata-local-autopilot` 全程未被触碰**（计划任务 Running、pythonw pid 10116、11500 监听不变；线上护栏 4 文件 SHA256 与基线一致；带毒旧位未改名、未出现 `disabled-*`；skills 根下未生成 `_v2_backup`）。

| 步骤 | 命令 | 结果 | 关键输出 |
|---|---|---|---|
| 1 | `backup.ps1 -SkillDir <sandbox> -BackupRoot <sb>\_v2_backup -Label sandbox-01 -OldResidueDir <sb>\no-residue` | **PASS** exit 0 | `[通过] 备份完成且回读校验通过（21/21）`；产出 `SHA256SUMS.txt`（格式 `<HASH>  <段>/<相对路径>`）、`manifest.json` |
| 2 | `upgrade.ps1 -SkillDir <sandbox> -SkipTask -DryRun -AllowDirty` | **PASS** exit 3 | `[干跑完成] 未修改任何文件。日志：…\_v2_backup\upgrade-20270102-030514.log` |
| 3 | `upgrade.ps1 -SkillDir <sandbox> -SkipTask -AllowDirty` | **PASS** exit 0 | `[通过] 源文件齐全（10 项）` / `[通过] py_compile 语法自检通过（13 个文件）` / `[通过] 自动备份完成：…\_v2_backup\20270102-030514` / `[通过] 步骤 4：新文件部署完成` / `[警告] 未知字段（已保留，未丢弃）：default_model, schema, custom_user_field` / `[警告] 必需段缺失：models` / `[通过] 步骤 7：哈希对账全部一致` / `[通过] 升级完成。对账一致。` |
| 4 | `verify-deploy-parity.ps1 -SkillDir <sandbox>` | **PASS** exit 0 | `检查项：13  不一致：0` / `[通过] 仓库 ↔ 部署完全一致（13 项）` |
| 4b | `verify-deploy-parity.ps1 -SkillDir <sandbox> -Json -Quiet` | **PASS** exit 0 | stdout 22122 B **纯 JSON**，可 `ConvertFrom-Json`：`ok=True checked=13 mismatch=0 items=13 exit=0`；stderr 716 B 承载人类提示 |
| 5 | `rollback.ps1 -SkillDir <sandbox> -BackupLabel sandbox-01 -SkipTask` | **PASS** exit 0 | 6 个 V2 段隔离到 `post_v2_data\20270102-030521\`（每段 7 字节，已复制并从部署位移除）+ `COMPATIBILITY-NOTICE.txt`；`[信息] 多余文件（备份集之外）6 个：已报告未删除`；`[通过] 哈希校验通过：21/21 项与 SHA256SUMS.txt 一致`；`[通过] py_compile 语法自检通过（13 个文件）`；`[通过] 回滚完成且验证通过`；`兼容边界：V1 无法直接读取 V2 数据，副本已保留，重新升级后由 V2 recover() 接管。` |
| 6 | 与升级前基线逐文件 SHA256 比对 | **PASS** | `SAME=13 DIFF=0 MISSING=6 EXTRA=6`；MISSING 恰为被隔离的 `runtime\context\` 6 个 V2 文件（预期）；EXTRA 恰为升级新增的 6 个脚本（`compact_gate.py` / `compact_recall.py` / `import_legacy_context.py` / `gen_lifecycle_matrix.py` / `selftest_strata_blocks.py` / `selftest_strata_compact_sync.py`），全部被「多余文件」检测捕获且**未被删除** |
| 7 | **自动回滚链路**（在沙箱部署位放一个仓库没有的 `scripts\legacy_stale_v1.py`，人为制造对账不一致） | **PASS** upgrade exit **1** | `[失败] 步骤 7：哈希对账失败（verify-deploy-parity 退出码 1）` → `[失败] 升级失败：进入自动回滚流程` → `[通过] 文件还原完成：13 个` → `[通过] 哈希校验通过：13/13 项与 SHA256SUMS.txt 一致` → `[通过] 回滚完成且验证通过` → `[通过] 自动回滚成功（退出码 0），已恢复到升级前状态`；回滚后 `config.json` 恢复为 `{"schema":"v1","marker":"KEEP"}` |
| 8 | 最终全链路复测（`$env:TEMP\wd-final7`，含 `runtime\context\{wal,archive,manifests,blocks,cache,recall}` 与 `logs\compact_archive.jsonl`） | **PASS** | backup exit 0（`20/20` 回读校验通过）→ dryrun exit 3 → upgrade exit 0 → parity exit 0（`13 项`一致）→ rollback exit 0（`文件还原完成：14 个`、`哈希校验通过：20/20`、`py_compile 通过（13 个文件）`、`回滚完成且验证通过`）；基线比对 `SAME=12 DIFF=0 MISSING=6 EXTRA=59`，MISSING 恰为被隔离的 6 个 `runtime\context\*\data.bin`，隔离区 `post_v2_data` 共 7 个文件（6 数据 + `COMPATIBILITY-NOTICE.txt`）**未被删除** |

语法自检：四个脚本 `[System.Management.Automation.PSParser]::Tokenize(...)` 均 **errors=0**，文件头字节均为 `239,187,191`（UTF-8 with BOM）。

### 8.1 演练中修复的真实缺陷（供后续维护参考）

| # | 症状 | 根因 | 修复 |
|---|---|---|---|
| 1 | `-File` 调用时所有 `[bool]` 形参报 `Cannot convert value "System.String" to type "System.Boolean"` | PS 5.1 的 `-File` 模式把命令行值一律当字符串 | 布尔形参改声明为 `[string]`，脚本内 `ConvertTo-Bool` 解析成独立布尔变量（不能用同一变量名，否则 `"False"` 是真值） |
| 2 | `-Json` 永远不输出 JSON，且报 `Cannot convert value "System.String" to type "System.Management.Automation.SwitchParameter"` | PowerShell 变量名大小写不敏感：`$json` 与开关参数 `$Json` 是同一个变量 | 局部变量改名 `$jsonText`；`-Json` 时人类提示分流到 stderr，stdout 保持纯 JSON |
| 3 | 沙箱升级被 git 闸误杀（新增的 `compact_gate.py` / `compact_recall.py` 尚未提交） | 载荷白名单把「新增未跟踪文件」也算作「被改动」 | 保留默认阻断（这是正确的保护），但新增 `-AllowDirty` 可放行并 WARN 列出全部项 |
| 4 | 回滚报告里多余文件的相对路径被切坏（`compact_gate.py` 显示成 `ct_gate.py`） | `$f.FullName.Substring($SkillDir.TrimEnd('\').Length + 1)` 对**技能目录之外**的同级护栏目录按 SkillDir 长度硬截断 | 按前缀分支：在 `SkillDir` 内用 SkillDir 相对；在 `SkillParent` 内用 `..\` + SkillParent 相对；否则用叶子名。移动到隔离区时剥掉前导 `..\`、其余分隔符换 `_`（避免目录穿越与非法文件名） |
| 5 | 计划任务 XML 与 `SHA256SUMS.txt` 回读可能乱码 | PS 5.1 的 `Get-Content` 默认按 ANSI 读，UTF-8 文件里的非 ASCII 会损坏 | 所有 `Get-Content` 显式加 `-Encoding UTF8`；写文件统一用 `[System.IO.File]::WriteAllText` + 显式 `UTF8Encoding`（脚本本体用带 BOM 的 UTF-8） |
