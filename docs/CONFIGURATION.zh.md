# CONFIGURATION — STRATA 守夜人 V2.1 配置 Schema

> 本文档对应规范 §14（配置、持久化、日志与容量保护）与 §19（V1 迁移、升级和回滚）。
> 覆盖范围：`watchdog/config.example.json` 逐键说明、配置版本与摘要、V1→V2 迁移规则、「配置损坏不采用默认值」的三条防线、原子落盘语义。
> 读者：部署与运维人员、配置变更评审人、V2.1 实施者。
> 实现文件：`watchdog/infrastructure/config.py`（575 行）、`watchdog/compatibility/v1_config.py`（398 行）、`watchdog/context/policy.py`（策略默认值）。
> 证据标注：**[已验证]** = 逐字核对源码；**[未验证]** = 依据规范/文档推断；**[需实机]** = 必须真实环境验证。
> 相关文档：[架构](./ARCHITECTURE.zh.md)、[接口契约](./API.zh.md)、[迁移方案](./MIGRATION.zh.md)、[测试与门禁](./TESTING.zh.md)、[运维脚本](./design/operations-scripts.md)、[A3 迁移映射](./audit/A3-migration-map.md)。

---

## 1. 配置总览

| 项 | 值 |
| --- | --- |
| 配置文件位置 | 部署位 `<技能目录>/config.json`（由 `watchdog/config.example.json` 复制并替换 `{{...}}` 占位符）**[已验证]** |
| 模板文件 | `watchdog/config.example.json`（129 行）**[已验证]** |
| 当前 Schema 版本 | `SCHEMA_VERSION = 2`（`watchdog/infrastructure/config.py:52`）**[已验证]** |
| 读取入口 | `load_config(path) -> ConfigSnapshot` **[已验证]** |
| 校验入口 | `validate_config(raw) -> (errors, warnings)`（**只读，不修改入参**）**[已验证]** |
| 写入入口 | `save_config_atomic(path, config, *, fsync=True, validate=True) -> str`（返回 digest）；`save_config_atomic_report(...) -> Dict`（含降级信息）**[已验证]** |
| 迁移入口 | `migrate_v1_config(raw) -> (migrated, changes, unknown_fields)` **[已验证]** |
| 内容摘要 | `canonical_digest(raw)` = SHA256 **前 16 位**，与文件排版无关 **[已验证]** |

### 1.1 已知结构表（`_KNOWN_SCHEMA`，`config.py:147-183`）

「未知字段」的判定就是「不在这张表里的键」。路径以点分形式给出，支持 `*` 通配（`models` 下的动态模型键、`env` 下的任意环境变量名）**[已验证]**。

| 顶层键 | 子结构 |
| --- | --- |
| `$comment` | 自由文本（模板里是安装说明） |
| `schema_version` | 整数 |
| `models` | `default`（模型键名）+ `*`（模型条目，见 §3.1） |
| `server` | `python` / `engine` / `engine_image` / `entry` / `cwd` / `config` / `host` / `port` / `ctx_size` |
| `proxy` | 见 §3.2（含 `auto_compact` / `guardrails` / `external_state`） |
| `lifecycle` | `auto_unload_on_idle` / `idle_timeout_sec` / `service_loop_sec` / `startup_timeout_sec` / `cpu_activity_delta_sec` / `engine_image` / `engine_exit_timeout_sec` / `ready_path` |
| `peer_autostop` | `enabled` / `peer_name` / `peer_dir` / `peer_script` / `peer_internal_port` / `timeout_sec` / `$note` |

---

## 2. 顶层与 `lifecycle`

| 键 | 类型 | 模板默认 | 取值范围 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- | --- |
| `$comment` | str | 安装说明文本 | 任意 | 仅注释，不参与逻辑 | 无 |
| `schema_version` | int | **模板中没有** | 整数；`>2` 为 error，`<2` 为 warning，缺失为 warning | 配置结构版本 | `>2` → `ConfigError`（未来版本不得静默采用）；缺失 → warning，按 V1 兼容读 |
| `models` | object | 见 §3.1 | 必须为对象 | 模型表 | 缺失或非对象 → error `缺少 models 节点或 models 不是对象` |
| `models.default` | str | `{{DEFAULT_MODEL_KEY}}` | 必须是非空字符串且**指向存在的模型键** | 默认模型 | 缺失/非字符串 → error `models.default 缺失或不是字符串（没有默认模型）`；指向不存在键 → error `models.default=%s 指向的模型键不存在` |
| `server` | object | 见 §3.3 | 对象 | STRATA 服务端启动参数 | 非对象 → error `server 不是对象`（当前 `validate_config` 未对 `server` 做专门校验，仅在未知字段扫描中体现）**[已验证：`_KNOWN_SCHEMA` 含 server，但 `validate_config` 未加 server 专属规则]** |
| `proxy` | object | 见 §3.2 | 对象 | 数据面代理与压缩/护栏/外置状态 | 缺失 → warning `缺少 proxy 节点`；非对象 → error `proxy 不是对象` |
| `lifecycle` | object | 见 §2.1 | 对象 | 生命周期节律 | 非对象 → 未被 `validate_config` 专门拦截（列入未知字段扫描范围）**[已验证]** |
| `peer_autostop` | object | 见 §2.2 | 对象 | 与另一守夜人的单卡互斥 | 非对象 → 未被专门拦截 **[已验证]** |

