# ADR-013 部署树布局：V2 包树随安装器落到 `<SkillDir>/watchdog/`

- 状态：已采纳
- 日期：2027-01-02
- 关联：ADR-011（兼容性与迁移）、ADR-012（轻量部署）、规范 §15、A3-migration-map

## 问题背景

ADR-012 定的部署形态是「复制即运行」：不 pip install、不装系统级组件、不强制环境变量。
但 V1 的部署面只有两块载荷：`scripts/*.py` 与同级的 `_local_guardrails/*.py`，两者都是**扁平脚本**，
靠 `sys.path` 里直接可 import 的模块名互相引用，没有包。

V2 引入 `watchdog/<subpkg>/` 包结构（adapters / app / compatibility / context / control /
infrastructure / intelligence / lifecycle / proxy / resources 共 10 个子包），而新代码之间用
**绝对包名**互相引用（`from watchdog.context.engine import ContextEngine`、
`from ..compatibility import legacy_paths`）。这带来两个硬约束：

1. 部署位上必须存在一棵**可导入的 `watchdog` 包**，否则 V2 的模块间 import 在安装后直接
   ImportError——「复制即运行」当场破功。
2. 计划任务的启动命令 `pythonw.exe "<SkillDir>\scripts\watchdog_service.py"` 是既有契约，
   **一个字都不能改**；`scripts/watchdog_service.py` 必须继续待在 `<SkillDir>/scripts/`。

同时 ADR-011 决策 2 规定 `_local_guardrails` 是**冻结面单一真源**：智能层只能通过 facade
调用它，**不允许复制其逻辑**。护栏的定位约定是「技能目录的同级目录」
（`<SkillDir>/../_local_guardrails`），V1 的 `watchdog_service.py` 与
`watchdog/compatibility/legacy_paths.py` 都按这个约定找它。

于是问题变成：V2 包树该落在部署位的哪一层？落在 `<SkillDir>/watchdog/` 还是别的位置？
护栏要不要跟着进包树？计划任务入口怎么保持不变？

## 决策

1. **V2 包树随安装器落到 `<SkillDir>/watchdog/`**——即
   `<SkillDir>/watchdog/{adapters,app,compatibility,context,control,infrastructure,intelligence,lifecycle,proxy,resources}/`。
   这是**绝对包名 import 的前提**：部署位上 `sys.path` 的根是 `<SkillDir>`，
   `<SkillDir>/watchdog/` 没有 `__init__.py`（命名空间包），各子包各有自己的 `__init__.py`，
   于是 `import watchdog.app.bootstrap` 在部署位上直接可解析。
   选这个位置而不是别处，有三个理由：
   - **不写死绝对路径**：包名 `watchdog` 恒定，路径全部由 `__file__` 推导
     （`bootstrap.package_root()` = `Path(__file__).resolve().parent.parent`）；
   - **不污染技能目录顶层**：技能目录的公开布局（`scripts/`、`runtime/`、`logs/`、`_STATE/`、
     `config.json`）保持不变，V2 包树整体收在一个子目录里；
   - **不新增安装步骤**：仍然是一次复制，没有 pip、没有环境变量、没有注册表（ADR-012 不变）。

2. **复制规则**：安装器与搭台工具都复制这 10 个子包下的**全部文件**（当前全是 `.py`，
   2027-01-02 实测 51 个，随子包增删而变；将来子包里出现 `.json` 模板之类也不会漏），保持相对目录结构；
   排除项（任何路径层级命中即排除）：`scripts/`（已单独复制到 `<SkillDir>/scripts/`，
   不能被包树覆盖或搬走）、`tests/`（只在仓库跑）、`logs/`、`runtime/`、`_STATE/`（运行期产物）、
   `__pycache__/`（字节码缓存）、`_local_guardrails/`（见决策 3）。
   包树根**不落** `watchdog/__init__.py`——保持命名空间包形态。
   安装器、搭台工具、对账闸三者用**同一口径**（同一份子包名单 + 同一份排除名单 +
   同样的「全文件」范围），三边才对得上。

3. **护栏不进包树。** `_local_guardrails` 的真源仍然只有**一份**：技能目录**同级**的那一份
   （`<SkillDir>/../_local_guardrails`）。包树里**不含**任何 `_local_guardrails` 副本——
   复制一份就等于复制了冻结面，既违反 ADR-011 的「单一真源」，
   也会让 `check_frozen_surface.py` 的哈希闸面对两个真源而失效。
   智能层仍通过 facade（`watchdog/compatibility/legacy_paths.py` + `watchdog/intelligence/guardrails.py`）
   调用同级护栏，不复制其逻辑。

