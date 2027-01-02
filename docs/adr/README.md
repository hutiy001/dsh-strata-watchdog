# ADR 索引

| 编号 | 标题 | 状态 |
| --- | --- | --- |
| [001](001-data-ownership.md) | 数据所有权：按聚合边界单一写入者 | Accepted |
| [002](002-control-data-plane.md) | Control/Data Plane 分离与管理通道 | Accepted |
| [003](003-gpu-coordination.md) | 机器级 GPU 协调：租约 + fencing token | Accepted（跨会话拓扑待实测） |
| [004](004-dual-lifecycle-fsm.md) | Server / Model 双状态机 | Accepted |
| [005](005-windows-process-job.md) | Windows 进程管理：Job Object + 身份核验 | Accepted |
| [006](006-command-protocol.md) | 命令协议：持久化/幂等/顺序/取消/超时 | Accepted |
| [007](007-inference-lease.md) | Inference Lease 与自动卸载防御 | Accepted |
| [008](008-context-wal-manifest.md) | 压缩事务：WAL + 不可变归档 + Manifest | Accepted |
| [009](009-health-probes.md) | 健康探测：分层、限频、非干扰 | Accepted |
| [010](010-security-operations.md) | 安全与运维 | Accepted |
| [011](011-compatibility-migration.md) | 兼容性与迁移（回归范围按 A2 修订） | Accepted |
| [012](012-lightweight-deployment.md) | 轻量部署：模块化单体 | Accepted |
| [013](013-deployment-tree-layout.md) | 部署树布局：V2 包树随安装器落到 `<SkillDir>/watchdog/` | Accepted |

## 阅读顺序

- 理解骨架：001 → 002 → 012；
- 运行时安全：003 → 004 → 005 → 007 → 009；
- 数据完整性：006 → 008；
- 交付与升级：010 → 011 → 013。

每份 ADR 固定六段：问题背景 / 决策 / 考虑过的替代方案 / 取舍与副作用 / 验证方法 / 重新评估条件（规范 §3 强制格式）。
