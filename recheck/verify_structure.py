"""结构校验：模块划分、文件规模、依赖方向。

**为什么需要这一套**

重构最怕的是「拆了又长回去」。没有断言的话，下一个加功能的人会顺手在
`plugin.py` 里塞一个 `_run_job` 的兄弟函数，半年后又回到 1500 行。

这套检查锁住三件事：

  1. 文件规模上限 —— 超了就说明该拆了，而不是「还能再挤挤」
  2. 依赖方向     —— graph_state 是叶子，绝不能反过来 import jobs/plugin
  3. 跨模块调用纪律 —— `_publish_graph_if_changed` 这类会被 monkeypatch 的
                     函数，调用方必须走模块属性，否则测试静默失效

第 3 条是最容易踩的坑：`from .graph_state import _publish_graph_if_changed`
之后直接调用，拿到的是绑定时的函数对象，补丁打不上。功能没问题，但
`verify_realtime_publish.py` 会测出「推了 0 次」—— 看着像功能坏了，其实是
补丁没生效，能白查半天。
"""
from __future__ import annotations

import ast
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "myagent")

_results: list[tuple[str, bool, str]] = []


def rec(name: str, cond: bool, detail: str = "") -> None:
    _results.append((name, bool(cond), detail))
    print(f"  {'OK  ' if cond else 'FAIL'} {name}"
          + (f"  [{detail}]" if detail else ""))


def read(name: str) -> str:
    with open(os.path.join(PKG, name), encoding="utf-8") as f:
        return f.read()


def lines(name: str) -> int:
    return len(read(name).split("\n"))


