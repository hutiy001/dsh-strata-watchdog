# ARCHITECTURE — STRATA 守夜人 V2.1 架构说明

> 本文档对应规范 §2（总体架构）、§3（ADR）、§4（数据所有权与单一写入者）、§15（建议目标目录结构）。
> 覆盖范围：仓库目录结构、模块依赖图（单向、无循环）、模块职责边界、启动入口、数据聚合与「单一写入者（single writer）」边界、双平面（Control Plane / Data Plane）隔离、ADR 索引。
> 读者：实施与审查 V2.1 重构的开发者、代码审查人、验收人。
> 证据标注约定：**[已验证]** = 本轮在仓库中读到或实跑确认；**[未验证]** = 依据文档/规范推断但未实跑；**[需实机]** = 必须在真实 Windows + STRATA 环境验证。
> 相关文档：[接口契约](./API.zh.md)、[配置 Schema](./CONFIGURATION.zh.md)、[迁移方案](./MIGRATION.zh.md)、[测试与门禁](./TESTING.zh.md)、[控制面协议定稿](./design/control-protocol.md)、[运维脚本](./design/operations-scripts.md)。

---

## 1. 设计原则（规范 §1.3）

| 原则 | 英文原文 | 在 V2.1 仓库中的落法 |
| --- | --- | --- |
| 模块化单体 | Modular monolith | 一个 Python 守夜人进程承载全部模块；`watchdog/app/` 是唯一装配点 **[已验证]** |
| 控制/数据面分离 | Control plane / Data plane separation | `watchdog/control/`（127.0.0.1:11502）与 `watchdog/proxy/`（127.0.0.1:11500）独立进程内线程、独立路由、独立认证 **[已验证]** |
| 按聚合边界单一写入者 | Single writer per data aggregate | 见 §6 所有权表；租约、命令、压缩事务各有唯一写入模块 **[已验证]** |
| 机器级 GPU 协调 | Machine-level GPU coordination | `watchdog/resources/gpu_coordinator.py`，文件态租约 + fencing token **[已验证]** |
| 双生命周期正交 | Orthogonal server/model lifecycles | `watchdog/lifecycle/fsm.py` 中 `SERVER_TRANSITIONS` 与 `MODEL_TRANSITIONS` 两张独立表 **[已验证]** |
| 可诊断/可恢复/可审计 | Diagnosable, recoverable, auditable | 状态快照含 `schema_version/revision/writer_instance_id/updated_at`；命令、租约、压缩事务全部落盘 **[已验证]** |
| 默认本机安全 | Localhost-first, least privilege | 管理面仅回环 + Bearer 令牌；`proxy.listen_host` 默认 `127.0.0.1` **[已验证]** |
| 兼容性优先 | Compatibility first | `watchdog/compatibility/` 提供 V1 投影与 facade；`_local_guardrails/` 冻结面原位不动 **[已验证]** |

---

## 2. 仓库目录结构

### 2.1 顶层

```
dsh-strata-watchdog/
├── index.js                  # DSH 插件面（4 工具 + 1 命令，冻结契约）        [已验证]
├── selftest.mjs              # 插件自检（21 项）                            [已验证]
├── package.json              # 插件清单（name=dsh-strata-watchdog version=1.0.0）[已验证]
├── cordis.patch.yml          # Cordis 补丁（仓库版保留占位符，不带本机路径）    [已验证]
├── locale/{en,zh}.json       # 插件多语言                                     [已验证]
├── selftest-fixture/         # 插件自检夹具                                  [已验证]
├── icon.svg                  # 图标                                          [已验证]
├── .github/workflows/ci.yml  # CI：冻结面闸 → 单元测试 → 插件自检 → 部署布局  [已验证]
├── docs/
│   ├── ARCHITECTURE.zh.md    # ← 本文
│   ├── API.zh.md             # 接口契约
│   ├── CONFIGURATION.zh.md
│   ├── MIGRATION.zh.md
│   ├── TESTING.zh.md
│   ├── adr/                  # 12 份 ADR（全 Accepted）+ README.md
│   ├── audit/                # A1 仓库盘点 / A2 漂移与环境 / A3 迁移映射
│   ├── design/               # control-protocol.md / operations-scripts.md
│   ├── DETAIL.md / DETAIL.zh.md / lifecycle-matrix.md
└── watchdog/                 # 守夜人实现（Python 包）
```

