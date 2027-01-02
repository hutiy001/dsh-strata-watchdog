# ADR-008 压缩事务：WAL + 不可变归档 + 原子 Manifest

- 状态：已采纳
- 日期：2027-01-01
- 关联：规范 §10；ADR-001；证据 docs/audit/A1 §压缩链、A2 R5

## 问题背景

V1 压缩是"就地改写会话 JSON + 追加归档"（线上 A `maybe_compact` :1396-1602）：先折叠后落档，中途崩溃即丢原文；无事务标识、无 revision CAS；A2 R5 实证新部署位 logs 中**无任何 compaction 产物**——该路径从未端到端运行，更谈不上崩溃安全。

## 决策

`context/` 子包实现规范 §10.1 八步事务，全部原子写（临时文件 + fsync + `os.replace`）：

1. 每事务分配 `compact_transaction_id`，记录 `session_id / source_revision / target_revision / 状态 / 时间戳`（§10.2）。
2. 事务状态集：`PREPARING → ARCHIVED → SUMMARY_READY → COMMITTED`，异常 `ABORTED / RECOVERY_REQUIRED`。
3. 流程：会话版本 N 不可变 → WAL `PREPARE` → 写不可变归档对象 + SHA256 → 复核归档 durability/checksum → 写摘要候选与版本 N+1（新对象） → 写新 Manifest → **原子切换 current-manifest 指针** → WAL `COMMIT`。
4. **提交前不丢原文、不切会话版本**：归档校验失败即 `ABORTED`，原会话继续服务（摘要失败/质量门禁失败同理，按 V1 降级语义继续推理，§10.2 末条）。
5. 并发防护：会话级锁 + revision CAS——两个并发压缩事务基于同一 source_revision 时后者 `RECOVERY_REQUIRED`，不得覆盖彼此。
6. 启动恢复：扫描 WAL 未完成事务按 §10.2 判定（COMMIT 前一律可安全回滚到 N；归档对象成为孤儿由清理器回收），不得盲目重摘要。
7. 归档/Manifest 目录：`runtime/context/{wal,archive,manifests}/`；清理只在"确认不被当前/历史 Manifest 引用且备份校验通过"后执行（保留策略见 ADR-010）。
8. V1 兼容：旧 `compact_archive.jsonl` 与 block 文件**只读导入**为新归档对象（阶段 F 迁移脚本），不原地改造。
9. 压缩语义回归锁定（§10.3）：token 统计含 `tool_calls.arguments` 与 tools schema、system/目标/约束/未完成/关键数值保护、tool 配对合法性、摘要缓存/递进摘要/巨型消息/确定性兜底/原文召回全保留——复用 V1 `selftest_strata_blocks.py`、`selftest_strata_compact_sync.py` 断言（R5 修订版清单，A3 §5）。

## 考虑过的替代方案

- SQLite 事务：ACID 更强但违背"文件与 JSONL 为真相"的轻量约束（ADR-001/012），且摘要 Blob 体积大，文件系统 + manifest 指针已达成等效崩溃语义，否。
- 双缓冲就地覆盖：无版本不可变性，崩溃窗口只是变窄没消除，否。

## 取舍与副作用

- 每事务 6-8 次 fsync：管理路径频率低（触发线 0.9），可接受；提供 `fsync_mode: strict|fast`，fast 仅在显式声明丢日志可容忍的开发环境生效，默认 strict。
- 不可变归档重复存原文：容量策略见 ADR-010（压缩 + 保留期 + 引用计数回收）。

## 验证方法

G8 + §16.1 注入：在 PREPARE 后、归档写中、checksum 后、摘要写出、Manifest 切换前五个点位 kill → 重启后会话可读、原文可从归档找回、无半状态；真实长会话端到端一次（补 A2 R5 的 V1 空白基线对照，阶段 C 前完成）。

## 重新评估条件

单归档 >100 MiB 或归档对象 >10 万（引用扫描变慢）时评估分片/索引结构。