### 2.1 `lifecycle` 逐键

| 键 | 类型 | 模板默认 | 取值范围 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- | --- |
| `auto_unload_on_idle` | bool | `true` | 布尔 | 空闲后自动卸载模型 | `false` 会被 `v1_config.DANGEROUS_RULES` 判为「行为变更」级危险默认 **[已验证]** |
| `idle_timeout_sec` | int | `300` | 正整数（秒） | 空闲判定阈值（秒） | 非正数会导致永不正常卸载 **[未验证：无专门校验]** |
| `service_loop_sec` | int | `3` | 正整数（秒） | 守夜人主循环周期；健康探测 Supervisor 层判 DEAD 的基准是 `>3×service_loop`（默认 9 s，ADR-009） | 过大将拖慢故障发现 **[需实机]** |
| `startup_timeout_sec` | int | `420` | 正整数（秒） | 服务端启动超时（秒） | A3 §4 R6 记录 V1 存在硬索引 KeyError 风险；V2.1 已改为显式状态机 **[需实机]** |
| `cpu_activity_delta_sec` | float | `0.05` | 非负浮点（秒） | CPU 活跃度采样窗口 | 过大将误判空闲触发卸载 **[需实机]** |
| `engine_image` | str | `"strata.exe"` | 引擎可执行文件名 | 引擎镜像名 | 路径不存在 → 启动失败 **[需实机]** |
| `engine_exit_timeout_sec` | int | `90` | 正整数（秒） | 引擎退出等待上限 | 超时后走停止完成五查的剩余判定 **[需实机]** |
| `ready_path` | str | `"/v1/models"` | HTTP 路径 | 就绪探测路径 | 路径错误 → 永远不就绪 **[需实机]** |

### 2.2 `peer_autostop` 逐键

| 键 | 类型 | 模板默认 | 取值范围 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- | --- |
| `enabled` | bool | `true` | 布尔 | 是否启用跨守夜人互斥 | **A3 §5 已定为「可选能力、默认关闭」迁移**；模板仍为 `true`，迁移时需显式关闭 **[已验证（A3 文本）]** |
| `peer_name` | str | `"llama"` | 字符串 | 对端守夜人名字 | 无 |
| `peer_dir` | str | `{{PEER_SKILL_DIR}}` | 目录路径 | 对端技能目录 | **当前模板指向的 llama 目录在本机已不存在**（A2 §4、§6）；对端不可用时互斥判定恒为「对面没在跑」**[已验证]** |
| `peer_script` | str | `"scripts/llama_lifecycle.py"` | 脚本相对路径 | 调用对端的生命周期脚本 | 脚本缺失 → 互斥动作失败 **[需实机]** |
| `peer_internal_port` | int | `18081` | 端口 | 对端内部端口 | 端口冲突 → 互斥探测误判 **[需实机]** |
| `timeout_sec` | int | `150` | 正整数（秒） | 互斥动作超时 | 超时未确认 → 状态不确定 **[需实机]** |
| `$note` | str | 说明文本 | 任意 | 注释 | 无 |

---

## 3. `models` / `server` / `proxy`

### 3.1 模型条目（`models.<key>`，`_MODEL_ENTRY_SCHEMA`，`config.py:61-74`）

| 键 | 类型 | 模板默认 | 取值范围 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- | --- |
| `alias` | str | `{{DEFAULT_MODEL_ALIAS}}` | 字符串 | 展示别名 | 无 |
| `model_id` | str | `{{DEFAULT_MODEL_KEY}}` | 字符串 | 模型主 id | 与 `status.resident` 身份比对相关；不符 → 报 UNKNOWN/DEGRADED（§7.2） |
| `engine` | str | `"strata"` | 字符串 | 引擎类型 | 未知引擎 → 无法启动 **[需实机]** |
| `engine_image` | str | `"strata.exe"` | 字符串 | 引擎可执行文件 | 不存在 → 启动失败 |
| `entry` | str | `{{SERVER_PY}}` | 脚本路径 | 服务端入口脚本 | 不存在 → 启动失败 |
| `cwd` | str | `{{SERVER_CWD}}` | 目录 | 工作目录 | 路径含空格/非 ASCII 需实机验证（§17.2）**[需实机]** |
| `config` | str | `{{MODEL_CONFIG}}` | 文件路径 | 引擎配置 | 缺失 → 引擎自检失败 **[需实机]** |
| `env` | object | `STRATA_DATA_DIR` / `STRATA_COMPONENTS_DIR` / `STRATA_HOME` / `PYTHONUTF8="1"` | 任意键值 | 环境变量（`"*"` 通配） | `PYTHONUTF8` 缺失 → Windows 下中文日志乱码 **[已验证：模板固定写入]** |
| `ctx_size` | int | `131072` | **正整数**（缺失 → warning；非正整数 → error） | 上下文窗口 | 缺失 → warning `models.%s 缺少 ctx_size`；非正整数 → error `models.%s.ctx_size 必须是正整数（实际 %r）`。策略默认回落 `131072`（`watchdog/app/wiring.py` 的 `DEFAULT_CTX_SIZE`）**[已验证]** |
| `tokenizer_dir` | str | `{{TOKENIZER_DIR}}` | 目录 | 分词器目录 | 缺失 → token 估算回落粗估 **[需实机]** |
| `prompt_overhead_tokens` | int | `64` | 非负整数 | 提示词开销补偿 | 过大 → 提前触发压缩 **[未验证：无专门校验]** |
| `vision_max_tokens` | int | `300` | 非负整数 | 图像 token 上限 | — |