### 2.2 `watchdog/` 包内结构（实测 **[已验证]**）

规范 §15 给的是「建议目标结构」，并明确「目录和模块名称是建议边界，不是机械拆文件指令」。当前仓库的实际落位与 §15 的对照：

| §15 建议 | 当前仓库实际 | 差异说明 |
| --- | --- | --- |
| `app/`（bootstrap, application, dependency wiring） | `app/__init__.py`、`app/wiring.py`（5540 B） | **bootstrap/application 尚未落地**；`wiring.py` 已是唯一装配点 |
| `control/`（management_api, command_dispatcher, operations, auth） | `control/admin_api.py`（22148 B）、`control/commands.py`（13504 B） | `operations.py`/`auth.py` 未拆出，认证逻辑内联在 `admin_api.py` |
| `lifecycle/`（supervisor, server_fsm, model_fsm, process, recovery） | `lifecycle/fsm.py`（21178 B）、`lifecycle/manager.py`（9648 B）、`lifecycle/process.py`（17721 B） | 两台状态机合并在 `fsm.py`（两张转移表），`manager.py` 是生命周期服务门面 |
| `resources/`（coordinator, lease, arbitration, gpu_monitor） | `resources/gpu_coordinator.py`（25204 B） | 协调/租约/仲裁合并在一个模块；gpu_monitor 以 `vram_free_sampler` 回调注入 |
| `adapters/strata/` | `adapters/strata/summarize.py`（7777 B） | 目前只落地摘要适配 |
| `proxy/`（server, handler, streaming, security, inference_lease） | `proxy/data_plane.py`（26951 B）、`proxy/inference_lease.py`（21036 B） | server/handler/streaming/security 合入 `data_plane.py` |
| `context/`（token, policy, summarizer, quality, WAL, archive, manifest, recall） | `context/` 共 12 个模块：`engine.py` 48897 B、`blocks.py` 22285 B、`summarizer.py` 22036 B、`archive.py` 18329 B、`manifest.py` 13409 B、`hook.py` 13299 B、`recall.py` 8110 B、`token.py` 8209 B、`quality.py` 8627 B、`policy.py` 7329 B、`wal.py` 7293 B、`__init__.py` 1263 B | 与 §15 一致，另多 `engine.py`（事务编排）与 `hook.py`（数据面钩子） |
| `intelligence/`（guardrails, repeat, reasoning, goals, external_state） | `intelligence/` 6 个模块，最大 `external_state.py` 7794 B | 与 §15 一致；**转发**而非复制 V1 四层实现 **[已验证]** |
| `infrastructure/`（config, persistence, event_log, diagnostics, observability） | `infrastructure/` 6 个模块，`config.py` 22551 B 最大（`persistence.py` 12176 B、`event_log.py` 13030 B、`diagnostics.py` 6218 B、`observability.py` 5724 B） | 与 §15 一致 |
| `compatibility/`（v1_config, v1_state, legacy_paths） | `compatibility/v1_config.py` 16233 B、`v1_state.py` 16144 B、`legacy_paths.py` 13778 B | 与 §15 一致（ADR-011 正文写作 `config_compat.py`，**实际文件名是 `v1_config.py`**，以代码为准） |
| `scripts/`、`tests/` | 见下表 | — |
| — | `watchdog/_local_guardrails/`（5 文件：4 冻结 + `compact_gate.py` 22435 B） | **V1 冻结面，原位不动**；`intelligence/` 经 `compatibility/legacy_paths.py` 转发调用 **[已验证]** |

`watchdog/scripts/` **[已验证]**：

