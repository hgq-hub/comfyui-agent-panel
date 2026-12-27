"""路由：当前画布同步与回写。

    POST /myagent/graph          前端把当前画布推上来（存快照）
    GET  /myagent/graph          取当前快照（agent 开工前 load 它）
    GET  /myagent/graph/apply    前端轮询回写帧（?since=N 取之后所有帧）
    POST /myagent/graph/apply    外部脚本主动推一张图到画布

**为什么这组路由是插件的核心**

ComfyUI 后端没有「当前打开的工作流」这个概念 —— 画布只存在于浏览器内存
里的 `app.graph`（litegraph UI 格式）。agent 用 HTTP 调后端时看见的永远是
空图，于是「检查当前工作流」会退化成「从零新建一个工作流」，完全不是用户
要的。桥接办法就是这组路由：前端把图推上来，后端存快照，agent 开工前载入；
改完图再回传给前端逐帧重绘。

**两个已知的隐蔽 bug（都留了长注释说明）**

1. 多标签页互相顶高 version → 推送死循环。用内容指纹解决。
2. 任务运行期前端把旧图推上来 → 回写被静默丢弃（25 帧变 5 帧）。
   前端「只拉不推」+ 服务端兜底拒收，两层都做。
"""
from __future__ import annotations

import hashlib
import json
import time

# aiohttp 的导入放模块顶层：handler 已提成模块级函数，用不了原来
# register() 内的局部 import。ComfyUI 环境里 aiohttp 必然可用；
# 纯 Python 单测会自己塞桩模块。
# aiohttp 在 ComfyUI 进程里必然存在，但**不能无条件顶层导入**：
# 本包的自检（myagent.selftest）和多个 recheck 脚本要在纯 Python 环境里
# import myagent.plugin 做静态/行为校验，那里没有 aiohttp。硬导入会让
# 整个包在那种环境下直接 ImportError，测试全灭。
# 这里用带保护的导入：拿不到就置 None，handler 反正只在 ComfyUI 里被调用。
try:
    from aiohttp import web
except Exception:  # noqa: BLE001
    web = None  # type: ignore[assignment]

from .graph_state import (
    STATE_LOCK,
    _GRAPH,
    _enqueue_apply_frame,
)
from .jobs import _JOBS

_PREFIX = "/myagent"

