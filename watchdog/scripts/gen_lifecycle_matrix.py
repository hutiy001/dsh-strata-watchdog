#!/usr/bin/env python3
"""从 watchdog.lifecycle.fsm 的声明式契约生成 docs/lifecycle-matrix.md。

运行：python -m watchdog.scripts.gen_lifecycle_matrix [repo_root]
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from watchdog.lifecycle.fsm import contracts  # noqa: E402


def render() -> str:
    cs = contracts()
    out = [
        "# 双生命周期转换矩阵（自动生成）",
        "",
        "> 来源：`watchdog/lifecycle/fsm.py` 的 `SERVER_TRANSITIONS` / `MODEL_TRANSITIONS`。",
        "> 重新生成：`python -m watchdog.scripts.gen_lifecycle_matrix`。",
        "",
        "每条转换定义规范 §7.3 七元契约：触发事件与发起者 / 前置条件与资源要求 / 动作与超时 /",
        "成功证据与 revision / 失败与补偿 / 崩溃恢复 / 对应测试。",
        "",
    ]
    for side, title in (("server", "Server Lifecycle"), ("model", "Model Lifecycle")):
        out += [f"## {title}", ""]
        for c in cs[side]:
            out += [
                f"### `{c['event']}` → {c['to']}",
                "",
                f"- 来源状态：{', '.join(c['from'])}",
                f"- 发起者：{c['initiator']}",
                f"- 前置条件：{'；'.join(c['preconditions'])}",
                f"- 动作与超时：{c['action']}（{c['timeout_sec']}s）",
                f"- 成功证据：{c['success_evidence']}",
                f"- 失败与补偿：{c['failure_policy']}",
                f"- 崩溃恢复：{c['reconcile']}",
                f"- 测试：{', '.join(c['tests'])}",
                "",
            ]
    return "\n".join(out).rstrip() + "\n"


def main() -> int:
    repo = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    target = os.path.join(repo, "docs", "lifecycle-matrix.md")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(render())
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