| 文件 | 字节 | 作用 |
| --- | --- | --- |
| `watchdog_service.py` | 103858 | **当前唯一进程入口**（V1 单体，计划任务实际执行它；阶段 G 原子写硬化 +2032 B，阶段 H POSIX 导入修复 +1735 B） |
| `strata_tokenizer.py` | 29504 | 分词器（第三方 `regex` 依赖，失败回落粗估） |
| `strata_lifecycle.py` | 8965 | 兼容入口（exit code 0/6/8/9 是 llama 侧契约；阶段 G 原子写硬化 +2031 B，阶段 H 临时名序号修复 +658 B） |
| `selftest_strata_blocks.py` | 11648 | V1 回归资产：块折叠自检（部署布局下 23/23） |
| `selftest_strata_compact_sync.py` | 23725 | V1 回归资产：压缩同步自检（部署布局下 82/82） |
| `import_legacy_context.py` | 24801 | 旧状态文件**只读导入**为 V2 归档对象 |
| `stage_deploy_layout.py` | 12813 | 搭部署布局舞台（CI 用） |
| `check_frozen_surface.py` | 12071 | 冻结面哈希闸（ADR-011） |
| `compact_recall.py` | 13053 | 人工召回工具（**落在 `scripts/`，不在冻结面目录**；补齐 V1 docstring 宣称但从未交付的 `--grep/--block/--list/--to-file`） |
| `check_architecture.py` | 9385 | G1 架构闸（AST 导入图查环 / 分层依赖 / 目录齐备 / 入口唯一 / ADR 齐备） |
| `backup.ps1` / `upgrade.ps1` / `rollback.ps1` | 23941 / 32998 / 23233 | 运维脚本（阶段 G 交付）：备份+回读校验、升级+失败自动回滚、一键回滚 |
| `gen_lifecycle_matrix.py` | 2254 | 生成 `docs/lifecycle-matrix.md` |

`watchdog/tests/`（14 个测试文件，305 个用例，**[已验证]**）：

| 文件 | 用例数 | 文件 | 用例数 |
| --- | --- | --- | --- |
| `test_infrastructure.py` | 44 | `test_compatibility_intelligence.py` | 39 |
| `test_context_hook.py` | 31 | `test_compact_gate.py` | 26 |
| `test_atomic_write_concurrency.py` | 31 | | |
| `test_inference_lease.py` | 22 | `test_lifecycle.py` | 21 |
| `test_admin_api.py` | 16 | `test_gpu_coordinator.py` | 16 |
| `test_legacy_import.py` | 16 | `test_commands.py` | 15 |
| `test_data_plane.py` | 14 | `test_context_engine.py` | 12 |
| `test_plane_isolation.py` | 2 | | |

> 另有 2 个**非测试**辅助文件：`watchdog/tests/__init__.py`（包标记）与 `watchdog/tests/posix_sim_harness.py`（阶段 H 新增的**本机** POSIX 语义模拟器；无 WSL/docker 时用它验证 `watchdog_service` 在 POSIX 上可导入并跑通两个 strata selftest。**不被任何 CI job 调用**，权威仍是 GitHub Actions 的 ubuntu-latest 腿）。

---

## 3. 模块依赖图（单向依赖，无循环）

依赖边来自对 `watchdog/**/*.py` 的全量 import 扫描 **[已验证]**：

```
        ┌───────────────────────────────────────────────────────────────┐
        │  app.wiring            （唯一装配层：策略 + 引擎 + 钩子）        │
        │  └── context.{engine, hook, policy}                           │
        └───────────────────────────────────────────────────────────────┘
                                   ▲
        ┌──────────────────────────┴───────────────────────────┐
        │  adapters.strata.summarize ──> context.summarizer   │  平台差异只在适配层
        └──────────────────────────────────────────────────────┘

        ┌──────────────────────────────────────────────────────┐
        │  control.admin_api ──> control.commands             │  控制面
        └──────────────────────────────────────────────────────┘
        ┌──────────────────────────────────────────────────────┐
        │  proxy.data_plane ──> proxy.inference_lease         │  数据面
        └──────────────────────────────────────────────────────┘
        ┌──────────────────────────────────────────────────────┐
        │  lifecycle.manager ──> lifecycle.fsm                │  生命周期
        │  resources.gpu_coordinator ──> lifecycle.process     │  资源（取进程身份工具）
        └──────────────────────────────────────────────────────┘
        ┌──────────────────────────────────────────────────────┐
        │  intelligence.* ──> compatibility.legacy_paths      │  智能层（转发冻结面）
        │  compatibility.v1_config ──> infrastructure.config   │  兼容层
        │  compatibility.v1_state ──> control.commands        │  （domain_of）
        └──────────────────────────────────────────────────────┘
        ┌──────────────────────────────────────────────────────┐
        │  infrastructure.*   （无业务依赖：配置/持久化/事件日志/诊断/可观测）│
        └──────────────────────────────────────────────────────┘
```

