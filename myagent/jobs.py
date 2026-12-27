"""任务池：提交、执行、事件流、对外视图。

一个「任务」= 一次自然语言目标的完整 agent 运行。生命周期：

    submit() ──► _new_job() 建 job（queued）
             ──► _POOL 单线程池排队
             ──► _run_job() 里初始化 LLM/画布/发布器，跑 Agent
             ──► emit() 把每条思考/工具调用/结果写进 job["events"]
             ──► 收尾强制回写画布 + 校正终态

**为什么单线程池**：agent 内部会阻塞等 ComfyUI 执行完（出图可能几分钟）。
并发跑多个只会互相抢显存，且在 8GB 卡上直接 OOM。

**为什么必须有 emit 而不是只存最终结果**：面板要实时显示「现在在干嘛」。
前端按 `?since=<seq>` 增量拉事件，所以每条事件必须带单调递增的 seq。

**终态铁律**：只要 `finished_at` 被设了，`state` 就必须落在
done/failed/error/aborted 之一。中途任何未捕获退出都可能让任务卡在
`running`（前端一直转圈），所以 finally 里无条件校正一次。

**和画布层的边界**：本模块只管任务；画布快照、回写队列、节流发布器都在
`graph_state`。唯一的耦合点是 `_run_job` 里构造 `_GraphPublisher` 并在
emit 里 tick —— 且**必须走模块属性调用**（见 graph_state 模块头注释）。
"""
from __future__ import annotations

import concurrent.futures
import copy
import os
import threading
import time
import traceback
import uuid
from typing import Any

from . import graph_state
from .graph_state import (
    STATE_LOCK,
    _GraphPublisher,
    _publish_graph_if_changed,
)

_MAX_JOBS = 200                 # 内存里保留的历史任务上限
_JOB_TTL = 3600                 # 完成任务保留 1 小时
_MAX_EVENTS = 400               # 单个任务的事件上限，防止跑飞的任务吃光内存

# 单线程池：agent 内部会阻塞等 ComfyUI 执行完，并发跑多个只会互相抢显存
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1,
                                              thread_name_prefix="myagent")
# 提示词优化的专用池。**不能复用 _POOL** —— 那个池只有一个 worker 且被
# 长时间任务（出图可能几分钟）占着，用户点「增强提示词」会排在它后面，
# 表现为「点了没反应」。单独开池，两件事互不阻塞。
_IO_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2,
                                                 thread_name_prefix="myagent-io")
_JOBS: dict[str, dict] = {}
# 锁不在这里建：_JOBS 与 _GRAPH 必须共用 graph_state.STATE_LOCK。
# 拆成两把会让「判断 busy」与「写画布快照」之间出现窗口期 ——
# 那正是 /graph 运行期拒收要防的竞态（见 graph_state 模块头注释）。

# ============================================================
# 任务管理
# ============================================================

def _safe_int(v, default: int, lo: int, hi: int) -> int:
    """把 UI 传来的值收敛成 [lo, hi] 内的整数，非法值退回默认。

    UI 里 max_turns 这类是 input[type=number]，用户可以手打任何东西
    （空串、负数、"abc"、1e9）。直接 int() 会在工作线程里抛 ValueError，
    表现为任务莫名 failed 而错误信息只有一个类型名，极难定位。
    """
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _new_job(goal: str, options: dict) -> dict:
    jid = uuid.uuid4().hex[:12]
    job = {
        "id": jid,
        "goal": goal,
        "options": options,
        "state": "queued",
        "created_at": time.time(),
        "started_at": None,
        "finished_at": None,
        "result": None,
        "error": None,
        "log": [],
        # 实时事件流：agent 的每一次思考/工具调用/结果都按序进来。
        # 前端靠这个渲染「现在在干嘛」，而不是只等最终结论。
        "events": [],
        "phase": "queued",     # 便于面板显示当前阶段，不用遍历 events
        "seq": 0,
    }
    with STATE_LOCK:
        _JOBS[jid] = job
        _prune()
    return job


