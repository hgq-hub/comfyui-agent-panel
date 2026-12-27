"""路由：任务（提交 / 查询 / 事件流）。

    GET  /myagent/status        插件自述（版本、任务计数、池大小）
    POST /myagent/run           提交一个自然语言任务
    GET  /myagent/jobs          最近任务列表（只有摘要，不含事件流）
    GET  /myagent/jobs/{jid}    单任务详情（支持 ?since=N 增量取事件）

**列表接口绝不能带事件**。踩过：前端从列表响应里读到 seq=14 的最后 3 条，
就把 lastSeq 推到 14，之后按 ?since=14 拉详情 —— 前 13 条永远拿不到，
面板一片空白。所以列表里 events 一律空数组，事件只从 /jobs/{jid} 拿。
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

from .jobs import _JOBS, _POOL, _job_public, submit
from .graph_state import STATE_LOCK

_PREFIX = "/myagent"


async def _status(request):
    from . import __version__
    with STATE_LOCK:
        counts: dict[str, int] = {}
        for v in _JOBS.values():
            counts[v["state"]] = counts.get(v["state"], 0) + 1
    return web.json_response({
        "ok": True,
        "version": __version__,
        "jobs": counts,
        "max_workers": _POOL._max_workers,
        "note": "agent 独立于执行队列运行，不会占用节点执行槽位",
    })


async def _run(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    goal = (body.get("goal") or "").strip()
    if not goal:
        return web.json_response(
            {"ok": False, "error": "缺少 goal（自然语言目标）"}, status=400)
    job = submit(goal, body.get("options") or {})
    return web.json_response({"ok": True, "job": job})


async def _jobs(request):
    with STATE_LOCK:
        items = sorted(_JOBS.values(),
                       key=lambda v: v["created_at"], reverse=True)
        limit = min(int(request.query.get("limit", 20)), 100)
        # 列表只给摘要，不带完整事件流（20 个任务 × 400 条会很大）。
        #
        # 注意：这里**绝不能**返回"最后 N 条事件"。踩过的坑：
        # 前端如果从列表响应里读到 seq=14 的最后 3 条，就会把 lastSeq 推到 14，
        # 之后再按 ?since=14 拉详情 —— 前 13 条永远拿不到，面板一片空白。
        # 所以列表里 events 一律返回空，事件只从 /jobs/{id} 拿。
        out = []
        for v in items[:limit]:
            d = _job_public(v)
            d["events"] = []
            d["event_count"] = len(v.get("events") or [])
            out.append(d)
        return web.json_response({"ok": True, "jobs": out})


async def _job(request):
    jid = request.match_info["jid"]
    with STATE_LOCK:
        job = _JOBS.get(jid)
        if not job:
            return web.json_response({"ok": False, "error": "任务不存在"},
                                     status=404)
        trace = request.query.get("trace") in ("1", "true")
        # ?since=N 只取 seq > N 的新事件，前端轮询用这个避免全量重传
        since_raw = request.query.get("since")
        since = None
        if since_raw is not None:
            try:
                since = int(since_raw)
            except ValueError:
                since = None
        return web.json_response({
            "ok": True, "job": _job_public(job, with_trace=trace, since=since)})


def register(routes) -> None:
    """把本组路由挂到 routes 上。

    端点都是模块级函数，装饰器只在这里挂 —— 这样每个 handler
    都能被单独导入和单测，不会埋在嵌套作用域里。
    """
    routes.get(_PREFIX + "/status")(_status)
    routes.post(_PREFIX + "/run")(_run)
    routes.get(_PREFIX + "/jobs")(_jobs)
    routes.get(_PREFIX + "/jobs/{jid}")(_job)
