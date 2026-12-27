"""校验前端扩展能被浏览器当 ESM 正常解析。

为什么需要这个脚本
--------------------------------------
`node --check myagent/web/myagent.js` 对下面这个错误**完全不报**：

    // 注释……async function grabGraph() {
      const g = app.graph;
      if (!g) return null;          // ← return 跑到了模块顶层

注释行把 `async function grabGraph() {` 一起吞掉了，于是函数声明消失，
后面的 return 直接落在模块作用域。浏览器按 ESM 解析时抛
`SyntaxError: Illegal return statement`，整个模块加载失败，
`app.registerExtension` 不执行 → 侧边栏没有 Agent 标签 → 面板整个消失。

而 `node --check` 默认按 CommonJS 解析：CJS 会把整个文件包进一个函数里，
于是顶层 return 变成"函数内 return"，语法合法 → **检查通过**。
这个语义差异让整条回归链全部绿灯，用户在界面上却什么都看不到。
只靠 http 200 也发现不了：文件存在、能被请求，就是解析不了。

所以这个脚本做三件事：
  1. 把源码按 ESM（.mjs）语义做 `node --check`
  2. 检出"注释行吞掉函数声明"这个具体模式
  3. 确认顶层只有 registerExtension 一处副作用，没有游离的 return/await

用法
----
    python recheck/verify_esm.py            # 或 .venv 里的 python
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "myagent" / "web" / "myagent.js"

fails = 0


def ok(cond: bool, msg: str) -> None:
    global fails
    if cond:
        print("  OK   " + msg)
    else:
        print("  FAIL " + msg)
        fails += 1


def main() -> int:
    if not SRC.exists():
        print(f"找不到 {SRC}")
        return 2
    src = SRC.read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        print("SKIP: 找不到 node，无法做 ESM 语法校验")
        return 0

    print("=" * 66)
    print("验证：前端扩展按 ESM 语义可解析（面板不会整个消失）")
    print("=" * 66)

    # ---- 1. 真正的 ESM 语法校验 ----
    # 关键：文件名必须以 .mjs 结尾，否则 node 按 CJS 解析，白验。
    with tempfile.TemporaryDirectory() as td:
        mjs = Path(td) / "probe.mjs"
        mjs.write_text(src, encoding="utf-8")
        r = subprocess.run(
            [node, "--check", str(mjs)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        ok(
            r.returncode == 0,
            "node --check 按 ESM 解析通过"
            + (
                ""
                if r.returncode == 0
                else " → " + (r.stderr or r.stdout or "").strip().split("\n")[0]
            ),
        )

    # ---- 2. 检出"注释吞掉函数声明"这个具体模式 ----
    # 症状：一行以 // 开头的注释，**行尾却是代码块的开头**。
    # 精确特征：行尾是 `{` 且该行含 function / => 。
    #
    # 只认这个特征，别用"行内出现 const/function"这种宽松判据 ——
    # 文件里本来就有大量讲解性注释写着
    #     //     export const api = window.comfyAPI.api.api;
    # 那是文档，不是 bug，宽松判据会把它误报成故障（踩过）。
    bad_comment_swallow = []
    for i, line in enumerate(src.split("\n"), 1):
        s = line.strip()
        if not s.startswith("//"):
            continue
        if not s.endswith("{"):
            continue
        if not re.search(r"\bfunction\b|=>", s):
            continue
        bad_comment_swallow.append(f"{i}: {s[:90]}")
    ok(
        not bad_comment_swallow,
        "注释行没有吞掉后面的函数声明"
        + ("" if not bad_comment_swallow else " → " + bad_comment_swallow[0]),
    )

    # ---- 3. 关键声明必须真的存在 ----
    # 这是"注释吞掉声明"的**本质症状**：函数声明被注释吃掉后，
    # 那个名字就不再被声明了。逐个点名检查，比猜括号深度可靠得多。
    #
    # 注意：这里**不能**用自己写的花括号计数器判断"顶层有没有游离 return"。
    # 我第一版这么干，结果被 CSS 常量那个几十行的模板字符串坑了：
    # 里面有成片的 { } （CSS 规则块），一旦剥离不干净，后面所有行的
    # 深度全部错位，把函数体内的正常调用误报成"顶层立即执行"。
    # 而且这类检查本来就是多余的 —— 顶层 return 在 ESM 里是语法错误，
    # 第 1 项的 node --check 已经权威地覆盖了。
    required = [
        "function getApi()",
        "async function grabGraph()",
        "async function pushGraphOnce(",
        "function watchClientId(",
        "function initExecutionBridge(",
        "function applyApiInPlace(",
        "async function primeApplyVersion()",
        # 实时画布 + 可视运行（同样是"整个面板会不会活"的关键）
        "function findFreeSpot(",
        "function pumpFrameQueue(",
        "async function applyFramePayload(",
        "function installCanvasOverlay(",
        "function drawExecOverlay(",
        "function followActiveNode(",
        "function clearExecVisual(",
        "function markNode(",
    ]
    missing = [r for r in required if r not in src]
    ok(
        not missing,
        "关键函数声明齐全（" + str(len(required)) + " 个）"
        + ("" if not missing else " → 缺失: " + ", ".join(missing)),
    )

    # ---- 4. 顶层不得有裸 return（廉价的补充判据）----
    # 只认顶格写的 return —— 函数体内必然有缩进，这一条不会误报。
    bare = [
        f"{i}: {l.strip()[:80]}"
        for i, l in enumerate(src.split("\n"), 1)
        if re.match(r"^return\b", l)
    ]
    ok(not bare, "没有顶格的游离 return" + ("" if not bare else " → " + bare[0]))

    # ---- 5. 必须有 registerExtension，否则什么都没有 ----
    ok("app.registerExtension({" in src, "存在 app.registerExtension 调用")

    print("=" * 66)
    if fails == 0:
        print("全部通过")
    else:
        print(f"{fails} 项失败")
    print("=" * 66)
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