### 3.2 `proxy` 逐键（`_PROXY_SCHEMA`，`config.py:134-145`）

| 键 | 类型 | 模板默认 | 取值范围 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- | --- |
| `enabled` | bool | `true` | 布尔 | 代理总开关 | `false` → 无推理入口；`v1_config.DANGEROUS_RULES` 列为危险默认 **[已验证]** |
| `listen_host` | str | **`"0.0.0.0"`** | 主机名/IP | 代理监听地址 | **`0.0.0.0` / `::` → warning `proxy.listen_host=%s 对外暴露（不自动改写，请显式确认）`**；**只告警，绝不改写**（§14：配置损坏不得静默改变网络暴露面）。V2.1 新默认应收回 `127.0.0.1`（ADR-010）**[已验证：告警逻辑；新默认值未落地]** |
| `listen_port` | int | `11500` | 端口 | 代理监听端口 | 占用 → 启动失败（§17.5 端口占用场景）**[需实机]** |
| `relay_timeout_sec` | int | `3600` | 正整数（秒） | 上游转发超时 | 过小 → 长 SSE 断流 **[需实机]** |
| `hotload_on_paths` | list[str] | 6 条：`/v1/chat/completions`、`/v1/completions`、`/v1/responses`、`/v1/messages`、`/chat/completions`、`/completion` | 路径列表 | 命中即触发模型热加载 | 漏配 `/v1/responses` → Codex 请求不触发热加载、且裁剪路径无从执行（A2 §1.3 记录的「代码与配置是一个功能的两半」）**[已验证]** |
| `wake_on_models_probe` | bool | `true` | 布尔 | 收到 `/v1/models` 探针即唤醒 | `false` → 探针不再唤醒模型 **[需实机]** |
| `codex_trim_app_tools` | object | `{enabled: true, prefixes: ["mcp__codex_apps__"]}` | 对象 | Codex Apps 工具裁剪 | 不裁 → 单请求工具 schema 可达 ~428 KB ≈ 11 万 token，直接撑爆 131072 窗口（A2 §1 变更② 实测）**[已验证]** |
| `codex_trim_app_tools.enabled` | bool | `true` | 布尔 | 是否启用裁剪 | — |
| `codex_trim_app_tools.prefixes` | list[str] | `["mcp__codex_apps__"]` | 前缀列表 | 按 name 前缀裁掉工具 | 前缀过多 → 误裁本地要用的工具 **[需实机]** |
| `proxy.auto_compact` | object | 见 §4 | 对象 | 自动压缩策略 | 缺失 → warning `缺少 proxy.auto_compact`；非对象 → error `proxy.auto_compact 不是对象` |
| `proxy.guardrails` | object | 见 §5 | 对象 | 护栏策略 | 非对象未专门拦截 **[已验证]** |
| `proxy.external_state` | object | 见 §5 | 对象 | 外置任务状态 | 非对象未专门拦截 **[已验证]** |

### 3.3 `server` 逐键

| 键 | 类型 | 模板默认 | 取值范围 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- | --- |
| `python` | str | `{{PYTHON_EXE}}` | 解释器路径 | STRATA 自带 Python | 路径不存在 → 启动失败（A2 §6：现为 `F:\StrataData\components\control\0.1.75.2\python\python.exe`）**[需实机]** |
| `engine` | str | `"strata"` | 字符串 | 引擎类型 | — |
| `engine_image` | str | `"strata.exe"` | 字符串 | 引擎可执行文件 | 不存在 → 启动失败 |
| `entry` | str | `{{SERVER_PY}}` | 脚本路径 | `serve/server.py` 入口 | 不存在 → 启动失败（A2 §6：现为 `F:\StrataData\components\control\0.1.75.2\serve\server.py`）**[需实机]** |
| `cwd` | str | `{{SERVER_CWD}}` | 目录 | 工作目录 | — |
| `config` | str | `{{MODEL_CONFIG}}` | 文件路径 | 引擎配置 | — |
| `host` | str | `"127.0.0.1"` | 主机 | 服务端监听地址 | 改为 `0.0.0.0` 会把管理/推理面暴露到局域网 **[需实机]** |
| `port` | int | `11501` | 端口 | 服务端监听端口 | 占用 → 启动失败 **[需实机]** |
| `ctx_size` | int | `131072` | 正整数 | 服务端上下文上限 | 与 `models.<key>.ctx_size` 不一致 → 压缩触发线偏差 **[未验证：无校验]** |

