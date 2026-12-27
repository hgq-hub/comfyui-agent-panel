"""路由：元信息（模型清单 / 自检）。

    GET /myagent/models      可用 checkpoint 列表（给 UI 用，避免它去猜）
    GET /myagent/selftest    插件侧自检：装好了没

**绝不能在这些 handler 里发 HTTP 请求回自己。**
ComfyUI 的 aiohttp 跑在单个 event loop 上，同步 urllib 调用会把这个 loop
卡死，而响应又必须由同一个 loop 处理 → 请求永远等不到 → 必须等 10~30s
超时才返回。这与「节点内嵌 run_workflow」的死锁同源，只是发生在 HTTP 层。

正确做法：直接读进程内的节点注册表（`_checkpoint_choices`），零 I/O、
微秒级返回。T12 用 AST 静态扫描守住这条线。
"""
from __future__ import annotations

# aiohttp 在 ComfyUI 进程里必然存在，但**不能无条件顶层导入**：
# 本包的自检（myagent.selftest）和多个 recheck 脚本要在纯 Python 环境里
# import myagent.plugin 做静态/行为校验，那里没有 aiohttp。硬导入会让
# 整个包在那种环境下直接 ImportError，测试全灭。
# 这里用带保护的导入：拿不到就置 None，handler 反正只在 ComfyUI 里被调用。
try:
    from aiohttp import web
except Exception:  # noqa: BLE001
    web = None  # type: ignore[assignment]

import os

_PREFIX = "/myagent"


async def _models(request):
    """给 UI 用的模型清单，避免它自己去猜。

    **不能在 handler 里发 HTTP 请求回自己。** ComfyUI 的 aiohttp 服务跑在
    单个 event loop 上，同步 urllib 调用会把这个 loop 卡死，而响应又必须
    由同一个 loop 处理 → 请求永远等不到 → 必须等 10~30s 超时才返回。
    这与节点死锁同源，只是发生在 HTTP 层。

    正确做法：直接读进程内的节点注册表，零 I/O、微秒级返回。
    """
    from .plugin import _checkpoint_choices

    items, err = _checkpoint_choices()
    if err:
        return web.json_response({"ok": False, "error": err}, status=500)
    return web.json_response({"ok": True, "checkpoints": items})


async def _selftest(request):
    """插件侧自检：告诉用户"装好了没"，不用去翻日志。"""
    from . import __version__
    from .plugin import WEB_DIRECTORY, _checkpoint_choices
    checks = []

    def add(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add("包已导入", True, f"version={__version__}")
    add("路由已挂载", True, _PREFIX + "/*")
    add("前端目录存在", bool(WEB_DIRECTORY) and os.path.isdir(WEB_DIRECTORY),
        str(WEB_DIRECTORY))

    # 进程内检查，不发 HTTP —— 理由同 _models
    items, err = _checkpoint_choices()
    add("节点注册表可读", err is None, err or f"{len(items)} 个 checkpoint")

    try:
        from .llm import LLMConfig
        cfg = LLMConfig.from_env()
        ready = bool(cfg.base_url and cfg.model)
        add("LLM 已配置", ready,
            f"{cfg.protocol} {cfg.base_url} model={cfg.model}" if ready
            else "未配置（可在面板里填，或设 AGENT_LLM_BASE_URL/MODEL）")
    except Exception as e:  # noqa: BLE001
        add("LLM 已配置", False, str(e))

    return web.json_response({
        # 「LLM 未配置」是使用者的选择，不算插件故障，不拉低整体 ok
        "ok": all(c["ok"] for c in checks if c["name"] != "LLM 已配置"),
        "version": __version__,
        "checks": checks,
        "hint": "在侧边栏面板填 LLM 端点后即可运行",
    })


def register(routes) -> None:
    """把本组路由挂到 routes 上。

    端点都是模块级函数，装饰器只在这里挂 —— 这样每个 handler
    都能被单独导入和单测，不会埋在嵌套作用域里。
    """
    routes.get(_PREFIX + "/models")(_models)
    routes.get(_PREFIX + "/selftest")(_selftest)