### 3.1 Mermaid 依赖图（可渲染验证）

```mermaid
graph TD
  APP["app.wiring<br/>装配层"]
  AD["adapters.strata.summarize"]
  CTLA["control.admin_api"]
  CTL["control.commands"]
  DP["proxy.data_plane"]
  LEASE["proxy.inference_lease"]
  LCM["lifecycle.manager"]
  FSM["lifecycle.fsm"]
  PROC["lifecycle.process"]
  GPU["resources.gpu_coordinator"]
  INT["intelligence.*"]
  COMP["compatibility.*"]
  CFG["infrastructure.config"]
  INF["infrastructure.*"]
  CTX["context.*"]

  APP --> CTX
  AD --> CTX
  CTLA --> CTL
  DP --> LEASE
  LCM --> FSM
  GPU --> PROC
  INT --> COMP
  COMP --> CFG
  COMP --> CTL
```

### 3.2 无循环依赖的判定

- `context/` 内部是有向无环图：`engine → {wal, archive, manifest, blocks, summarizer, quality, recall, policy, token}`、`blocks → {summarizer, token}`、`summarizer → {quality, token}`、`quality → token`、`recall → archive`、`hook → engine`；无一条回边 **[已验证]**。
- `infrastructure/` 不 import 任何业务模块，是最底层 **[已验证]**。
- 唯一的「跨层」边是 `resources.gpu_coordinator → lifecycle.process`（取 `normalize_path` / `cmdline_digest` / `process_identity`）与 `compatibility.v1_state → control.commands`（取 `domain_of`）。这两条边**方向向下**，不产生环 **[已验证]**。
- `intelligence → compatibility` 单向；`compatibility` **不** import `intelligence`，故不构成环 **[已验证]**。
- `scripts/gen_lifecycle_matrix.py → watchdog.lifecycle.fsm`、`scripts/import_legacy_context.py → watchdog.context.archive` 是脚本入口对包的引用，不产生包内环 **[已验证]**。
- 结论：**无非法循环依赖**，满足门禁 G1 的退出标准「无非法循环依赖」 **[已验证]**（详见 [TESTING.zh.md](./TESTING.zh.md)）。

---

## 4. 模块职责边界表

边界原则来自规范 §2.3、§13、§14 与 ADR 强制约束 **[已验证（包 docstring 与代码一致）]**。