def _prune() -> None:
    """删除过期任务与超量历史。调用方需持有 STATE_LOCK。"""
    now = time.time()
    for jid in [k for k, v in _JOBS.items()
                if v.get("finished_at") and now - v["finished_at"] > _JOB_TTL]:
        _JOBS.pop(jid, None)
    if len(_JOBS) > _MAX_JOBS:
        done = sorted(
            (v for v in _JOBS.values() if v.get("finished_at")),
            key=lambda v: v["finished_at"],
        )
        for v in done[: len(_JOBS) - _MAX_JOBS]:
            _JOBS.pop(v["id"], None)


_SECRET_KEYS = ("api_key", "apikey", "token", "secret", "password")


def _redact(obj: Any) -> Any:
    """把疑似密钥的值替换成指纹，只保留末 4 位用于核对。

    `options` 里会带 api_key，而 /jobs 接口是 GET 明文返回的 ——
    不脱敏等于把密钥写在接口响应里。任何能打到 8188 的东西都能读走。
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if any(s in str(k).lower() for s in _SECRET_KEYS) and isinstance(v, str) and v:
                out[k] = f"***{v[-4:]}" if len(v) > 4 else "***"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(x) for x in obj]
    return obj


def _job_public(job: dict, *, with_trace: bool = False,
                since: int | None = None) -> dict:
    d = {k: job.get(k) for k in
         ("id", "goal", "state", "created_at", "started_at",
          "finished_at", "error", "phase")}
    # error_hint 是"该怎么修"的建议，和 error（哪里错了）配套。
    # 落在白名单外会被整条丢掉 —— 前端就拿不到可操作指引了。
    if job.get("error_hint"):
        d["error_hint"] = job["error_hint"]
    d["options"] = _redact(job.get("options") or {})
    res = job.get("result")
    if res:
        d["result"] = {k: v for k, v in res.items() if k != "trace"}
        if with_trace:
            d["result"]["trace"] = res.get("trace")
    d["log"] = job.get("log") or []

    # 增量事件：前端带上上次看到的 seq，只取新的。
    # 全量重传会让长任务在 1.2s 轮询下把 events 反复拉几遍，既费带宽也让
    # 前端不断重建 DOM（滚动位置丢失、UI 闪烁）。
    evs = job.get("events") or []
    if since is None:
        d["events"] = evs
    else:
        d["events"] = [e for e in evs if e.get("seq", 0) > since]
    d["seq"] = job.get("seq", 0)
    d["event_count"] = len(evs)
    return d


def _cfg_from_options(opts: dict) -> Any:
    """把前端传的 options 合成 LLMConfig（缺失项回落到环境/配置文件）。

    存在的意义：前端已经存了一份用户填的端点，没必要让后端再去读盘
    —— 但环境变量优先的既有约定不能破，所以先用 from_env 打底再覆盖。
    """
    from .llm import LLMConfig

    cfg = LLMConfig.from_env()

    def _s(key: str) -> str:
        v = opts.get(key)
        return str(v).strip() if v is not None else ""

    if _s("protocol"):
        cfg.protocol = _s("protocol").lower()
    if _s("base_url"):
        cfg.base_url = _s("base_url").rstrip("/")
    if _s("model"):
        cfg.model = _s("model")
    if _s("api_key"):
        cfg.api_key = _s("api_key")
    # 优化提示词是短任务，不需要 180s 的长超时；40s 拿不到就当失败走兜底，
    # 免得用户对着转圈按钮干等。
    try:
        t = float(opts.get("timeout"))
        if t > 0:
            cfg.timeout = min(t, 40.0)
    except (TypeError, ValueError):
        cfg.timeout = min(cfg.timeout, 40.0)
    cfg.max_tokens = min(cfg.max_tokens or 4096, 2048)
    return cfg


def _explain_llm_error(e: Exception) -> str:
    """把 LLM 调用的异常翻译成用户能看懂的一句话。

    为什么不用原始异常字符串：实测界面里出现的是

        模型调用失败（RuntimeError: HTTP 401: {"error":{"message":"Missing API
        key","type":"authentication_error","code":"AUTH_FAILED","param":null}}）

    这一长串对用户毫无价值 —— 他既不知道要改哪里，也不知道这事跟提示词无关。
    只需告诉他「密钥不对，去设置里改」。
    """
    raw = f"{type(e).__name__}: {e}"
    low = raw.lower()

    # 注意顺序：先判具体状态码，再判连接类。
    # 这里的异常有两条来源：一个是底层 urllib/OSError，一个是 errors.py
    # 里已包装过的 ProviderError —— 后者消息是中文（「无法连接 LLM 端点」），
    # 只匹配英文 connection/refused 会漏掉，实测就漏了：
    #   ProviderError: 无法连接 LLM 端点 http://127.0.0.1:19999/v1:
    #   <urlopen error [WinError 10061] 由于目标计算机积极拒绝，无法连接。>
    # 所以中文关键词也要一起判。
    if any(k in raw for k in ("401", "403")) or any(k in low for k in (
            "auth_failed", "missing api key", "unauthorized", "invalid api key",
            "authentication", "forbidden", "permission")):
        if "403" in raw or "forbidden" in low or "permission" in low:
            return "密钥没有访问该模型的权限，请在设置里换一个 Key 或模型。"
        return "鉴权失败（密钥缺失或无效）。请在设置里检查 API Key。"
    if "404" in raw or "not found" in low or "resource not found" in low \
            or "not_found" in low:
        return "端点或模型名不存在（404）。请检查设置里的 Base URL 与模型名。"
    if "429" in raw or "rate limit" in low or "too many" in low \
            or "quota" in low:
        return "请求被限流（429）。稍等一会儿再试，或换一个模型。"
    if "timeout" in low or "timed out" in low or "超时" in raw:
        return "调用超时。网络慢或端点无响应，请稍后重试。"
    if any(k in low for k in (
            "connection", "refused", "unreachable", "resolve", "urlopen",
            "committed", "10061", "10054")) or any(k in raw for k in (
            "无法连接", "积极拒绝", "连接")):
        return "连不上模型端点。请检查设置里的 Base URL 与服务是否在运行。"
    if "empty" in low or "空内容" in raw:
        return "模型返回了空内容。请换个模型或重试。"

    # 认不出来时保留原文，但截断——别让一屏都是 JSON
    brief = raw if len(raw) <= 140 else raw[:137] + "…"
    return f"模型调用失败：{brief}"


def _improve_with_llm(cfg: Any, text: str, mode: str, extra: str) -> dict:
    """真正发请求优化提示词。**在工作线程里跑**，不能直接 await 调用。

    返回值约定：
      source="llm"      模型按 JSON 结构化返回，已整形
      source="llm-raw"  模型有回复但 JSON 解析失败，直接把原文当 prompt
    抛出的异常由调用方捕获并退回本地兜底。
    """
    from .llm import Msg, create_provider
    from .prompt import (SYSTEM_PROMPT, build_user_prompt, normalize,
                         parse_llm_json, sanitize_result)

    provider = create_provider(cfg)
    reply = provider.chat([
        Msg(role="system", content=SYSTEM_PROMPT),
        Msg(role="user", content=build_user_prompt(text, mode, extra)),
    ])

    if not reply.ok:
        err = reply.error or {}
        raise RuntimeError(err.get("message") or "模型调用失败")

    raw = reply.text or ""
    parsed = parse_llm_json(raw)
    if parsed is None:
        # 模型不听话（常见于小模型）。不要丢掉它的成果 ——
        # 它的输出大概率仍是可用的提示词，只是没包成 JSON。
        cleaned = normalize(raw)
        cleaned = cleaned.strip("`").strip()
        if cleaned:
            return {
                "ok": True,
                "mode": mode,
                "prompt": cleaned,
                "breakdown": [],
                "changes": [],
                "source": "llm-raw",
            }
        raise RuntimeError("模型返回空内容")

    return sanitize_result(parsed, mode, text)


def _root_cause(res) -> str:
    """从 TurnResult 里取出**最能定位问题**的那句话，给面板顶栏用。

    典型场景：
    base_url 指到一个没人监听的端口，模型调用连续失败 → 轮数跑满
    → 只追加了一条 turn_budget_exceeded。此时 res.text 是兜底话术
    「任务未完成。」，面板就只显示这四个字，用户根本不知道该去查 base_url。

    取值优先级（越靠前越接近根因）：
      1. 第一条错误的 message —— 通常就是「无法连接 LLM 端点 ... 积极拒绝」
      2. 第一条错误的 code   —— 至少能搜到对应文档
      3. res.text            —— 模型自己的说明
      4. res.state           —— 最后兜底
    """
    errs = getattr(res, "errors", None) or []
    first = (errs[0] or {}) if errs else {}
    msg = (first.get("message") or "").strip()
    if msg:
        return msg
    code = (first.get("code") or "").strip()
    if code:
        return code
    return (getattr(res, "text", "") or "").strip() or getattr(res, "state", "") or "任务失败"


def _root_cause_hint(res) -> str:
    """第一条错误的 hint —— 通常是最可操作的修复建议（去查 base_url / 把任务拆小）。"""
    errs = getattr(res, "errors", None) or []
    first = (errs[0] or {}) if errs else {}
    return (first.get("hint") or "").strip()


def _run_job(job: dict) -> None:
    """在工作线程里跑一个任务。异常必须在这里吞掉，不能让插件崩溃。"""
    from .core import Agent, build_context, environment_brief
    from .llm import LLMConfig, create_provider

    job["state"] = "running"
    job["phase"] = "starting"
    job["started_at"] = time.time()
    opts = job["options"]

    # 搭建期节流回写器。emit 里按需触发，保证「图一被改，画布就跟着动」。
    # 先声明成 None，等 ctx 建好再实例化。
    publisher: graph_state._GraphPublisher | None = None

    def emit(ev: dict) -> None:
        """把 agent 的一条事件追加进 job，供前端增量拉取。

        注意线程：_run_job 跑在 ThreadPoolExecutor 里，而 HTTP handler 在
        event loop 线程读 job。CPython 下 dict/list 的单次 append 是原子的，
        但 seq 递增 + append 需要成对，所以用 STATE_LOCK 保护。
        """
        with STATE_LOCK:
            job["seq"] = job.get("seq", 0) + 1
            ev = dict(ev)
            ev["seq"] = job["seq"]
            ev["t"] = time.time()
            job["events"].append(ev)
            st = ev.get("state")
            if st:
                # phase 反映「最近一次事件的状态」，用于面板实时显示。
                # 但终态（failed/error）不在这里定 —— 那是 job["state"] 的
                # 职责，由 _run_job 收尾时统一裁决。
                # 否则一次瞬时 LLM 断连就会把 phase 永久写成 failed，
                # 即便 agent 重试成功、最后正常收敛，面板仍显示失败。
                job["phase"] = st
            # 硬上限，防止跑飞的任务把内存吃光
            if len(job["events"]) > _MAX_EVENTS:
                del job["events"][: len(job["events"]) - _MAX_EVENTS]

        # ---- 搭建期实时回写 ----
        #
        # 挂在这里而不是另起定时器，是因为 ctx.graph 只有 agent 线程在改：
        # 定时器线程读 to_api() 可能读到改了一半的图。
        # emit 本身就在 agent 线程里被调用，天然串行。
        #
        # 只在「改图类工具刚成功」时试推，查询类工具不触发（省带宽）。
        if publisher is not None and ev.get("kind") == "result" and ev.get("ok"):
            if str(ev.get("tool") or "") in graph_state._GRAPH_MUTATION_NAMES_SET:
                publisher.tick()

    try:
        cfg = LLMConfig.from_env()
        # 允许请求体覆盖配置（UI 里填端点，不必改环境变量）
        for k in ("protocol", "base_url", "model", "api_key"):
            if opts.get(k):
                setattr(cfg, k, opts[k])
        # 数值型参数：设置页里可调，但用户填错不能崩，一律兜底
        for k, lo, hi, cast in (
            ("max_tokens", 256, 32768, int),
            ("temperature", 0.0, 2.0, float),
            ("timeout", 10, 900, float),
        ):
            if opts.get(k) not in (None, ""):
                try:
                    cfg_v = cast(opts[k])
                    setattr(cfg, k, max(lo, min(hi, cfg_v)))
                except (TypeError, ValueError):
                    pass
        cfg.base_url = (cfg.base_url or "").rstrip("/")
        cfg.require_ready()
        emit({"state": "starting", "message": "配置就绪，连接 ComfyUI",
              "kind": "note"})

        comfy_url = opts.get("comfy_url") or os.environ.get(
            "AGENT_COMFY_URL", "http://127.0.0.1:8188")
        ctx = build_context(
            comfy_url=comfy_url,
            workspace=opts.get("workspace") or os.environ.get("AGENT_WORKSPACE", "./out"),
        )
        emit({"state": "starting",
              "message": f"已载入 {len(ctx.catalog)} 个节点类",
              "kind": "note"})

        # ---- 关键：把用户画布上的图装进 agent 的 ctx.graph ----
        #
        # 不做这一步，agent 看到的是空图，「检查当前工作流」就会退化成
        # 「从零新建一个工作流」——这正是之前踩的坑。
        # 图由前端 POST /myagent/graph 推上来，这里只是取快照。
        with STATE_LOCK:
            canvas = graph_state._GRAPH.get("prompt") or {}
            canvas_ver = graph_state._GRAPH.get("version", 0)

        loaded_n = 0
        if canvas:
            try:
                ctx.graph.from_api(canvas)
                loaded_n = len([k for k, v in canvas.items()
                                if isinstance(v, dict) and v.get("class_type")])
            except Exception as e:  # noqa: BLE001 - 画布图有问题不能拖垮任务
                emit({"state": "starting",
                      "message": f"载入画布失败，按空图继续：{e}",
                      "kind": "result", "ok": False})

        # 「载入基线」必须用 agent 自己图里的 to_api() 取，不能用前端原始 prompt。
        # 踩过：前端 prompt 带 _meta 等私有字段，而 to_api() 会剥掉它们，
        # 两者永远不相等 → 每个任务都判「图变了」→ 什么都没动也回写重绘画布。
        # 取 to_api() 保证基线 and 最终值同形状，比较才有意义。
        with STATE_LOCK:
            try:
                graph_state._GRAPH["loaded_api"] = copy.deepcopy(ctx.graph.to_api())
            except Exception:  # noqa: BLE001
                graph_state._GRAPH["loaded_api"] = None
        if loaded_n:
            emit({"state": "starting",
                  "message": f"已载入当前画布：{loaded_n} 个节点",
                  "kind": "note"})
        else:
            emit({"state": "starting",
                  "message": "画布为空（前端未推送或用户确实没建图）",
                  "kind": "note"})

        # ---- 关键：让执行事件直达浏览器 ----
        #
        # ComfyUI 把执行事件定向发给「提交该 prompt 的 client_id」
        # （execution.py:758 设 server.client_id，execution.py:518 用它 send_sync）。
        # agent 默认用自己的 local-agent-<pid>，浏览器 socket 收不到任何事件，
        # 于是画布上永远是「点运行 → 一片死寂 → 突然出图」。
        #
        # 换成浏览器的 clientId 后，executing / progress / executed 全部直达，
        # ComfyUI 原生就会高亮当前节点、画进度条 —— 这是最稳的「画布内可见运行」，
        # 不需要我们自绘，也就不会有自绘与官方视觉打架的问题。
        #
        # 安全边界：只在前端确实推过 client_id 时才替换。拿不到就保持原样，
        # 功能降级（面板仍有后端进度文字），绝不报错中断任务。
        with STATE_LOCK:
            _browser_cid = graph_state._GRAPH.get("client_id") or ""
        if _browser_cid:
            try:
                ctx.client.client_id = _browser_cid
                emit({"state": "starting",
                      "message": "已绑定画布连接，执行进度将同步显示在画布上",
                      "kind": "note"})
            except Exception:  # noqa: BLE001 - 设不上不影响执行
                pass
        else:
            # 拿不到就明说。静默降级的后果是用户「看不到进度」，但界面
            # 一切正常，于是会怀疑是 bug 而不是配置问题。
            # 常见原因：页面刚打开还没握手完（status 事件未下发 clientId），
            # 或前端版本没有在推图时带 client_id。
            emit({"state": "starting",
                  "message": "未能绑定画布连接（进度仅在面板显示，画布不高亮）",
                  "kind": "note"})

        # 基线记好之后才能开始节流回写（否则 _publish 会以为「全变了」）
        publisher = graph_state._GraphPublisher(ctx, emit, canvas_ver, loaded_n)

        agent = Agent(ctx, llm_config=cfg,
                      provider=create_provider(cfg), verbose=False,
                      max_turns=_safe_int(opts.get("max_turns"), 24, 1, 60),
                      on_event=emit)
        res = agent.run(job["goal"],
                        context=environment_brief(
                            ctx, ckpt_hint=str(opts.get("ckpt_hint") or "")))
        job["result"] = res.to_dict()
        job["state"] = "done" if res.ok else "failed"
        job["phase"] = res.state or job["state"]
        if not res.ok and not job["error"]:
            # 面板顶栏只读 job["error"]，这里必须放**根因**（详见
            # _root_cause 的注释）。抽成函数是为了能脱离插件环境单测。
            job["error"] = _root_cause(res)
            _hint = _root_cause_hint(res)
            if _hint:
                job["error_hint"] = _hint
        emit({"state": "done" if res.ok else "failed",
              "message": ("完成" if res.ok else "失败") +
                         f"，{res.turns} 轮 / {res.tool_calls} 次工具调用",
              "kind": "note"})

        # ---- 收尾：强制对齐一次画布 ----
        #
        # 搭建期的节流回写可能因为「最小间隔」丢掉最后一次改动（比如 agent
        # 最后一个动作之后 0.2 秒就收工），所以这里无条件再推一次。
        # 内容没变时 graph_state._publish_graph_if_changed 会自己 return，不会白推。
        # 水位线取发布器的最新值 —— 它已经跟着自己推高的版本走过了。
        graph_state._publish_graph_if_changed(
            ctx, loaded_n, emit,
            publisher.consumed_ver if publisher is not None else canvas_ver)
    except Exception as e:  # noqa: BLE001 - 插件绝不能因单次任务崩掉整个 ComfyUI
        job["state"] = "error"
        job["phase"] = "error"
        job["error"] = f"{type(e).__name__}: {e}"
        job["log"].append(traceback.format_exc()[-2000:])
        try:
            emit({"state": "error", "message": job["error"], "kind": "result",
                  "ok": False})
        except Exception:  # noqa: BLE001
            pass
    finally:
        job["finished_at"] = time.time()
        # ---- 兜底：state 必须落在终态，绝不能停在 running ----
        #
        # emit() 每次事件都会把
        # job["phase"] 写成事件里的 state（含 "failed"），但 job["state"]
        # 只在正常返回/except 两处赋值。一旦中间出现「except Exception
        # 没覆盖到的退出」（SystemExit / GeneratorExit），或 _publish_*
        # 自身抛错让流程跳过赋值，就会出现
        #     state="running"  phase="failed"  finished_at=None
        # 任务永远卡在运行中，前端一直转圈。
        # 这里无条件校正一次，保证「有 finished_at 就必然有终态」。
        if job.get("state") not in ("done", "failed", "error", "aborted"):
            job["state"] = (
                "failed" if job.get("phase") == "failed"
                else "error" if job.get("phase") == "error"
                else "done"
            )
        if not job.get("error") and job["state"] in ("failed", "error"):
            # 兜底也要给**可定位**的信息，不能只写"任务未正常结束"。
            # 优先从最后一条 result 类型的事件里捞 message（那里通常是
            # "无法连接 LLM 端点 ..." 这类真正的原因）。
            _last_msg = ""
            for _ev in reversed(job.get("events") or []):
                if _ev.get("kind") == "result" and _ev.get("ok") is False:
                    _last_msg = str(_ev.get("message") or "")
                    break
            job["error"] = _last_msg or (
                f"任务未正常结束（phase={job.get('phase')}）")


def submit(goal: str, options: dict | None = None) -> dict:
    job = _new_job(goal, options or {})
    _POOL.submit(_run_job, job)
    return _job_public(job)