---

## 4. `proxy.auto_compact` 逐键（`_AUTO_COMPACT_SCHEMA`，`config.py:76-102`）

策略层的默认值来自 `watchdog/context/policy.py` 的 `CompactPolicy` **[已验证]**。

| 键 | 类型 | 模板默认 | 策略默认 | 取值范围 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- | --- | --- |
| `enabled` | bool | `true` | `False` | 布尔 | 是否启用自动压缩 | `false` → 不压缩；`v1_config.DANGEROUS_RULES` 列为危险默认 **[已验证]** |
| `trigger_ratio` | float | `0.9` | `0.90` | **0.1 ~ 0.99**（越界为 error） | 触发线 = 预算 × 比例 | **越界 → error `proxy.auto_compact.trigger_ratio=%r 越界（允许范围 0.1~0.99）`；缺失 → warning；非数字 → error**。`policy.from_config` 对越界值回落 `0.90` **[已验证]**。**实测教训**：降到 `0.25` 会让压缩耗时 540.5 s、两次 180 s 摘要超时退化成硬截断、主请求 900 s 失败（`policy.py` docstring 记录）**[已验证（代码注释）]** |
| `reserve_for_reply` | int | `2048` | `2048` | 正整数 | 为回复预留的 token | 过小 → 回复被截 **[未验证]** |
| `keep_recent_messages` | int | `4` | `4` | 非负整数 | 保留最近几条原消息 | 过小 → 丢近期上下文 **[未验证]** |
| `block_min_tokens` | int | `1500` | — | 正整数 | 折叠块最小 token | — |
| `summary_max_tokens` | int | `1024` | `1024` | 正整数 | 摘要最大 token | 过大 → 摘要本身占窗口 **[未验证]** |
| `summary_timeout_sec` | int | `180` | `180.0` | 正整数（秒） | 单次摘要超时 | 超时 → 走确定性骨架兜底 **[已验证（§10.3）]** |
| `summary_gate_enabled` | bool | `true` | — | 布尔 | 摘要质量门禁 | `false` → 低质量摘要可直接提交；`DANGEROUS_RULES` 列为危险默认 **[已验证]** |
| `gate_extractive_max_chars` | int | `4000` | — | 正整数 | 抽取式门禁字符上限 | — |
| `block_distill_enabled` | bool | `true` | — | 布尔 | 块蒸馏 | `false` → `DANGEROUS_RULES` 列为危险默认 **[已验证]** |
| `block_summary_cap_ratio` | float | `0.15` | — | 0~1 | 蒸馏摘要占比上限 | — |
| `summary_input_max_tokens` | int | `60000` | `60000` | 正整数 | 摘要输入上限 | 过大 → 摘要阶段本身超窗 **[未验证]** |
| `cache_summaries` | bool | `true` | `True` | 布尔 | 摘要缓存 | `false` → 重复摘要耗时激增；`DANGEROUS_RULES` 列为危险默认 **[已验证]** |
| `max_rounds` | int | `3` | `3` | 正整数 | 递进摘要轮数上限 | — |
| **`strict_quality`** | bool | **模板没有** | `True` | 布尔 | **V2 新键**：质量门禁严格模式 | `false` → 质量门禁放宽；`DANGEROUS_RULES` 列为危险默认 **[已验证]** |
| **`fsync_mode`** | str | **模板没有** | `"strict"` | `"strict"` / `"fast"` | **V2 新键**：压缩事务持久化强度 | `"fast"` → 持久化强度下降；`DANGEROUS_RULES` 列为危险默认；`policy.from_config` 对非法值回落 `"strict"` **[已验证]** |
| `huge_message` | object | 见 §4.1 | — | 对象 | 巨型消息处理 | 非对象未专门拦截 **[已验证]** |

### 4.1 `proxy.auto_compact.huge_message` 逐键

| 键 | 类型 | 模板默认 | 策略默认 | 取值范围 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- | --- | --- |
| `enabled` | bool | `true` | `True` | 布尔 | 启用巨型消息分块 | `false` → 单条超大消息可能直接撑爆请求 **[未验证]** |
| `min_tokens` | int | `8000` | `8000` | 正整数 | 触发分块的阈值 | — |
| `chunk_tokens` | int | `6000` | `6000` | 正整数 | 每块 token | — |
| `chunk_summary_tokens` | int | `384` | `384` | 正整数 | 每块摘要 token | — |
| `max_chunks` | int | `30` | `30` | 正整数 | 最多分块数 | 超限 → 剩余内容截断 **[未验证]** |
| `budget_sec` | int | `300` | `300.0` | 正整数（秒） | 巨型消息处理总预算 | 超时 → 提前放弃压缩 **[未验证]** |
| `touch_system_only_if_needed` | bool | `true` | `True` | 布尔 | 只在必要时才动 system 段 | — |

---

## 5. `proxy.guardrails` 与 `proxy.external_state`