| 模块 | 职责 | 明确**不做**什么 | 规范依据 |
| --- | --- | --- | --- |
| `app/wiring.py` | 按配置构造 Context Engine + 数据面钩子，返回持有引擎/钩子/运行目录的 `ContextService` | 不做业务决策；上层模块不自己 import 具体实现 | §15「app/：bootstrap, application, dependency wiring」 |
| `control/admin_api.py` | 管理面 HTTP 服务（`/admin/v2`）：状态、健康、租约、配置、命令、对账 | 不执行推理代理逻辑；不持有推理路径状态 | §5.1、§12、ADR-002 |
| `control/commands.py` | 命令记录持久化、幂等、顺序、取消、超时判定、重启恢复 | 不执行命令本体（只排队与记账） | §5.2/§5.3、ADR-006 |
| `proxy/data_plane.py` | 推理请求接入、来源判定、租约登记、头过滤、SSE 逐块透传、上游转发 | **不执行任何管理命令**；不提供 `/admin*` 路由（命中即 404） | §2.2、§12、ADR-002/007 |
| `proxy/inference_lease.py` | 推理活动租约的唯一写入者：登记/心跳/释放/恢复/清理/卸载闸门 | 不做模型生命周期决策（只提供 `unload_gate` 供查询） | §9、ADR-001/007 |
| `lifecycle/fsm.py` | Server FSM + Model FSM 声明式转移契约（§7.3 七元组）与状态机引擎 | 不直接 spawn/kill 进程；表外转换一律拒绝 | §7、ADR-004 |
| `lifecycle/manager.py` | 生命周期服务门面：启动/停止/加载/卸载/就绪确认/健康聚合 | 不绕过 GPU 协调器；不由插件直接调用 | §2.3、§8 |
| `lifecycle/process.py` | Windows 进程身份核验、Job Object 归属、孤儿识别 | **禁止按进程名批量杀进程** | §8、ADR-005 |
| `resources/gpu_coordinator.py` | 机器级 GPU 资源组租约、fencing token、仲裁排队、准入与审计 | 不在协调器不可用时「故障放行」；不擅自释放仍在存活的进程租约 | §6、ADR-003 |
| `context/engine.py` | 八步压缩事务编排 + 原文召回 | **不拥有**护栏决策；不丢原文 | §10、ADR-008 |
| `context/hook.py` | 数据面请求钩子：规范化 → 压缩 → 召回 → 诊断响应头 | 压缩失败必须放行原请求（不得 500） | §10.3、§12 |
| `context/{wal,archive,manifest}.py` | WAL、不可变归档对象 + SHA256、Manifest 原子指针切换 | 归档校验通过前不得提交新 Manifest | §10.1/§10.2 |
| `intelligence/*` | 重复/思考淹没检测、目标锚定、思考参数适配、外置状态 | **不拥有压缩事务和会话版本真相** | §13、ADR-011 |
| `compatibility/*` | V1 兼容与投影：17 键心跳、request.json ↔ 命令记录、配置迁移、旧路径 facade | 不含业务逻辑；异常吞掉并原样放行，但**降级必须显式报告** | §13、ADR-011 |
| `infrastructure/*` | 配置解析/校验/不可变快照/原子落盘；原子写与容量保护；分级轮转事件日志；诊断上下文；指标登记 | 不含业务决策；**配置损坏不采用危险默认值** | §14 |
| `adapters/strata/*` | STRATA 平台差异（chat template、模型别名、端口、摘要调用口径） | 平台差异**只允许**出现在这一层 | §13 末条、ADR-012 |

---

## 5. 启动入口

| 项 | 内容 |
| --- | --- |
| **当前实际入口** | `watchdog/scripts/watchdog_service.py`（103858 B，2340 行）**[已验证]** |
| 入口关键常量 | `SKILL_DIR = Path(__file__).resolve().parents[1]`（:38）、`REQUEST_PATH = SKILL_DIR/"runtime"/"request.json"`（:40）、`HEARTBEAT_PATH = SKILL_DIR/"runtime"/"heartbeat.json"`（:41）**[已验证]** |
| `main()` 行为 | :2152 起；读 `CONFIG_PATH` 失败返回 1；`proxy.get("listen_host","0.0.0.0")` / `listen_port` 默认 11500；先 `reap_orphans(force=True)` + `fix_engine_paths()`；起 `watchdog_loop` 线程；再 `ThreadingHTTPServer((host,port), ProxyHandler)` + `serve_forever()` **[已验证]** |
| 进程退出 | 末尾 `if __name__ == "__main__": sys.exit(main())`（:2246）**[已验证]** |
| sys.path 注入点 | :860（同目录 `strata_tokenizer`）、:1500-1501 与 :1903-1904（`SKILL_DIR.parent/"_local_guardrails"` → `compact_blocks` / `compact_archive`）、:1689-1690（`guardrails`）、:1779-1780（`external_state`）**[已验证]** |
| 部署约束 | 计划任务实际执行的仍是 `scripts/watchdog_service.py`；A3 §1 末行要求「计划任务仍跑 `scripts/watchdog_service.py` 入口（shim 转发到 app），不动安装布局」 **[已验证（A3 文本）]** |
| **规划中的 V2.1 入口** | `app/bootstrap.py` + `app/application.py`（A3 §1：启动 = 孤儿识别归属 → 未完成事务 reconcile → 命令队列恢复 → 监听）**[未验证：尚未落地]** |
| 入口行为一致性（门禁 G1 退出标准） | 当前仓库只有 V1 单体入口，V2.1 装配链（`app/wiring.py` → DataPlane/AdminApi/Dispatcher）已在单元测试中被驱动，但**尚未由同一入口统一拉起** **[需实机]** |

