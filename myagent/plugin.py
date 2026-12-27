"""ComfyUI 插件适配层 —— 装配 + 前端目录 + 节点映射表。

**为什么需要这一层**

`myagent` 本身是纯 CLI 客户端，直接放进 `custom_nodes/` 什么都不会发生
（没有 `NODE_CLASS_MAPPINGS`，ComfyUI 只会 import 一下然后忽略它）。

更危险的是：**如果把 agent 做成一个执行节点**（在 `execute()` 里调
`run_workflow`），会触发队列死锁：

    ComfyUI 执行队列默认 --max-concurrent-workflows=1（严格串行）
    → agent 节点占用唯一执行槽位
    → agent 内部提交的工作流只能进 pending
    → 但槽位要等 agent 节点返回才释放
    → 互等，直到 timeout

本层因此 **不在任何节点执行路径里工作**，而是：

    作为 ComfyUI 进程内的独立线程池
    ↓
    注册 /myagent/* HTTP 路由到 ComfyUI 现有 aiohttp 服务
    ↓
    前端侧边栏（或 curl）触发任务，agent 用自己的 ComfyClient 调 REST
    ↓
    agent 提交的工作流走正常队列（此时没有节点占槽位，不会死锁）

**能力边界**

保留完整的图编辑 / 目录查询 / 执行 / 产物下载能力，但**不注册任何节点类**，
因为节点类没有意义（agent 是编排者，不是算子）。

**模块划分**

    graph_state.py    画布快照 + 回写帧队列 + 节流发布器（_GRAPH / STATE_LOCK）
    jobs.py           任务池：submit / _run_job / 事件流 / 对外视图
    routes_jobs.py    /status /run /jobs /jobs/{id}
    routes_graph.py   /graph /graph/apply（画布同步与回写）
    routes_prompt.py  /improve_prompt
    routes_meta.py    /models /selftest
    plugin.py（本文件）  只做装配：调 4 个 register() + 前端目录 + 节点映射表

依赖方向是一条直线，没有环：

    plugin  ──►  routes_*  ──►  jobs  ──►  graph_state
       └──────────────────────────────────────┘

`graph_state` 是叶子，不 import 上面任何一个。`routes_*` 不 import plugin
（需要 `_PREFIX` 就各自定义常量，需要 `WEB_DIRECTORY` 就在函数内延迟导入）。

⚠️ 跨模块调用 `_publish_graph_if_changed` / `_GraphPublisher` 时**必须走
模块属性**（`graph_state.xxx`），不能 `from .graph_state import xxx` 后直接调用
—— 后者拿到的是绑定时的函数对象，monkeypatch 打不上，测试就静默失效
（表现为「推了 0 次」，看着像功能坏了）。structure 校验守着这条。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any

from . import routes_graph, routes_jobs, routes_meta, routes_prompt
from .graph_state import STATE_LOCK, _GRAPH, _enqueue_apply_frame, _merge_ui
from .jobs import (
    _IO_POOL,
    _JOBS,
    _POOL,
    _cfg_from_options,
    _explain_llm_error,
    _improve_with_llm,
    _job_public,
    _new_job,
    _redact,
    _safe_int,
    submit,
)

_PREFIX = "/myagent"

# 前端目录。ComfyUI 的解析是 os.path.abspath(os.path.join(module_dir, WEB_DIRECTORY))，
# 传绝对路径时 join 直接返回它，因此无论加载器目录在哪，前端都指向本包真实的 web/。
_WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

_PREFIX = "/myagent"

# checkpoint 清单的进程内缓存 (时间戳, 列表)，避免 UI 反复刷盘
_CKPT_CACHE: tuple[float, list[str]] | None = None
_CKPT_LOCK = threading.Lock()


# ============================================================
# 进程内查询（绝不能走 HTTP 回环）
# ============================================================

def _checkpoint_choices() -> tuple[list[str], str | None]:
    """读进程内节点注册表拿 checkpoint 列表。

    返回 (choices, error)。error 非 None 表示拿不到，但**不会阻塞**。

    ComfyUI 的 `nodes.NODE_CLASS_MAPPINGS[...].INPUT_TYPES()` 每调用一次都会
    重新扫盘（folder_paths），所以这里加 30s 进程内缓存，避免 UI 每次刷新
    都触发一次全量扫盘。
    """
    global _CKPT_CACHE
    now = time.time()
    with _CKPT_LOCK:
        if _CKPT_CACHE and now - _CKPT_CACHE[0] < 30:
            return _CKPT_CACHE[1], None

    try:
        import nodes  # ComfyUI 注入的模块
    except Exception as e:  # noqa: BLE001
        return [], f"无法导入 nodes：{e}"

    try:
        cls = nodes.NODE_CLASS_MAPPINGS.get("CheckpointLoaderSimple")
        if cls is None:
            return [], "注册表里没有 CheckpointLoaderSimple"

        # 部分自定义节点会替换此实现，INPUT_TYPES 可能抛异常或返回非常规结构
        it = cls.INPUT_TYPES()
        spec = (it.get("required") or {}).get("ckpt_name") or () 
        items = spec[0] if spec and isinstance(spec[0], (list, tuple)) else []
        items = [str(x) for x in items]
    except Exception as e:  # noqa: BLE001
        return [], f"读取 CheckpointLoaderSimple 失败：{e}"

    with _CKPT_LOCK:
        _CKPT_CACHE = (now, items)
    return items, None


# ============================================================
# HTTP 路由注册（只做装配）
# ============================================================

def _register_routes() -> bool:
    """挂载 /myagent/* 到 ComfyUI 的 aiohttp 服务。失败时安静返回 False。

    具体端点分在四个 routes_* 模块里，各自暴露 `register(routes)`。
    本函数只负责找到 aiohttp 服务并把它们依次接上 —— 加新端点不用改这里。
    """
    try:
        from server import PromptServer
    except Exception:
        return False

    inst = getattr(PromptServer, "instance", None)
    if inst is None or not hasattr(inst, "routes"):
        return False

    routes = inst.routes
    for mod in (routes_jobs, routes_graph, routes_prompt, routes_meta):
        mod.register(routes)
    return True


_ROUTES_OK = _register_routes()

# 启动日志。
#
# 为什么要有这一行：装没装上原来是**无法判断**的 —— ComfyUI 加载 custom_nodes
# 时对失败是静默的（插件文件不存在、目录层级错了、import 出错，界面上都只是
# 「没有那个图标」）。用户只能靠猜，或者去翻几百行启动日志。
# 打印一行自查结论，比让他 curl /myagent/selftest 直观得多。
#
# 前缀 `[myagent]` 便于 grep；失败时说清该查什么，不只说 False。
if _ROUTES_OK:
    print(f"[myagent] 路由已挂载 {_PREFIX}/*  "
          f"（前端 {'有' if os.path.isdir(_WEB) else '缺失'}）")
else:
    print("[myagent] 路由未挂载：拿不到 ComfyUI 的 aiohttp 服务。"
          "若在 custom_nodes 里看到本插件但侧边栏没图标，"
          "检查 ComfyUI 启动日志有无 import 错误。")


# ============================================================
# 前端（侧边栏入口）
# ============================================================

WEB_DIRECTORY = _WEB if os.path.isdir(_WEB) else None

# 不注册任何节点类：agent 是编排者，不是算子
NODE_CLASS_MAPPINGS: dict[str, Any] = {}
NODE_DISPLAY_NAME_MAPPINGS: dict[str, str] = {}

__all__ = [
    "NODE_CLASS_MAPPINGS",
    "NODE_DISPLAY_NAME_MAPPINGS",
    "WEB_DIRECTORY",
    "_ROUTES_OK",
    "submit",
]