### 5.1 `proxy.guardrails`（`_GUARDRAILS_SCHEMA`，`config.py:104-111`）

| 键 | 类型 | 模板默认 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- |
| `enabled` | bool | `true` | 护栏总开关 | `false` → 重复/循环/目标偏离不再检测 **[需实机]** |
| `detect_repeat` | bool | `true` | 重复工具调用 / 重复回答检测 | `false` → 循环不打断 **[需实机]** |
| `detect_reasoning_flood` | bool | `true` | Reasoning Flood 检测 | `false` → 思考淹没不降级 **[需实机]** |
| `reinject_goal` | bool | `true` | 目标重注入 | `false` → 长会话可能丢最初任务目标 **[需实机]** |
| `think_off_on_hit` | bool | `true` | 命中时关闭思考 | `false` → 思考参数不适配本地模型 **[需实机]** |
| `sticky_think_off_turns` | int | `3` | 关思考的粘性轮数 | — |

### 5.2 `proxy.external_state`（`_EXTERNAL_STATE_SCHEMA`，`config.py:113-132`）

| 键 | 类型 | 模板默认 | 语义 | 失败后果 |
| --- | --- | --- | --- | --- |
| `enabled` | bool | `true` | 外置状态总开关 | `false` → 长任务状态不再维护 **[需实机]** |
| `state_dir` | str | `{{SKILL_DIR}}/_STATE` | 状态目录 | 指向不存在目录 → 外置状态不落盘 **[需实机]** |
| `inject_contract` | bool | `true` | 注入任务契约 | `false` → 约束丢失 **[需实机]** |
| `inject_progress` | bool | `true` | 注入进度 | — |
| `inject_summary` | bool | `true` | 注入摘要 | — |
| `record_turns` | bool | `true` | 记录轮次 | `false` → 无历史状态可召回 **[需实机]** |
| `auto_maintain` | bool | `true` | 自动维护契约与摘要 | — |
| `auto_contract_min_chars` | int | `30` | 自动契约最小字符数 | — |
| `auto_summary_items` | int | `6` | 自动摘要条目数 | — |
| `split_head_state` | bool | `true` | 拆分头部状态 | — |
| `loop_break` | object | 见 §5.3 | 循环打断 | — |
| `loop_break.enabled` | bool | `true` | 启用循环打断 | `false` → 相似回答死循环 **[需实机]** |
| `loop_break.similarity` | float | `0.85` | 相似度阈值 | 过高 → 打不断 **[未验证]** |
| `loop_break.min_chars` | int | `80` | 参与比较的最小字符数 | — |
| `loop_break.adjacent` | bool | `true` | 只比相邻轮次 | — |
| `loop_break.reinject_contract` | bool | `true` | 打断时重注入契约 | — |
| `loop_break.think_off_on_break` | bool | `true` | 打断时关思考 | — |

---

## 6. 配置版本与摘要

### 6.1 版本判定

| 情形 | `validate_config` 结论 | 后果 |
| --- | --- | --- |
| `schema_version` 缺失 | **warning**：`缺少 schema_version（按 V1 配置兼容读取，建议执行 migrate_v1_config）` | `load_config` 成功后快照的 `schema_version` 记为 `1` **[已验证]** |
| `schema_version` 非整数（含 `bool`） | **error**：`schema_version 必须是整数（实际 %r）` | `load_config` 抛 `ConfigError` |
| `schema_version < 2` | **warning**：`schema_version=%d 低于当前版本 %d（建议执行 migrate_v1_config）` | 可加载 |
| `schema_version == 2` | 通过 | 正常 |
| `schema_version > 2` | **error**：`schema_version=%d 高于当前支持的 %d（未来版本不得静默采用）` | `load_config` 抛 `ConfigError` |

**[已验证]**（`config.py:330-342`）。

### 6.2 内容摘要 `canonical_digest`

```python
payload = json.dumps(_thaw(raw), sort_keys=True, ensure_ascii=False,
                     separators=(",", ":")).encode("utf-8")
return hashlib.sha256(payload).hexdigest()[:16]
```

- 键排序、无多余空白、UTF-8 编码 → **与文件排版无关**，跨模块可用同一摘要关联同一份配置内容 **[已验证]**。
- 长度 **16 位十六进制**（SHA256 的前 64 位十六进制字符）**[已验证]**。
- 接受 `MappingProxyType` 与普通 dict alike（内部先 `_thaw`）**[已验证]**。
- `ConfigSnapshot.digest` 在 `load_config` 时计算并冻结；`save_config_atomic_report` 返回的 `digest` 同口径 **[已验证]**。
- `ConfigSnapshot.__hash__ = hash((schema_version, source_path, digest))` **[已验证]**。

---

## 7. 「配置损坏不采用默认值」的三条防线

规范 §14 原文：**配置损坏不得静默采用会扩大网络暴露或破坏数据的危险默认值**。
实现口径：`ConfigError` 的 docstring 明确「本异常**绝不携带兜底默认值** —— 损坏配置只能让人看见错误，不能悄悄继续」**[已验证]**。