def main() -> int:
    print("=" * 66)
    print("验证：模块划分与依赖方向")
    print("=" * 66)

    # ---------- 1. 文件必须存在 ----------
    print("\n[1] 拆分后的模块齐全")
    for name in ("plugin.py", "jobs.py", "graph_state.py",
                 "routes_jobs.py", "routes_graph.py",
                 "routes_prompt.py", "routes_meta.py"):
        p = os.path.join(PKG, name)
        rec(f"{name} 存在", os.path.isfile(p))

    # ---------- 2. 规模上限 ----------
    print("\n[2] 单文件规模（超限说明该继续拆）")
    # 上限不是拍脑袋：600 行左右是一个「能一口气读完、改一处不用翻三个
    # 屏幕」的量级。plugin.py 拆完是 598 行（含大段注释），贴着线但合理。
    limits = {"plugin.py": 260, "jobs.py": 650, "graph_state.py": 550,
              "routes_jobs.py": 200, "routes_graph.py": 380,
              "routes_prompt.py": 200, "routes_meta.py": 200}
    for name, lim in limits.items():
        n = lines(name)
        rec(f"{name} ≤ {lim} 行", n <= lim, f"实际 {n} 行")

    total = sum(lines(n) for n in limits)
    print(f"       七者合计 {total} 行")

    # ---------- 3. 依赖方向：graph_state 必须是叶子 ----------
    print("\n[3] 依赖方向（graph_state 不得反向依赖）")
    gs = read("graph_state.py")
    rec("graph_state 不 import jobs", "from .jobs" not in gs
        and "import jobs" not in gs)
    rec("graph_state 不 import plugin", "from .plugin" not in gs
        and "import plugin" not in gs)
    # 它只该依赖 stdlib + 函数内延迟导入 comfy
    rec("graph_state 顶层只导 stdlib",
        "from .core" not in gs and "from .llm" not in gs)

    jobs = read("jobs.py")
    rec("jobs 不 import plugin（否则成环）",
        "from .plugin" not in jobs and "import plugin" not in jobs)
    rec("jobs 依赖 graph_state", "from . import graph_state" in jobs)

    pl = read("plugin.py")
    rec("plugin 依赖 jobs 与 graph_state",
        "from .jobs import" in pl and "from .graph_state import" in pl)
    rec("plugin 装配四个路由模块",
        all(f"routes_{m}" in pl for m in ("jobs", "graph", "prompt", "meta")))
    # routes_* 绝不能 import plugin（plugin 要 import 它们 → 成环）。
    # 需要的常量各自定义，需要 WEB_DIRECTORY 就在 handler 内延迟导入。
    for name in ("routes_jobs.py", "routes_graph.py",
                 "routes_prompt.py", "routes_meta.py"):
        src = read(name)
        top = "\n".join(
            ln for ln in src.split("\n")
            if ln.startswith("from ") or ln.startswith("import "))
        rec(f"{name} 顶层不 import plugin",
            "from .plugin" not in top and "import plugin" not in top)

    # ---------- 4. 跨模块调用纪律 ----------
    print("\n[4] 被 monkeypatch 的函数必须走模块属性调用")
    # 这两个在测试里被替换：_publish_graph_if_changed（数推送次数）、
    # _GraphPublisher（模拟发布器）。直接 import 后调用 = 补丁失效。
    rec("jobs 里回写走 graph_state._publish_graph_if_changed",
        "graph_state._publish_graph_if_changed(" in jobs)
    rec("jobs 里构造发布器走 graph_state._GraphPublisher",
        "graph_state._GraphPublisher(" in jobs)
    rec("jobs 里不直接调用裸 _publish_graph_if_changed",
        "\n    _publish_graph_if_changed(" not in jobs
        and "\n        _publish_graph_if_changed(" not in jobs)
    rec("jobs 里读快照走 graph_state._GRAPH",
        "graph_state._GRAPH" in jobs)

    # ---------- 5. 锁必须唯一 ----------
    print("\n[5] 共享状态只有一把锁")
    rec("graph_state 定义 STATE_LOCK", "STATE_LOCK = threading.Lock()" in gs)
    rec("jobs 不再自建 _LOCK（必须与 _GRAPH 共用）",
        "_LOCK = threading.Lock()" not in jobs)
    rec("jobs 用的是 STATE_LOCK", "with STATE_LOCK:" in jobs)
    # 路由已拆到 routes_* 模块，锁的使用点也跟着搬了。
    # 断言要覆盖所有路由模块，不能只盯 plugin.py（那里已经没有端点了）。
    route_files = ("routes_jobs.py", "routes_graph.py",
                   "routes_prompt.py", "routes_meta.py")
    users = [n for n in route_files if "with STATE_LOCK:" in read(n)]
    rec("路由模块用 STATE_LOCK", bool(users), ", ".join(users))
    stale = [n for n in route_files if "with _LOCK:" in read(n)]
    rec("路由模块无残留 _LOCK", not stale, ", ".join(stale))

    # ---------- 6. 不再有残留的巨型函数 ----------
    print("\n[6] 无残留巨型函数（单函数 > 300 行说明没拆干净）")
    for name in ("plugin.py", "jobs.py", "graph_state.py",
                 "routes_jobs.py", "routes_graph.py",
                 "routes_prompt.py", "routes_meta.py"):
        src = read(name)
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            rec(f"{name} 可解析", False, str(e))
            continue
        worst, worst_name = 0, ""
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno
                if span > worst:
                    worst, worst_name = span, node.name
        rec(f"{name} 最长函数 ≤ 300 行", worst <= 300,
            f"{worst_name} {worst} 行")

    # ---------- 7. plugin.py 只做装配 ----------
    print("\n[7] plugin.py 职责单一（路由 + 装配，不含业务）")
    rec("plugin 不再定义 _run_job", "def _run_job(" not in pl)
    rec("plugin 不再定义 _GraphPublisher", "class _GraphPublisher" not in pl)
    rec("plugin 不再定义 _publish_graph_if_changed",
        "def _publish_graph_if_changed(" not in pl)
    rec("plugin 仍有路由注册", "def _register_routes(" in pl)
    rec("_register_routes 只做装配（不含端点定义）",
        "@routes." not in pl)
    rec("plugin 仍导出 WEB_DIRECTORY", "WEB_DIRECTORY =" in pl)
    rec("plugin 仍不注册节点类", "NODE_CLASS_MAPPINGS: dict[str, Any] = {}" in pl)

    # ---------- 汇总 ----------
    total_n = len(_results)
    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 66)
    print(f"汇总: {passed}/{total_n} 通过"
          + (f"，{total_n - passed} 失败" if passed < total_n else "，全部通过"))
    print("=" * 66)
    if passed < total_n:
        print("\n失败项:")
        for name, ok, detail in _results:
            if not ok:
                print(f"  FAIL {name}  [{detail}]")
    return 0 if passed == total_n else 1


if __name__ == "__main__":
    sys.exit(main())
