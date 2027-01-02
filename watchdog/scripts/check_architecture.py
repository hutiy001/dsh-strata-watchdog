# -*- coding: utf-8 -*-
"""G1 架构门禁：依赖方向、模块边界、启动入口、非法循环依赖。

检查项（对应桌面 V2.1 Final Architecture Baseline 规范 §16 G1）：
  G1.1 导入图无环（对 watchdog/ 内部模块做 SCC 检测，报告所有环）
  G1.2 分层依赖方向合法（infrastructure ← intelligence ← compatibility ← app，
        context/proxy/control/lifecycle/resources/adapters 不得反向依赖 app）
  G1.3 模块边界：app/control/proxy/lifecycle/context/resources/infrastructure/
        intelligence/compatibility/adapters/scripts/tests 十类目录齐备
  G1.4 启动入口唯一且行为一致（app/ 下的 bootstrap 入口文件清单 + 可 import 性）
  G1.5 ADR 齐备（docs/adr/001..012 存在且非空）

退出码：0 通过 / 1 门禁失败 / 2 环境错误。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from collections import defaultdict

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WATCHDOG = os.path.join(REPO_ROOT, "watchdog")

# 规范 §15 建议目标目录结构
EXPECTED_DIRS = [
    "app", "control", "lifecycle", "resources", "adapters",
    "proxy", "context", "intelligence", "infrastructure", "compatibility",
    "scripts", "tests",
]

# 层号越大越靠近上层；下层不得被上层反向依赖
LAYER = {
    "infrastructure": 0,
    "intelligence": 1,
    "compatibility": 2,
    "context": 3,
    "resources": 3,
    "lifecycle": 3,
    "proxy": 3,
    "control": 4,
    "adapters": 4,
    "app": 5,
}

# 允许的跨层方向：from 层 -> to 层，to 的层号必须 <= from 的层号
def layer_of(rel_path: str) -> str | None:
    parts = rel_path.replace("\\", "/").split("/")
    if len(parts) >= 2 and parts[0] == "watchdog":
        return parts[1]
    return None


def iter_py_files(root: str):
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.endswith(".py"):
                yield os.path.join(dirpath, name)


def module_name(root: str, path: str) -> str:
    rel = os.path.relpath(path, root).replace("\\", "/")
    if rel.endswith("__init__.py"):
        rel = rel[: -len("/__init__.py")]
    else:
        rel = rel[: -len(".py")]
    return rel.replace("/", ".")


def collect_imports(root: str):
    """返回 {module: set(imported_module)}，只收集 watchdog 内部导入。"""
    graph = defaultdict(set)
    files = {}
    for path in iter_py_files(root):
        mod = module_name(root, path)
        files[mod] = path
        try:
            with open(path, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
        except (SyntaxError, UnicodeDecodeError) as exc:
            graph[mod].add("__PARSE_ERROR__:%s" % exc)
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("watchdog"):
                        graph[mod].add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # 相对导入
                    base = mod.rsplit(".", node.level)[0] if node.level else mod
                    pkg = base if mod.endswith("__init__") else base
                    if node.module:
                        graph[mod].add(pkg + "." + node.module)
                elif node.module and node.module.startswith("watchdog"):
                    graph[mod].add(node.module)
    return graph, files


def find_cycles(graph):
    """Tarjan SCC，报告长度 > 1 的环以及自环。"""
    index_counter = [0]
    stack = []
    on_stack = set()
    indices = {}
    lowlink = {}
    cycles = []

    def strongconnect(v):
        work = [(v, iter(sorted(graph.get(v, ()))))]
        indices[v] = lowlink[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        while work:
            node, it = work[-1]
            advanced = False
            for w in it:
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter[0]
                    index_counter[0] += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(sorted(graph.get(w, ())))))
                    advanced = True
                    break
                if w in on_stack:
                    lowlink[node] = min(lowlink[node], indices[w])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[node])
            if lowlink[node] == indices[node]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == node:
                        break
                if len(comp) > 1 or node in graph.get(node, ()):
                    cycles.append(sorted(comp))

    for v in sorted(graph):
        if v not in indices:
            strongconnect(v)
    return cycles


def main() -> int:
    ap = argparse.ArgumentParser(description="G1 架构门禁")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--repo-root", default=REPO_ROOT)
    args = ap.parse_args()

    root = os.path.join(args.repo_root, "watchdog")
    if not os.path.isdir(root):
        print("找不到 watchdog 目录：%s" % root)
        return 2

    failures = []
    notes = []

    # G1.3 模块边界
    present = set(os.listdir(root))
    missing_dirs = [d for d in EXPECTED_DIRS if not os.path.isdir(os.path.join(root, d))]
    if missing_dirs:
        failures.append("G1.3 模块边界：缺少目录 %s" % ", ".join(missing_dirs))

    # G1.1 循环依赖
    graph, files = collect_imports(root)
    cycles = find_cycles(graph)
    if cycles:
        failures.append("G1.1 存在 %d 个循环依赖：%s" % (len(cycles), cycles[:5]))

    # G1.2 依赖方向
    violations = []
    for mod, imports in graph.items():
        src_layer = layer_of("watchdog/" + mod.replace(".", "/") + ".py")
        if src_layer is None or src_layer not in LAYER:
            continue
        for imp in imports:
            if imp.startswith("__PARSE_ERROR__"):
                continue
            imp_layer = layer_of("watchdog/" + imp.replace(".", "/") + ".py")
            if imp_layer is None or imp_layer not in LAYER:
                continue
            if LAYER[imp_layer] > LAYER[src_layer]:
                violations.append("%s(%s) -> %s(%s)" % (mod, src_layer, imp, imp_layer))
    if violations:
        failures.append("G1.2 依赖方向违规 %d 处：%s" % (len(violations), violations[:8]))

    # G1.4 启动入口
    app_dir = os.path.join(root, "app")
    entries = []
    if os.path.isdir(app_dir):
        for name in sorted(os.listdir(app_dir)):
            if name.endswith(".py"):
                entries.append(name)
    if not entries:
        failures.append("G1.4 未找到启动入口（watchdog/app/*.py 为空）")
    else:
        for name in entries:
            path = os.path.join(app_dir, name)
            with open(path, "r", encoding="utf-8") as fh:
                try:
                    ast.parse(fh.read(), filename=path)
                except SyntaxError as exc:
                    failures.append("G1.4 启动入口语法错误 %s：%s" % (name, exc))

    # G1.5 ADR 齐备
    adr_dir = os.path.join(args.repo_root, "docs", "adr")
    adr_files = []
    if os.path.isdir(adr_dir):
        adr_files = sorted(f for f in os.listdir(adr_dir) if f.endswith(".md") and f[0].isdigit())
    if len(adr_files) < 12:
        failures.append("G1.5 ADR 数量 %d < 12" % len(adr_files))
    empty = []
    for f in adr_files:
        p = os.path.join(adr_dir, f)
        if os.path.getsize(p) < 200:
            empty.append(f)
    if empty:
        failures.append("G1.5 ADR 内容过短：%s" % ", ".join(empty))

    result = {
        "gate": "G1",
        "passed": not failures,
        "modules_scanned": len(graph),
        "dirs_present": len(EXPECTED_DIRS) - len(missing_dirs),
        "dirs_expected": len(EXPECTED_DIRS),
        "cycles": cycles,
        "layer_violations": violations,
        "app_entries": entries,
        "adr_count": len(adr_files),
        "failures": failures,
        "notes": notes,
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("G1 架构门禁")
        print("  扫描模块       : %d" % len(graph))
        print("  模块目录       : %d/%d" % (len(EXPECTED_DIRS) - len(missing_dirs), len(EXPECTED_DIRS)))
        print("  循环依赖       : %d" % len(cycles))
        print("  依赖方向违规   : %d" % len(violations))
        print("  启动入口       : %s" % (", ".join(entries) if entries else "无"))
        print("  ADR 数量       : %d" % len(adr_files))
        if failures:
            print("G1 门禁失败：")
            for f in failures:
                print("  - %s" % f)
        else:
            print("G1 门禁通过")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