### 7.1 `load_config` 三条防线

| 防线 | 触发条件 | 异常与消息 |
| --- | --- | --- |
| ① 不可读 / 非 UTF-8 | `open(target, "rb")` 抛 `OSError` | `ConfigError("配置文件不可读：%s（%s）")`，`errors=[str(exc)]` |
| | `data.decode("utf-8-sig")` 抛 `UnicodeDecodeError` | `ConfigError("配置文件不是 UTF-8 编码：%s（%s）")`，`errors=["not_utf8: ..."]` |
| ② JSON 解析失败 | `json.loads(text)` 抛 `ValueError` | `ConfigError("配置 JSON 解析失败：%s（%s）；不采用任何默认值")`，`errors=["json_decode: ..."]` |
| ③ 校验有 error | `validate_config(raw)` 返回非空 `errors` | `ConfigError("配置校验未通过：%s（%d 项错误）")`，`errors` 为全部错误项 |

补充：JSON 根不是对象 → `ConfigError("配置根不是 JSON 对象：%s")`，`errors=["root_not_object: ..."]` **[已验证]**。

> 注：`decode("utf-8-sig")` **容忍 BOM**——UTF-8 with BOM 可正常读取；但 UTF-16 等其它编码直接判为「不是 UTF-8 编码」**[已验证]**。

### 7.2 error 与 warning 的完整清单（`validate_config`，`config.py:311-401`）

**error（任一即拒绝加载）**

| 条件 | 消息 |
| --- | --- |
| 根不是 Mapping | `配置根不是 JSON 对象（实际 %s）` |
| `schema_version` 非整数 | `schema_version 必须是整数（实际 %r）` |
| `schema_version > 2` | `schema_version=%d 高于当前支持的 %d（未来版本不得静默采用）` |
| `models` 缺失或非对象 | `缺少 models 节点或 models 不是对象` |
| `models.default` 缺失或非字符串 | `models.default 缺失或不是字符串（没有默认模型）` |
| `models.default` 指向不存在的键 | `models.default=%s 指向的模型键不存在` |
| `models.<key>` 非对象 | `models.%s 不是对象` |
| `models.<key>.ctx_size` 非正整数 | `models.%s.ctx_size 必须是正整数（实际 %r）` |
| `proxy` 非对象 | `proxy 不是对象` |
| `proxy.auto_compact` 非对象 | `proxy.auto_compact 不是对象` |
| `trigger_ratio` 非数字 | `proxy.auto_compact.trigger_ratio 不是数字（实际 %r）` |
| **`trigger_ratio` 越界（<0.1 或 >0.99）** | `proxy.auto_compact.trigger_ratio=%r 越界（允许范围 0.1~0.99）` |

**warning（加载继续，但必须显式报告）**

| 条件 | 消息 |
| --- | --- |
| `schema_version` 缺失 | `缺少 schema_version（按 V1 配置兼容读取，建议执行 migrate_v1_config）` |
| `schema_version < 2` | `schema_version=%d 低于当前版本 %d（建议执行 migrate_v1_config）` |
| `models.<key>` 缺 `ctx_size` | `models.%s 缺少 ctx_size` |
| `proxy` 缺失 | `缺少 proxy 节点` |
| **`proxy.listen_host` ∈ {`0.0.0.0`, `::`}** | `proxy.listen_host=%s 对外暴露（不自动改写，请显式确认）` |
| `proxy.auto_compact` 缺失 | `缺少 proxy.auto_compact` |
| `trigger_ratio` 缺失 | `proxy.auto_compact.trigger_ratio 未配置（策略默认 0.9）` |
| 存在未知字段 | `未知配置字段（已保留）：%s` |

**[已验证]**（逐字来自 `config.py`）。

### 7.3 只读告警、不改写的键

| 键 | 处理方式 | 理由 |
| --- | --- | --- |
| `proxy.listen_host = "0.0.0.0"`（或 `"::"`） | **只产生 warning，不自动改写为 `127.0.0.1`** | 规范 §14「配置损坏不得静默采用会扩大网络暴露或破坏数据的危险默认值」；静默改写同样属于擅自改变用户的网络暴露面。ADR-010 的处置是「保留用户显式值但强制告警 + 要求新增 `exposure_ack` 字段二次确认，否则回退 127.0.0.1」——**`exposure_ack` 字段尚未在 `config.py` 中实现** **[已验证]** |
| 未知字段 | **保留 + 报告**（`collect_unknown_fields` + warning） | 规范 §19「配置迁移保留未知字段并报告；不静默丢弃字段」 |
| `schema_version` 缺失 | 兼容读（按 V1），**不自动写入文件** | 迁移是显式动作（`migrate_v1_config` / `upgrade.ps1`） |

> **对照**：`watchdog/compatibility/v1_config.py` 的 `DANGEROUS_RULES` 把「V1 → V2 默认值变化」列为危险变更并单独报告（7 条：`proxy.listen_host` 扩大暴露、`proxy.auto_compact.enabled` 关闭、`summary_gate_enabled` 关闭、`strict_quality` 关闭、`fsync_mode` 降级、`block_distill_enabled` 关闭、`lifecycle.auto_unload_on_idle` 关闭）**[已验证]**。这是**迁移期**的报告口径，与运行期的 `validate_config` 告警是两条不同的路径。