---

## 6. 数据聚合与「单一写入者（single writer）」边界表

规范 §4 原文：「单一写入者」按**数据聚合边界**定义，不等于全机器只有一个 Supervisor。下表左两列是规范原表，右列是 V2.1 仓库里的落位 **[已验证]**。

| 数据聚合 | 权威写入者（规范） | 其他组件权限（规范） | V2.1 仓库落位 |
| --- | --- | --- | --- |
| STRATA 生命周期状态 | STRATA Supervisor | 插件/其他模块只读或提交命令 | `watchdog/lifecycle/fsm.py` + `manager.py`；插件只读或经 `/admin/v2/commands` 提交 |
| 其他模型生命周期状态 | 对应模型 Supervisor | 同上 | 各自守夜人；`peer_autostop` 按「可选能力、默认关闭」迁移（A3 §5） |
| 机器级 GPU 租约 | GPU Resource Coordinator | 守夜人申请/续租/释放，**不得自行改写租约** | `watchdog/resources/gpu_coordinator.py`；租约文件在 `runtime/gpu/lease-{group}.json` |
| 推理活动租约 | 对应 Proxy / Lease Manager | Lifecycle 只查询；不得直接篡改活动记录 | `watchdog/proxy/inference_lease.py`（唯一写入者）；租约文件在 `runtime/leases/{lease_id}.json`；`lifecycle` 只调 `unload_gate()` |
| 压缩事务与会话 Manifest | Context Transaction Manager | 其他模块通过接口请求读写 | `watchdog/context/{engine,wal,archive,manifest}.py`；目录 `runtime/context/{wal,archive,manifests}/` |
| 配置版本 | Config Manager | 业务模块只读**不可变**配置快照 | `watchdog/infrastructure/config.py`；`ConfigSnapshot` 为 frozen dataclass + 深冻结 MappingProxyType |
| DSH 展示状态 | 无权威写入权 | 插件只读，不拥有运行状态 | `index.js` 4 工具 + 1 命令只读；`compatibility/v1_state.py` 做 17 键心跳投影 |

配套规则：

- 状态快照必须含 `schema_version`、`revision`、`writer_instance_id`、`updated_at`；**过期快照不得显示为健康**（规范 §4）**[已验证：命令记录、租约、配置快照均含这四字段]**。
- JSON 快照可保留用于兼容与诊断，但**不得作为多方双向实时通信机制**（规范 §4）**[已验证：唯一双向通道是命令目录队列]**。
- 命令持久化格式：`runtime/commands/{sequence:08d}-{request_id}.json`，单命令单文件、目录即队列，临时文件 + `os.replace` 原子落地（ADR-006）**[已验证]**。

---

## 7. 双平面隔离

### 7.1 隔离图

```
        ┌──────────── DSH Plugin / Management Client ────────────┐
        │  index.js: 4 工具 + 1 命令（只读 + 提交命令）            │
        └───────────────┬───────────────────────┬────────────────┘
                        │ ①                    │ ②
        ┌───────────────▼──────────────┐  ┌─────▼─────────────────────────┐
        │ CONTROL PLANE               │  │ DATA PLANE                    │
        │ control/admin_api.py        │  │ proxy/data_plane.py           │
        │ 监听 127.0.0.1:11502        │  │ 监听 127.0.0.1:11500          │
        │ · Bearer 常量时间比较        │  │ · 无管理面路由（/admin* → 404）│
        │ · 回环来源门禁               │  │ · 请求体上限 16 MiB           │
        │ · 请求体上限 1 MiB           │  │ · 上游超时 3600 s             │
        │ · 全量操作审计               │  │ · SSE 逐块透传（read1 16384） │
        │ control/commands.py         │  │ proxy/inference_lease.py      │
        │  持久化队列 / 幂等 / 顺序    │  │  租约登记 / 心跳 / 释放 / 闸门 │
        └───────────────┬──────────────┘  └─────┬─────────────────────────┘
                        │ validated internal     │
                        │ events（进程内受控接口）│
                        ▼                        ▼
        ┌──────────────────────────────────────────────────────────┐
        │  共享业务模块：lifecycle / resources / context /         │
        │  intelligence / infrastructure                            │
        │  （数据面通过模块函数 + 不可变快照读取健康/租约状态，       │
        │    禁止同步调用管理 API —— 推理路径零管理耦合，ADR-002）   │
        └──────────────────────────────────────────────────────────┘
```

