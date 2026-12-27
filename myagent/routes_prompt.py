"""路由：提示词优化（改写 / 补全 / 格式化）。

    POST /myagent/improve_prompt

**为什么不走任务池**（不像 /run 那样返回 job_id）：
这是秒级操作（一次 LLM 调用或纯本地规则），用户点一下就期望看到结果。
走任务池会多出一轮轮询，交互变慢变复杂。而且它不碰画布、不占显存，
和 agent 任务没有资源竞争。

**为什么必须放线程里**：
ComfyUI 的 aiohttp 跑在单 event loop 上，同步 urllib 调用会把这个 loop
卡死 —— 而响应又必须由同一个 loop 产出，于是请求永远等不到。
优化提示词可能要等模型几秒到十几秒，直接 await 会让整个界面卡住。
所以丢进 _IO_POOL，再 await 结果。

**没配 LLM 不报错**：退回本地规则整理。「点了按钮必须给出东西」，
哪怕只是整理排版，也比红字报错有用。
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

import asyncio

from .jobs import _IO_POOL, _cfg_from_options, _explain_llm_error, _improve_with_llm

_PREFIX = "/myagent"


async def _improve_prompt(request):
    """提示词优化：改写 / 补全 / 格式化。

    为什么不用任务池（不像 /run 那样返回 job_id）：
      这是**秒级**操作（一次 LLM 调用或纯本地规则），用户在输入框旁边
      点一下就期望看到结果。走任务池会多出一轮轮询，交互变慢变复杂。
      而且它不会碰画布、不占显存，和 agent 任务没有资源竞争。

    为什么必须放线程里：
      本文件已多次踩过同一个坑（见 _models 的注释）—— ComfyUI 的
      aiohttp 跑在单 event loop 上，同步 urllib 调用会把这个 loop 卡死。
      优化提示词可能要等模型几秒到十几秒，直接在 handler 里发请求
      会让整个 ComfyUI 界面卡住。所以丢到线程池，await 结果。
    """
    from .prompt import (MODES, build_user_prompt, local_improve,
                         normalize, parse_llm_json, sanitize_result,
                         truncate)

    try:
        body = await request.json()
    except Exception:
        body = {}

    text = normalize(body.get("text") or "")
    if not text:
        return web.json_response(
            {"ok": False, "error": "提示词为空"}, status=400)

    mode = str(body.get("mode") or "rewrite").strip().lower()
    if mode not in MODES:
        mode = "rewrite"

    text, was_truncated = truncate(text)
    extra = str(body.get("extra") or "")

    opts = body.get("options") or {}
    cfg = _cfg_from_options(opts)
    warnings: list[str] = []
    if was_truncated:
        warnings.append("输入过长，已截断后再优化")

    # 没配 LLM 就直接走本地规则 —— 不报错。
    # 「点了按钮必须给出东西」，哪怕只是整理排版，也比红字报错有用。
    if not (cfg.base_url and cfg.model):
        res = local_improve(text, mode)
        res["warnings"] = warnings
        res["notice"] = "未配置 LLM，已用本地规则整理；在设置里填端点可获得更好的改写效果。"
        return web.json_response(res)

    try:
        res = await asyncio.get_running_loop().run_in_executor(
            _IO_POOL, _improve_with_llm, cfg, text, mode, extra)
    except Exception as e:  # noqa: BLE001 - 优化失败不能影响面板其它功能
        res = local_improve(text, mode)
        res["notice"] = f"{_explain_llm_error(e)} 已用本地规则整理。"
        res["warnings"] = warnings
        return web.json_response(res)

    # 模型给了内容但 JSON 解析不出来 → 直接把它的输出当 prompt 用，
    # 同时标注清楚，别让用户以为拿到了结构化结果。
    if res.get("source") == "llm-raw":
        warnings.append("模型未按结构化格式返回，已直接采用其输出")

    res["warnings"] = warnings
    return web.json_response(res)


def register(routes) -> None:
    """把本组路由挂到 routes 上。

    端点都是模块级函数，装饰器只在这里挂 —— 这样每个 handler
    都能被单独导入和单测，不会埋在嵌套作用域里。
    """
    routes.post(_PREFIX + "/improve_prompt")(_improve_prompt)