---

## 8. V1 → V2 迁移规则

### 8.1 权威实现

`watchdog/infrastructure/config.py` 的 `migrate_v1_config(raw) -> (migrated, changes, unknown_fields)` **[已验证]**。
兼容层 `watchdog/compatibility/v1_config.py` 的 `migrate_to_v2(raw) -> (migrated, report)` 在导入成功时转发权威实现 **[已验证]**。

### 8.2 迁移口径：只增不改名不删

- 既有值**一律原样保留**；**不覆盖**已有键（`_V2_ADDITIONS` 中已存在的键直接 `continue`）**[已验证]**。
- **不删除**任何键；**不改名**任何键。
- 入参 `raw` **不被就地修改**（`copy.deepcopy(_thaw(dict(raw)))` 后再改）**[已验证]**。
- **全部未知字段保留**，并通过 `collect_unknown_fields(migrated)` 报告 **[已验证]**。

### 8.3 V2 新增键清单（`_V2_ADDITIONS`，`config.py:189-197`）

| 序号 | 路径 | 补入的默认值 | 说明 |
| --- | --- | --- | --- |
| 1 | `schema_version` | `2` | 标记配置结构版本 |
| 2 | `proxy.auto_compact.trigger_ratio` | `0.9` | 与模板一致；策略默认也是 `0.90` |
| 3 | `proxy.auto_compact.summary_gate_enabled` | `True` | 质量门禁开启 |
| 4 | `proxy.auto_compact.block_distill_enabled` | `True` | 块蒸馏开启 |
| 5 | `proxy.auto_compact.cache_summaries` | `True` | 摘要缓存开启 |
| 6 | **`proxy.auto_compact.strict_quality`** | `True` | **V2 新键：质量门禁严格模式** |
| 7 | **`proxy.auto_compact.fsync_mode`** | `"strict"` | **V2 新键：压缩事务持久化强度** |

> 注意：`watchdog/config.example.json` **本身不含** `schema_version`、`strict_quality`、`fsync_mode` 三个键 **[已验证]**——它们靠迁移补齐（`schema_version`）或依赖策略层默认（后两者，`policy.py` 的 `CompactPolicy.strict_quality=True` / `fsync_mode="strict"`）。

### 8.4 变更报告格式

| 情形 | `changes` 条目 |
| --- | --- |
| 键已存在 | **不产生条目**（跳过） |
| 父节点缺失（如 `proxy` 不存在导致 `proxy.auto_compact.*` 无法补） | `未补 %s（父节点缺失）` |
| 成功补入 | `补 %s：%r` |

第三个返回值是 `collect_unknown_fields(migrated)`（点分路径、已排序）**[已验证]**。

### 8.5 迁移流程中的其它报告

`watchdog/compatibility/v1_config.py` 的 `migrate_to_v2` 报告还包含 `changed_keys`、`unknown_fields`、`warnings`、`schema_version_added`、`dangerous_default_changes` **[已验证]**；其中「保留未知字段」会额外产生一条 warning：`保留未知字段 %d 项（不丢弃）：%s`；`proxy.listen_host` 为公开地址时产生 warning：`proxy.listen_host=%s 对外暴露（§12 默认回环；只告警，不静默改写）` **[已验证]**。

---

## 9. 原子落盘语义

### 9.1 `save_config_atomic_report(path, config, *, fsync=True, validate=True) -> Dict`

流程（逐字核对 `config.py:502-564`）**[已验证]**：

1. `config` 非 Mapping → `ConfigError("配置根不是 JSON 对象（实际 %s）")`；
2. `validate=True`（默认）→ 先 `validate_config(_thaw(dict(config)))`；有 error → `ConfigError("拒绝写入非法配置：%s（%d 项错误）")`，**不会把损坏配置写进磁盘**；
3. 载荷 = `json.dumps(_thaw(dict(config)), ensure_ascii=False, indent=2) + "\n"`，编码 UTF-8（**不写 BOM**）；
4. 目标绝对化，`os.makedirs(directory, exist_ok=True)`；
5. `tempfile.mkstemp(prefix=".tmp-config-", dir=directory)` → 写 → `flush()` → （`fsync=True` 时）`os.fsync(handle.fileno())` → `os.replace(tmp, target)`（**同目录原子切换**）；
6. 写失败 → 删临时文件后**原样重抛**；
7. 随后尝试**父目录 fsync**：`os.open(directory, os.O_RDONLY)` + `os.fsync(dir_fd)` + `os.close`；
8. 返回报告字典。

### 9.2 Windows 父目录 fsync 降级

**Windows 上对目录句柄调用 `os.fsync` 必然抛 `PermissionError`**（目录不可作为可写句柄 fsync）。代码捕获 `(OSError, AttributeError)` 后：