async def _push_graph(request):
    """前端把当前画布推上来。

    body 两种形态都收：
      {"prompt": {...}, "ui": {...}}   # 推荐，prompt 是 API 格式
      {...}                            # 直接就是 API 格式的 prompt
    另外尽量带上 ui（含 pos/size/widgets_values），这样改完能原样回绘。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response(
            {"ok": False, "error": "body 不是合法 JSON"}, status=400)

    if not isinstance(body, dict):
        return web.json_response(
            {"ok": False, "error": "body 必须是 JSON 对象"}, status=400)

    prompt = body.get("prompt")
    ui = body.get("ui")
    if prompt is None:
        # 没包一层，认为整个 body 就是 prompt
        prompt, ui = body, None
    if not isinstance(prompt, dict):
        return web.json_response(
            {"ok": False, "error": "prompt 必须是对象"}, status=400)

    # 内容指纹：内容没变就不递增 version。
    #
    # 为什么必须先比内容：
    # 浏览器可能开着多个标签页，每个都跑一份 myagent.js、都往这里推图。
    # 如果「每 POST 一次就 +1」，两个标签页会互相把对方的 version 顶高：
    #   A 推 → 47（A 记 lastPushVersion=47）
    #   B 推 → 48（B 记 48）
    #   A 拉取看到 serverVersion=48 ≠ 47 → 以为被人覆盖 → 重推 → 49
    #   B 拉取看到 49 ≠ 48 → 也重推 → 50 …
    # 「内容变了才 +1」之后，A/B 推同样的图只会 +1 一次，
    # 双方都看到 version 没涨，循环立刻停止。
    try:
        digest = hashlib.sha256(
            json.dumps(prompt, sort_keys=True,
                       ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:32]
    except Exception:  # noqa: BLE001 - 序列化失败就退化成「永远算变」
        digest = None

    # ── 服务端兜底：任务运行期不接推图 ────────────────────────────
    #
    # 前端已改成「运行期只拉不推」（newagent.js 的 serverBusy），
    # 但这里必须再加一道 —— 因为：
    #   1) 用户可能开两个标签页、或刷新时残留一个旧页面
    #   2) curl / 外部脚本也会打这个端点
    #   3) 前端版本不一致时（老 JS 还在缓存里）
    # 只要有一次推图把 _GRAPH["version"] 顶高，
    # _publish_graph_if_changed 里的 `cur_ver != consumed_ver` 就会
    # 判「图被换了」→ **agent 后续所有回写静默丢弃**，而且没有任何报错。
    # 这是最隐蔽的一个 bug：开着页面时 25 帧变 5 帧、
    # 建图只建到 4 个节点，关掉页面才恢复正常。
    #
    # 返回 200 而不是 4xx：前端把它当「正常的空操作」，
    # 不然会在控制台刷一片红色请求失败、用户以为坏了。
    with STATE_LOCK:
        _busy_now = any(v.get("state") in ("queued", "running")
                        for v in _JOBS.values())
    if _busy_now:
        with STATE_LOCK:
            cur_ver = _GRAPH.get("version", 0)
        return web.json_response({
            "ok": True, "nodes": -1, "version": cur_ver,
            "digest": None, "unchanged": True,
            "ignored": True,
            "reason": "任务运行中，暂不接受画布推送（避免覆盖 agent 的回写）",
        })

    with STATE_LOCK:
        same = (digest is not None
                and digest == _GRAPH.get("prompt_digest"))
        _GRAPH["prompt"] = prompt
        if ui is not None:
            _GRAPH["ui"] = ui
        # 记下浏览器的 /ws clientId。
        # 前端每次推图都带上它（api.clientId 由 ComfyUI 的 status 事件下发）。
        # 有这个 id，agent 提交时就能让执行事件直达浏览器，
        # 原生节点高亮/进度条立刻生效 —— 用户就能「在画布内看到运行」。
        _cid = body.get("client_id")
        if isinstance(_cid, str) and _cid:
            _GRAPH["client_id"] = _cid
        _GRAPH["updated_at"] = time.time()
        if digest is not None:
            _GRAPH["prompt_digest"] = digest
        if not same:
            # 只有内容真的变了才递增，避免多标签页互相顶高版本号
            _GRAPH["version"] = _GRAPH.get("version", 0) + 1
        cur_ver = _GRAPH.get("version", 0)

    # 统计一下，方便前端/日志确认真的推上来了
    n_nodes = len([k for k, v in prompt.items()
                   if isinstance(v, dict) and v.get("class_type")])
    return web.json_response({
        "ok": True, "nodes": n_nodes, "version": cur_ver,
        "digest": digest, "unchanged": bool(same)})


async def _get_graph(request):
    """取当前画布快照。agent 和前端都用它。"""
    with STATE_LOCK:
        prompt = _GRAPH.get("prompt") or {}
        ui = _GRAPH.get("ui")
        ver = _GRAPH.get("version", 0)
        ts = _GRAPH.get("updated_at")
        cid = _GRAPH.get("client_id") or ""

    fmt = request.query.get("format", "prompt")
    if fmt == "ui":
        return web.json_response({"ok": True, "ui": ui, "version": ver})

    return web.json_response({
        "ok": True,
        "version": ver,
        "updated_at": ts,
        "nodes": len([k for k, v in prompt.items()
                      if isinstance(v, dict) and v.get("class_type")]),
        "prompt": prompt,
        "has_ui": ui is not None,
        "age_s": (time.time() - ts) if ts else None,
        # 是否已绑定浏览器连接。前端只有在推图时带上 api.clientId，
        # agent 提交的执行事件才会直达画布；为空就说明「进度不会高亮」。
        # 排查「为什么画布不显示执行进度」时先看这个字段，
        # 比猜半天快得多。（只回布尔，不暴露具体 id）
        "bound_canvas": bool(cid),
    })


async def _apply_graph(request):
    """把后端改过的图回写给前端，让画布重绘。

    前端轮询这个接口，发现 version 变了就就地应用到画布。
    用「前端拉」而不是「后端推」，是因为浏览器没有可被后端调用的入口。

    支持两种用法：
      GET  ?since=N            取 agent 改过的图（前端轮询用这个）
      POST {prompt: {...}}     外部脚本主动推一张图到画布
                               （便于脚本化改图、自动化测试，不用跑 agent）
    """
    # POST：外部主动写入一张 API 图，等价于「有人改了图」
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error": "body 不是合法 JSON"}, status=400)
        prompt = (body or {}).get("prompt") or body
        if not isinstance(prompt, dict):
            return web.json_response(
                {"ok": False, "error": "prompt 必须是对象"}, status=400)
        n = len([k for k, v in prompt.items()
                 if isinstance(v, dict) and v.get("class_type")])
        if n == 0:
            return web.json_response(
                {"ok": False, "error": "prompt 里没有有效节点"}, status=400)
        with STATE_LOCK:
            ver = _enqueue_apply_frame(prompt)
        return web.json_response({"ok": True, "nodes": n, "version": ver})

    # GET：前端轮询
    #
    # 顺带把 push 侧版本号（_GRAPH["version"]）一起回给前端。
    # 前端靠比较「我自己推成功的版本」和「后端现在的版本」来判断
    # 后端快照有没有被第三方改过：POST /graph 只由前端调用，所以两者
    # 不相等就意味着有人绕开这个标签页写了快照（测试脚本 / 另一个标签页）。
    # 这时前端必须重推，否则它的去重逻辑会让后端永远停在别人的图上。
    # 踩过的情形：脚本把后端改成 2 节点，前端 15 秒毫无反应。
    with STATE_LOCK:
        ver = _GRAPH.get("apply_version", 0)
        payload = _GRAPH.get("apply_payload")
        frames = list(_GRAPH.get("apply_frames") or [])
        push_ver = _GRAPH.get("version", 0)
        push_digest = _GRAPH.get("prompt_digest")
        # 有没有 agent 任务正在跑。
        #
        # 为什么前端需要知道：原来只有「从面板点发送」才置 canvasBusy，
        # 但任务完全可能由 curl / 另一个标签页 / 自动化脚本发起。
        # 那时浏览器这份页面不知道有人在改图，每 3 秒把它手里的旧图推
        # 上来 → 后端 version 被顶高 → publisher 的版本校验判「图被换
        # 了」→ agent 的所有回写**静默丢弃**。
        # 开着页面时 25 帧变 5 帧，
        # 图只建到 4 个节点；关掉页面后 25 帧、完整 8 节点。
        # 所以后端有任务在跑时，前端必须停止推图（只拉不推）。
        busy = any(v.get("state") in ("queued", "running")
                   for v in _JOBS.values())
    since_raw = request.query.get("since")
    try:
        since = int(since_raw) if since_raw is not None else 0
    except ValueError:
        since = 0

    # 从帧队列里取 since 之后**所有**还没取走的帧。
    # 为什么一次全给而不是「一次一帧」：前端一个 200ms 周期内可能
    # 已经落后了好几帧（页面切到后台再回来就是这种）。全给让前端
    # 按顺序快速补播，不会因为一次只给一帧而越积越远。
    # 前端侧负责按节奏重放（见 pullAppliedGraph 里的消费逻辑）。
    newer = [f for f in frames if f.get("version", 0) > since]
    if not newer:
        # 队列被裁剪过（超过 _MAX_APPLY_FRAMES）或者没有帧可用时，
        # 退回单帧语义：只要「最新 payload」比 since 新就发它。
        # 这一步不能少 —— 否则恰好落在裁剪边界上的前端会永远「没变化」。
        if payload is None or ver <= since:
            return web.json_response({"ok": True, "changed": False,
                                      "version": ver,
                                      "push_version": push_ver,
                                      "push_digest": push_digest,
                                      "busy": busy})
        newer = [{"version": ver, "prompt": (payload or {}).get("prompt")
                  or payload}]
    # ui 保留旧字段（单帧，兼容只看 ui 的老调用方）；
    # frames 是新字段（多帧，按 version 升序）。
    return web.json_response({
        "ok": True, "changed": True,
        "version": ver,
        "push_version": push_ver,
        "push_digest": push_digest,
        "busy": busy,
        "ui": {"format": "api", "prompt": newer[-1].get("prompt")}
        if newer[-1].get("prompt") is not None else payload,
        "frames": newer,
    })


def register(routes) -> None:
    """把本组路由挂到 routes 上。

    三个端点各是一个模块级函数，装饰器只在这里挂 —— 这样每个 handler
    都能被单独导入和单测，不会被埋在嵌套作用域里（原来 255 行的 register
    就是因为三个 handler 全缩进在里面）。
    """
    routes.post(_PREFIX + "/graph")(_push_graph)
    routes.get(_PREFIX + "/graph")(_get_graph)
    # 前端是 **GET 轮询**（fetch(`${PREFIX}/graph/apply?since=N`)），
    # 所以必须同时挂 GET。只挂 POST 的话浏览器拿到 404，回写链路整条断掉，
    # 而前端 catch 里吞掉了错误、界面上看不出任何异常 —— 踩过，
    # 所以两个方法都注册到同一个 handler 上。
    routes.get(_PREFIX + "/graph/apply")(_apply_graph)
    routes.post(_PREFIX + "/graph/apply")(_apply_graph)
