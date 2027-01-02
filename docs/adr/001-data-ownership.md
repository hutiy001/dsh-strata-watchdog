# ADR-001 数据所有权：按聚合边界单一写入者

- 状态：已采纳（Accepted）
- 日期：2027-01-01
- 关联：规范 §3/§4；证据 docs/audit/A1、A2

## 问题背景

V1 的四方共用契约：`runtime/heartbeat.json`、`runtime/request.json` 同时被守夜人循环写、插件写（request）、人工 CLI 写，`config.json` 被安装器与热加载双源修改（线上 watchdog_service.py 内 `merged_models` 直接改写 request.json，原仓库版 :670-672）。漂移审计（A2）证明"JSON 当总线"导致仓库/线上/.dsh 三份代码各自漂移且无对账。

## 决策

按规范 §4 实施**逻辑单一写入者**（不是全机一个 Supervisor）：

| 数据聚合 | 权威写入者（V2.1 模块） | 其他组件 |
| --- | --- | --- |
| STRATA 生命周期状态 | `lifecycle/`（Supervisor 进程内） | 插件/CLI 只读或提交命令 |
| 其他模型生命周期 | 对应守夜人自身 | 同上 |
| 机器级 GPU 租约 | `resources/coordinator` | 申请/续租/释放走接口，禁改租约文件 |
| 推理活动租约 | `proxy/inference_lease` | Lifecycle 只查询 |
| 压缩事务与会话 Manifest | `context/`（Context Transaction Manager） | 其他模块走接口 |
| 配置版本 | `infrastructure/config` | 业务模块持不可变快照 |
| DSH 展示状态 | 无权威写入（投影） | 插件只读 |

所有状态快照强制携带 `schema_version / revision / writer_instance_id / updated_at`；`revision` 单调递增，读取方对过期快照显示 DEGRADED 而非健康。

## 考虑过的替代方案

1. 中央守护进程统管全部模型守夜人——违反规范 §2.4 轻量部署且 llama 侧已无实体（A2 结论），否。
2. SQLite 做共享状态总线——引入锁语义复杂度与"必须独立部署的库"边缘依赖，规范 §1.3 禁止无必要 DB；持久化继续用文件 + append-only JSONL。

## 取舍与副作用

- V1 的 `request.json` 命令文件协议**保留为兼容投影**（ADR-011）：写入语义从"插件直接写"改为"兼容层转命令记录"，文件本身仍由守夜人单源输出，旧插件版本可继续读心跳。
- 副作用：新增 `commands` 聚合（ADR-006），持久化文件数量增加。

## 验证方法

- G3：快照字段 Schema 校验测试。
- G4：插件契约测试断言展示态只读、快照含四元身份字段。
- G1：`tests/arch_check.py` 静态扫描"非属主模块以写模式打开属主文件"违规。

## 重新评估条件

出现第三个真实消费者需要双向实时通信，或心跳文件性能成为瓶颈（当前 3s 循环无此迹象）时重估。