| 字段 | 值 |
| --- | --- |
| `dir_fsync_ok` | `False` |
| `dir_fsync_reason` | `"%s: %s" % (type(exc).__name__, exc)` |
| `warnings` 追加 | `父目录 fsync 不可用，已降级为文件级 fsync：%s（%s）`（同时写日志 `_LOG.warning`） |

**[已验证]**（`config.py:540-554`）。实测时该告警出现在单测 stderr 中，**是预期的降级路径输出，不是失败** **[已验证]**。

### 9.3 返回报告字段

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `path` | str | 写入的绝对路径 |
| `digest` | str | 内容 SHA256 前 16 位 |
| `bytes` | int | 落盘字节数 |
| `fsync` | bool | 是否请求了文件级 fsync |
| `dir_fsync_ok` | bool | 父目录 fsync 是否成功 |
| `dir_fsync_reason` | str | 失败原因（成功时为空串） |
| `warnings` | list[str] | 校验 warning + 降级 warning |

`save_config_atomic(...)` 是 `save_config_atomic_report(...)` 的薄封装，**返回 digest 字符串** **[已验证]**。

### 9.4 其它原子写路径（同族陷阱）

| 模块 | 实现 | 备注 |
| --- | --- | --- |
| `watchdog/infrastructure/persistence.py` | `atomic_write_bytes(path, data, *, fsync=True)`：临时文件 → fsync → `os.replace`；失败删临时文件并抛原异常 | **[已验证]** |
| `watchdog/proxy/inference_lease.py` | 临时文件 `{path}.tmp-{pid}-{thread}` + fsync + `os.replace` | **[已验证]** |
| `watchdog/control/commands.py` | `_atomic_write` 临时文件 + fsync + `os.replace` | **[已验证]** |
| `watchdog/resources/gpu_coordinator.py` | `_atomic_write(path, data, *, replace_attempts=12, replace_backoff_sec=0.01)`：**遇 `PermissionError`（Windows `WinError 5`）退避重试**，耗尽后原样抛出 | **[已验证]**；历史压测：单线程 3000 次零失败、双线程 300 轮命中 146 次（**本轮未重跑**）**[未验证]** |

> **Windows 并发陷阱**：`os.replace` 在 Windows 上会因目标文件被其他进程/线程占用而抛 `PermissionError [WinError 5]`。`gpu_coordinator` 是当前唯一显式带退避重试的实现；其余模块直接依赖「同目录 `os.replace` 原子性 + 单写者纪律」。回归锁位置见 [TESTING.zh.md](./TESTING.zh.md) **[已验证]**。

---

## 10. 未解决问题 / 待实机验证项

**未解决问题**

1. `proxy.listen_host` 的 `exposure_ack` 二次确认字段**尚未实现**：ADR-010 写的是「保留用户显式值但强制告警 + 要求新增 `exposure_ack` 字段二次确认，否则回退 127.0.0.1」，当前代码只有告警、没有 `exposure_ack`、也没有回退逻辑 **[已验证]**。
2. 模板 `watchdog/config.example.json` 仍带 `proxy.listen_host = "0.0.0.0"` 与 `peer_autostop.enabled = true`，与 ADR-010「默认回环」和 A3 §5「peer_autostop 默认关闭」的目标不一致 **[已验证]**。
3. `validate_config` 未对 `server`、`lifecycle`、`peer_autostop`、`guardrails`、`external_state` 做类型/取值校验（非对象只会通过未知字段扫描暴露），配置错误可能推迟到运行时才暴露 **[已验证]**。
4. `proxy.auto_compact.enabled`、`lifecycle.auto_unload_on_idle` 等**行为开关**在 `validate_config` 里没有告警，只有 `v1_config.DANGEROUS_RULES` 在**迁移期**报告；运行期改写这些键不会触发任何提示 **[已验证]**。
5. `migrate_v1_config` 与 `v1_config.migrate_to_v2` 是两套入口（后者转发前者），报告字段不完全一致（后者多 `changed_keys` / `dangerous_default_changes`），使用者需明确用哪个 **[已验证]**。

**待实机验证项**

1. `config.json` 位于含空格或非 ASCII 路径时的读写（§17.2 要求检查路径空格、非 ASCII 路径）**[需实机]**。
2. `save_config_atomic` 在真实部署位上的落盘与并发安全（是否有其它进程同时持有关联文件）**[需实机]**。
3. `proxy.listen_host` 从 `0.0.0.0` 收回到 `127.0.0.1` 后的连通性（DSH 插件与 Codex 桌面端的访问路径）**[需实机]**。
4. `trigger_ratio` 在真实长会话下的压缩触发点与耗时（需先按 A2 §R5 升格项制造一次真实压缩记录作为对照）**[需实机]**。
5. `fsync_mode = "strict"` 在真实压缩事务下的吞吐影响（与 `"fast"` 对比）**[需实机]**。
6. `huge_message` 各参数在接近上下文上限的真实会话上的行为 **[需实机]**。
7. 配置热重载（V1 的 mtime ≤3 s 热重载）在 V2 不可变快照模型下的等价行为 **[需实机]**。