### 7.2 隔离的具体证据

| 隔离维度 | 控制面 | 数据面 | 证据 |
| --- | --- | --- | --- |
| 监听地址/端口 | `127.0.0.1:11502`（`AdminConfig.listen_host/listen_port` 默认值） | `127.0.0.1:11500`（`DataPlaneConfig` 默认值） | **[已验证]** |
| 路由 | 前缀必须是 `/admin/v2` 或 `/admin/v2/`，否则 404 | 路径以 `/admin` 开头一律 404 `no such endpoint`（`metrics.admin_rejected` 计数） | **[已验证]** |
| 认证 | `Authorization: Bearer <token>`，`hmac.compare_digest` | 无管理令牌；来源由 `X-Watchdog-Source` / 路径 / 方法判定 | **[已验证]** |
| 来源限制 | 非回环来源 → 403 `management API accepts loopback sources only` | 不限制来源（V1 兼容面），但默认仅绑回环 | **[已验证]** |
| 请求体上限 | `max_body_bytes = 1024*1024`（1 MiB） | `max_request_bytes = 16*1024*1024`（16 MiB） | **[已验证]** |
| Windows 独占绑定 | `SO_EXCLUSIVEADDRUSE` | `SO_EXCLUSIVEADDRUSE` | **[已验证]** |
| 错误体 | `{"schema_version":2,"error":{"code","message","request_id"}}` | `{"error":{"code","message","request_id"}}` | **[已验证]** |
| 平面隔离测试 | `watchdog/tests/test_plane_isolation.py`（2 个用例）同时启两面并断言互不串扰 | 同左 | **[已验证]** |

**结论**：管理故障不会无故阻塞已有推理流（ADR-002 退出标准）**[已验证（单测层面）]**；真实部署下的隔离行为 **[需实机]**。

---

## 8. ADR 索引（12 份，全 Accepted）