4. **计划任务入口与安装布局不变。** 计划任务仍然是
   `pythonw.exe "<SkillDir>\scripts\watchdog_service.py"`，触发器仍然是 `AtLogOn`；
   `watchdog/scripts/*.py` 仍然复制到 `<SkillDir>/scripts/`，**照旧**（脚本同时被
   `upgrade.ps1` 与 `verify-deploy-parity.ps1` 按平铺目录引用）。
   V2 包树是**增量**载荷：不替换脚本，不改命令行，不改触发器。

5. **部署位自检**（安装器与搭台工具都做）：
   - 包树结构自检：10 个子包齐备（缺子包只告警——并行开发期可能还没落地）；
      包树内**不许**出现 `_local_guardrails`；包树根**不许**出现 `__init__.py`（命名空间包形态）；
      同级护栏目录必须在位。
   - 包树语法自检：`py_compile` 全部包内 `.py`（装不上去、装上去跑不起来都等于没装）。
   - 包树可导入性自检：把 `<SkillDir>` 塞进 `sys.path` 后 `import watchdog.app.bootstrap`。
     `bootstrap.py` 还没落地时**跳过**并明确报出，**不算失败**；落地了但导入失败 → 安装失败。
     自检同时断言 `watchdog.__path__` 里含我们那一段——PyPI 上存在同名包 `watchdog`
     （文件系统事件监控库），它是**普通包**（带 `__init__.py`），装在目标机器上会**整个盖掉**
     我们的命名空间包，被遮蔽时明确报 `FAIL_SHADOWED` 而不是等到线上才发现。
   - **自检不得往部署位写字节码**：可导入性自检用 `python -B` 跑；包树语法自检用
     `PYTHONPYCACHEPREFIX` 指向临时目录（编译完恢复原环境变量并删临时目录），
     或者 `py_compile(cfile=<临时目录>)`。这样**包树目录里不留 `__pycache__`**
     （否则哈希对账会被自检自己污染）。搭台工具与 `upgrade.ps1` 同样遵守这条。
     （安装器对 `scripts/` 的那一次 `py_compile` 是 V1 既有行为，保留不动——
     它产生的是 `scripts\__pycache__`，不在包树里，不影响包树对账。）
   - **哈希对账纳入包树**：`verify-deploy-parity.ps1` 增加第三组（C），
     按**相对路径**逐文件 sha256 比对 `<SourceRoot>\<10 子包>\` ↔ `<SkillDir>\watchdog\<10 子包>\`，
     排除名单与安装器一致。部署位缺包树时按 `MISSING_DEPLOY` 逐条报出（门禁 FAIL）。

6. **V1→V2.1 升级路径与安装路径部署同一棵包树。** `upgrade.ps1` 的步骤 4 在复制
   `scripts/` 与 `_local_guardrails/` 之后，同样把这 10 个子包复制到 `<SkillDir>\watchdog\`，
   排除名单与安装器逐字一致；步骤 7b 追加两道包树自检（`py_compile` +
   `import watchdog.app.bootstrap` 可导入性），口径与安装器一致。
   于是**升级位与全新安装位布局相同**，哈希对账闸（第三组 C）对两者一视同仁。
   回滚（`rollback.ps1`）**不**删除部署位的包树副本：它是仓库代码的副本，V1 脚本不引用它，
   留着不影响回滚后的 V1 运行（回滚只还原 scripts / 护栏 / 运行期数据）。
   - **源侧包树齐全性进前置检查（退出码 2，未做任何改动）**：`upgrade.ps1` 的 1.2
     把 10 个子包的 `__init__.py` 与入口 `app/bootstrap.py` 并入「源文件齐全」清单，
     1.2b 另查包根 + 10 个子包目录（目录是容器，不能混进按 `-PathType Leaf` 判的清单）。
     为什么必须前置拦：源侧包树不全时步骤 4 只会「少复制」（只 WARN），
     要一直等到步骤 7b 在**部署位**自检才炸 —— 那时备份已建、部署已改，回滚代价大得多。
     与安装器口径一致：**缺了就是源文件不齐，不允许「装一半」。**

## 考虑过的替代方案

- **包树落到 `<SkillDir>/scripts/watchdog/`**：否。`scripts/` 是脚本的公开位置，
  塞一棵包进去会让 `scripts/*.py` 的平铺约定失效，`verify-deploy-parity.ps1` 与
  `upgrade.ps1` 的对账口径全变。
- **把包树打成一个 zip/自解压包**：否。违反 ADR-012「复制即运行」，
  且引入解压失败这种新的失败模式。
- **给包树加 `watchdog/__init__.py` 变成普通包**：否（虽然能防同名遮蔽）。
  一旦变成普通包，`sys.path` 里任何同名目录都会抢先命中，遮蔽风险反而更隐蔽；
  保持命名空间包 + 自检断言 `__path__` 是更诚实的做法。
- **让护栏也进包树（`watchdog/_local_guardrails/`）**：否。破坏 ADR-011 单一真源与冻结面哈希闸。
- **改计划任务命令行指向新入口**（如 `pythonw.exe "<SkillDir>\watchdog\app\bootstrap.py"`）：否。
  计划任务命令行是既有契约，ADR-005 的双触发器与实机部署记录都基于它，改它等于改部署面。

## 取舍与副作用

- 部署位多一个目录（2027-01-02 实测 51 个 `.py`，随子包增删而变）；
  技能目录顶层布局不变，向后兼容。
- 护栏仍是「技能目录同级」——安装器要同时写 `<SkillDir>/` 与 `<SkillDir>/../` 两处，
  这点与 V1 一致，没有新增运维负担。
- 同名包遮蔽风险：命名空间包会被普通包盖掉。已用自检断言 `__path__` 挡住「装完才发现」，
  但**目标机器若装了 PyPI 的 `watchdog` 包，运行期仍可能遮蔽**——这是已知残留风险，
  重新评估条件见下。
- `upgrade.ps1`（V1→V2.1 升级路径）**已**部署包树（2027-01-02 落地）：步骤 4 复制 10 个子包，
  步骤 7b 追加 `py_compile` + 可导入性两道自检，升级位与全新安装位布局一致。
  回滚（`rollback.ps1`）**不**删除部署位的包树副本：它是仓库代码的副本，V1 脚本不引用它，
  留着不影响回滚后的 V1 运行（回滚只还原 scripts / 护栏 / 运行期数据）。

## 验证方法

- `python watchdog/scripts/stage_deploy_layout.py --dest <temp> --run-selftests`：
  搭台目录出现 `<dest>/<skill>/watchdog/<10 子包>/`；结构自检 PASS；
  可导入性自检 PASS（`bootstrap.py` 未落地时为 `SKIPPED_MISSING`）。
- `powershell -File watchdog/install-watchdog.ps1 -SkillDir <temp> ... -SkipTask` 干跑
  （或孪生脚本 `watchdog/install-watchdog-bom.ps1`，两者内容一致）：
  `<SkillDir>/watchdog/` 出现 10 个子目录、文件数与仓库包范围一致；
  包树 py_compile 通过；可导入性自检通过；**包树目录里不留 `__pycache__`**。
  （2027-01-02 实测：`install-watchdog.ps1` 原本**不带 UTF-8 BOM**，Windows PowerShell 5.1
  按 ANSI 解码其中文注释会解析失败（PSParser 报 3 个错误、实跑直接崩在第 53 行）；
  现已补上 BOM，两份脚本逐字符一致、PSParser 错误数 0、5.1 实跑退出码 0。
  仓库既有约定也是「脚本本体用带 BOM 的 UTF-8」，见 `docs/design/operations-scripts.md`。）
- `powershell -File watchdog/scripts/upgrade.ps1 -SkillDir <temp>/<skill> -SkipTask -SkipResidue -AllowDirty`：
  升级位出现 `<SkillDir>/watchdog/<10 子包>/`（2027-01-02 实测 51 个 .py）；
  步骤 7b 两道自检 PASS；步骤 7 对账 67 项 0 差异（项数 = 护栏 5 + scripts 11 + 包树 51）。
  （仓库在并行开发中，包树文件数会变；断言看的是「子包数 10 + 对账 0 差异」，不是写死数字。）
  失败路径实测：故意在包内文件里写语法错 → 步骤 7b py_compile FAIL → 升级退出码 1 →
  自动回滚成功（回滚不删包树副本，V1 脚本不引用它）。
- `powershell -File watchdog/scripts/verify-deploy-parity.ps1 -SkillDir <temp>/<skill> -SourceRoot <repo>/watchdog`：
  包树逐文件 sha256 与仓库一致（纳入包树对账后）。
- 断言：`<SkillDir>/watchdog/` 内**没有** `_local_guardrails/`；
  `<SkillDir>/watchdog/__init__.py` 不存在；`<SkillDir>/scripts/watchdog_service.py` 仍在原位；
  计划任务 Action 的 Argument 仍为 `"<SkillDir>\scripts\watchdog_service.py"`、Trigger 仍为 AtLogOn。

## 重新评估条件

- 目标机器普遍安装 PyPI 的 `watchdog` 包，导致运行期遮蔽成为真实事故源时，
  重审「命名空间包 vs 普通包」这一条（可能要给包树加 `__init__.py` 或改包名）。
- 升级路径与安装路径的包树口径若将来分叉（子包名单 / 排除名单只改了其中一处），
  重审决策 1 的目录位置与「四处同口径」这条硬约束。
- 若技能目录的公开布局（对外暴露给插件/用户的部分）发生变化，重审「包树收在子目录」这一条。
