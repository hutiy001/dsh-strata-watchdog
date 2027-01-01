# ADR-010 安全与运维：回环、令牌、脱敏、轮转、容量

- 状态：已采纳
- 日期：2027-01-01
- 关联：规范 §12/§14；证据 A2（0.0.0.0、无轮转、logs 无界）

## 问题背景

线上 A `listen_host=0.0.0.0`（watchdog_service.py :2025）无鉴权暴露 11500 到局域网（A2 R4）；全部日志无轮转（service.log、compaction.jsonl、compact_archive.jsonl 无界，A2 §6 logs 已 683KB/133 文件）；心跳与 request.json 明文含绝对路径与别名。

## 决策

1. **网络**：新默认 `listen_host=127.0.0.1`；管理 API 仅回环（ADR-002）。V1 迁移策略：升级脚本检测 config 中 `listen_host=0.0.0.0` 时**保留用户显式值但强制告警 + 要求新增 `exposure_ack` 字段二次确认**，否则回退 127.0.0.1（§14"配置损坏不得静默扩大暴露"）。
2. **令牌**：`runtime/admin.token` 64 hex 随机生成，权限 ACL 仅创建者 + SYSTEM；常量时间比较；不记入任何日志。
3. **脱敏**：统一 `infrastructure/redact.py`：token/API key/绝对用户路径段（可配保留相对部分）/完整提示词默认只记 sha256+长度+前 24 字符；归档文件权限与令牌同策略。
4. **日志轮转**：`RotatingFileHandler` 语义——单文件 10 MiB × 保留 5 份 + 总目录预算 `logs_max_total_mib`（默认 200）；事件类 JSONL 按日切分并 gz 归档。
5. **容量保护**（§14）：启动与周期检查磁盘（`shutil.disk_usage`），低于 `disk_reserve_mib`（默认 1024）时顺序：停非关键日志 → 停摘要缓存写入 → 冻结新压缩事务（原会话照常推理）→ 事件日志打 `CAPACITY_CRITICAL`。优先级永远是**保状态与原文归档**（§14 明文）。
6. **备份**：`scripts/backup.ps1` 快照 config + manifests + WAL + 最近 N 个归档对象校验和清单；恢复工具在阶段 F 交付。
7. 敏感信息不落 Git：`.gitignore` 增 `runtime/`、`*.token`；审计记录含 `actor`（进程令牌指纹）而非明文（§14 末条）。

## 考虑过的替代方案

- mTLS 管理通道：单机回环上过度设计；随机令牌 + 回环已对齐 §5.1。
- DPAPI 加密整个 runtime：牺牲"人可读可诊断"这一 V1 运维优点；仅令牌文件用 ACL。

## 取舍与副作用

- 默认回环对"局域网复用代理"用户是行为变更——迁移脚本 + `EXPOSURE` 告警 + 文档（MIGRATION.zh.md）三处覆盖。
- 轮转与 gzip 引入后台线程，与守护循环共享信号处理（按现有信号处理模式：统一在 loop 层处理）。

## 验证方法

G9：令牌缺失/错误全拒；日志关键字断言无令牌明文；磁盘注入低空间 → 冻结压缩但推理继续；轮转边界（10 MiB）；0.0.0.0 升级路径无 `exposure_ack` 时强制回环。

## 重新评估条件

远程访问需求真实出现（移动端触发本地守夜人）：届时按规范做显式 TLS + 强认证；令牌泄露检测需求上升时轮换策略重估。