| ADR | 一句话摘要 | 强制约束（落在代码里的地方） |
| --- | --- | --- |
| [ADR-001 数据所有权](./adr/001-data-ownership.md) | 按数据聚合边界实施**逻辑单一写入者**，不是全机器一个 Supervisor。 | 见 §6 所有权表；租约/命令/压缩事务各有唯一写入模块 |
| [ADR-002 控制面与数据面分离](./adr/002-control-data-plane.md) | 进程内双平面双监听，HTTP-over-loopback 先行，Named Pipe 留作阶段 G 实测项。 | `admin_api.py` 11502 + `data_plane.py` 11500；Bearer 常量时间比较；1 MiB 体限；全量审计 |
| [ADR-003 GPU 协调](./adr/003-gpu-coordination.md) | 单协调域 `gpu-group-0` + 文件态租约 + 单调 fencing token。 | `gpu_coordinator.py`：`fence.ctr` 授予即 +1 永不复用；过期须 PID+创建时间双核验否则 QUARANTINE；重启须重新申请；协调器不可用禁止新启动 |
| [ADR-004 双生命周期状态机](./adr/004-dual-lifecycle-fsm.md) | Server FSM 与 Model FSM 正交建模，`status.resident == true` 是驻留唯一成功证据。 | `lifecycle/fsm.py` 两张转移表 + `Contract` 七元组；`docs/lifecycle-matrix.md` 自动生成 |
| [ADR-005 Windows 进程与 Job Object](./adr/005-windows-process-job.md) | 用 ctypes Job Object 管理进程树，进程身份四元组核验，禁按名广杀。 | `lifecycle/process.py`；不设 KILL_ON_JOB_CLOSE；Job 名 `Global\DSH-StrataWatchdog-{instance_guid}` + `runtime/adopt.json` |
| [ADR-006 命令协议](./adr/006-command-protocol.md) | 持久化命令记录 + 幂等 + 顺序 + 取消三态，**超时不等于底层停止**。 | `control/commands.py`：单命令单文件、60 s 幂等窗口、`queue_max_pending=32`、终态不可倒退 |
| [ADR-007 推理租约](./adr/007-inference-lease.md) | 推理活动租约 + 崩溃恢复核查，活动推理期间禁止空闲卸载。 | `proxy/inference_lease.py`：双上限 300 s/3600 s、落盘 `runtime/leases/`、重启宽限 600 s、probe/health 单独计量 |
| [ADR-008 压缩事务](./adr/008-context-wal-manifest.md) | WAL + 不可变归档 + 原子 Manifest 指针，归档校验通过前不得切换会话版本。 | `context/{wal,archive,manifest,engine}.py`；状态 PREPARING→ARCHIVED→SUMMARY_READY→COMMITTED |
| [ADR-009 健康探测](./adr/009-health-probes.md) | 分层、限频、非干扰式探测，探测不得维持模型活跃。 | 六层探测表（Supervisor/Server/Residency/Readiness/Proxy/…），Ready 探针限频 ≥60 s |
| [ADR-010 安全与运维](./adr/010-security-operations.md) | 最小权限、脱敏、容量保护、备份；默认回环监听。 | `listen_host` 默认 127.0.0.1；`runtime/admin.token` 64 hex；日志轮转 10 MiB×5；`disk_reserve_mib` 1024 时容量保护顺序 |
| [ADR-011 兼容与迁移](./adr/011-compatibility-migration.md) | V1 迁移、旧路径 facade、回归对象重定义；冻结面一个字节都不许改。 | `compatibility/` 三子包；`frozen_hashes.json` 四文件哈希闸；未知字段保留并报告 |
| [ADR-012 轻量部署](./adr/012-lightweight-deployment.md) | 模块化单体、默认单机；持久化只靠文件；不注册 SCM 服务。 | 仅标准库（无 pywin32 / requests）；单 `pythonw` 进程；目录以 A3 为准，单文件 <~400 行为拆分歧义线 |

---

## 9. 未解决问题 / 待实机验证项

**未解决问题**

1. `app/bootstrap.py` / `app/application.py` 尚未落地，「唯一入口统一拉起控制面 + 数据面 + 协调器 + 上下文引擎」仍缺环 **[未验证]**。
2. `watchdog_service.py` 仍是 2340 行 V1 单体，与 §15 目标结构并存，迁移期存在双份实现的一致性风险（ADR-011 冻结面不允许改动，须靠 facade 收敛）**[需实机]**。
3. `resources/gpu_coordinator.cross_session_topology = "NOT_SUPPORTED_UNTESTED"`：跨 Windows 账户/会话的共享协调域拓扑**未实测**（本机守夜人跑在用户交互会话）**[需实机]**。
4. 门禁 G6「不出现双重授权」只在单元测试层面验证过，多守夜人真实互斥未实测 **[需实机]**。
5. `docs/adr/011` 正文把兼容配置子模块写作 `config_compat.py`，实际文件是 `compatibility/v1_config.py`；文档与代码命名不一致，需在后续 ADR 修订中统一 **[未验证：未查 ADR 修订流程是否已登记]**。

**待实机验证项**

1. 计划任务重启 / 注销重登后，入口行为一致（门禁 G1 退出标准）**[需实机]**。
2. 控制面不可用时，已有 SSE 推理流是否真不受影响（真实 11502 停服 + 11500 长流）**[需实机]**。
3. Job Object 跨守夜人重启的归属恢复（`runtime/adopt.json` + `OpenJobObjectW`）**[需实机]**。
4. 真实 GPU（RTX 3080）下的准入判定与 `peak_reserve_mib` 保守拒绝路径 **[需实机]**。
5. `docs/lifecycle-matrix.md` 与真实状态机在实机路径（`LOADING → RESIDENT`）上的一致性复核 **[需实机]**。
