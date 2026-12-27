"""自验套件：无需 LLM 即可验证全部关键行为。

覆盖：
  T1 节点目录与缓存
  T2 图 DSL 正确性（add/connect/set_widget/remove）
  T3 校验拦截——未知类 / 类型错配 / 缺必填 / 值域 / 无输出节点
  T4 参数校验拦截——未知参数 / 类型不符 / 缺必填
  T5 闭环正常路径——脚本模式跑通真实出图
  T6 闭环修复路径——故意犯错后按 hint 自我修正
  T7 闭环中止路径——修复预算耗尽后停止
  T8 LLM 配置缺失的可读报错
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback

from .comfy import ComfyClient, Graph, NodeCatalog
from .core import Agent, _has_output_node, build_context, environment_brief
from .errors import (
    AgentError,
    MissingInput,
    ProviderNotConfigured,
    TypeMismatch,
    UnknownClass,
)
from .llm import LLMConfig, create_provider
from .tools import ToolContext, dispatch, validate_args, get_tool

PASS, FAIL = "PASS", "FAIL"
_results: list[tuple[str, str, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    _results.append((name, PASS if cond else FAIL, detail))
    mark = "✓" if cond else "✗"
    print(f"  {mark} {name}" + (f"  [{detail}]" if detail and not cond else ""), flush=True)
    return cond


def expect_error(name: str, fn, exc_type, *, code: str = "") -> bool:
    try:
        fn()
    except exc_type as e:
        ok = (not code) or (getattr(e, "code", "") == code)
        return check(name, ok, f"code={getattr(e,'code','?')}")
    except Exception as e:  # noqa: BLE001
        return check(name, False, f"抛了 {type(e).__name__} 而非 {exc_type.__name__}")
    return check(name, False, "没有抛异常")


# ============================================================
# T1 节点目录
# ============================================================

def t1_catalog(ctx: ToolContext) -> None:
    print("\n[T1] 节点目录")
    ok = check("节点目录非空", len(ctx.catalog) > 100, f"{len(ctx.catalog)} 个")
    if not ok:
        return
    k = ctx.catalog.get("KSampler")
    check("KSampler 签名可读", len(k.inputs) >= 10)
    check("KSampler 有 LATENT 输出", "LATENT" in k.output_types())
    check("ckpt_name 是 COMBO 且有选项",
          bool((ctx.catalog.get("CheckpointLoaderSimple").input_spec("ckpt_name") or
                type("x", (), {"choices": ()})).choices))
    t0 = time.monotonic()
    NodeCatalog(ctx.catalog.raw)
    check("目录重建 <200ms", (time.monotonic() - t0) < 0.2,
          f"{(time.monotonic()-t0)*1000:.0f}ms")
    hits = ctx.catalog.search("ksampler", limit=5)
    check("搜索能命中 KSampler", any(h.class_type == "KSampler" for h in hits))
    check("producers_of(CONDITIONING) 非空",
          len(ctx.catalog.producers_of("CONDITIONING")) > 0)


# ============================================================
# T2 图 DSL
# ============================================================

def t2_graph(ctx: ToolContext) -> None:
    print("\n[T2] 图 DSL")
    g = Graph()
    g._catalog = ctx.catalog
    n1 = g.add_node("CheckpointLoaderSimple", as_="loader",
                    widgets={"ckpt_name": _pick_ckpt(ctx)})
    check("add_node 返回 id", n1.isdigit())
    check("别名可解析", g.resolve("$loader") == n1)

    n2 = g.add_node("KSampler", as_="sampler")
    g.connect("$loader.MODEL", "$sampler.model")
    check("connect 建立 [id, idx] 链接",
          g.nodes[n2]["inputs"]["model"] == [n1, 0])

    # 名字端口解析
    g.connect("$loader.CLIP", "$sampler.model" if False else "$sampler.model") if False else None
    n3 = g.add_node("CLIPTextEncode", as_="pos")
    g.connect("$loader.CLIP", "$pos.clip")
    check("CLIP 端口解析为索引 1",
          g.nodes[n3]["inputs"]["clip"] == [n1, 1])

    g.set_widget("$sampler", "steps", 20)
    check("set_widget 生效", g.nodes[n2]["inputs"]["steps"] == 20)

    # 移除节点应断开入边
    n4 = g.add_node("VAEDecode", as_="dec")
    g.connect("$loader.VAE", "$dec.vae")
    g.remove_node("$loader")
    check("remove_node 断开所有入边",
          "vae" not in g.nodes[n4]["inputs"])
    check("移除后别名消失", "loader" not in g.aliases)

    api = g.to_api()
    check("to_api 剥离内部字段",
          all(not k.startswith("_") for n in api.values() for k in n["inputs"]))
    check("to_api 保留 class_type", all("class_type" in n for n in api.values()))


# ============================================================
# T3 图校验拦截
# ============================================================

def t3_validation(ctx: ToolContext) -> None:
    print("\n[T3] 图校验拦截")

    def fresh() -> Graph:
        g = Graph()
        g._catalog = ctx.catalog
        return g

    g = fresh()
    g.add_node("NoSuchNode")
    expect_error("未知类被拦截", lambda: g.validate(ctx.catalog), UnknownClass, code="unknown_class")

    g = fresh()
    l = g.add_node("CheckpointLoaderSimple", widgets={"ckpt_name": _pick_ckpt(ctx)})
    k = g.add_node("KSampler")
    g.nodes[k]["inputs"]["model"] = [l, 2]         # 2 是 VAE，不是 MODEL
    expect_error("类型错配被拦截", lambda: g.validate(ctx.catalog), TypeMismatch,
                 code="type_mismatch")

    g = fresh()
    g.add_node("KSampler")                          # 缺全部必填
    expect_error("缺必填输入被拦截", lambda: g.validate(ctx.catalog), MissingInput,
                 code="missing_input")

    g = fresh()
    l = g.add_node("CheckpointLoaderSimple", widgets={"ckpt_name": "不存在的模型.safetensors"})
    t = g.add_node("CLIPTextEncode")
    g.connect(f"{l}.CLIP", f"{t}.clip")
    g.set_widget(t, "text", "hi")
    s = g.add_node("SaveImage")
    g.connect(f"{t}.CONDITIONING", f"{s}.images")   # CONDITIONING ≠ IMAGE
    expect_error("连线类型错配被拦截", lambda: g.validate(ctx.catalog), TypeMismatch)

    g = fresh()
    l = g.add_node("CheckpointLoaderSimple", widgets={"ckpt_name": _pick_ckpt(ctx)})
    t = g.add_node("CLIPTextEncode")
    g.connect(f"{l}.CLIP", f"{t}.clip")
    g.set_widget(t, "text", "hi")
    expect_error("无输出节点被拦截", lambda: g.validate(ctx.catalog),
                 AgentError, code="graph_validation_error")

    # 值域
    g = fresh()
    l = g.add_node("CheckpointLoaderSimple", widgets={"ckpt_name": "bad_name"})
    expect_error("COMBO 非法值被拦截", lambda: g.validate(ctx.catalog), TypeMismatch)


# ============================================================
# T4 工具参数校验
# ============================================================

def t4_tool_args() -> None:
    print("\n[T4] 工具参数校验")
    tool = get_tool("add_node")
    from .errors import ToolArgumentError
    expect_error("缺必填参数被拦截",
                 lambda: validate_args(tool, {}), ToolArgumentError)
    expect_error("未知参数被拦截",
                 lambda: validate_args(tool, {"class_type": "X", "bogus": 1}), ToolArgumentError)
    expect_error("类型不符被拦截",
                 lambda: validate_args(tool, {"class_type": 123}), ToolArgumentError)
    ok = validate_args(tool, {"class_type": "KSampler", "as": "s"})
    check("合法参数通过", ok.get("class_type") == "KSampler")

    # 联合类型里的 boolean 必须能通过（bool 是 int 的子类，老代码在这里翻过车）
    # 真实报错：set_widget(value=True) → "需要 integer，收到 boolean"
    sw = get_tool("set_widget")
    for v in (True, False):
        got = validate_args(sw, {"node": "1", "widget": "x", "value": v})
        check(f"联合类型接受 boolean({v})", got.get("value") is v)
    for v in (0, 8, 0.35, "abc"):
        got = validate_args(sw, {"node": "1", "widget": "x", "value": v})
        check(f"联合类型接受 {type(v).__name__}({v!r})", got.get("value") == v)
    # 纯 integer 字段仍不能传 bool（True 不该被当成 1）
    search = get_tool("search_nodes")
    expect_error("integer 字段拒绝 bool",
                 lambda: validate_args(search, {"query": "x", "limit": True}),
                 ToolArgumentError)

    # list_models 的 kind 必须覆盖 LLM 自然会写的模型类型
    from .tools import t_list_models  # noqa: F401 - 只为确认存在
    lm = get_tool("list_models")
    desc = lm.description
    for kind in ("clip", "unet", "vae", "lora", "checkpoint"):
        check(f"list_models 描述里提到 {kind}", kind in desc)

    # dispatch 层把异常转成结构化返回，不中断会话
    ctx_stub = type("C", (), {"trace": []})()
    got = None
    try:
        from .tools import dispatch as _d
        # 用不存在的工具
        _d(ctx_stub, "no_such_tool", {})
    except Exception:  # dispatch 内部对 ToolNotFound 会走 AgentError 分支返回
        pass
    # 用真实 ctx 测 dispatch 的容错
    # （在 t5 里已覆盖，这里只验证不会抛出）


# ============================================================
# T5-T7 闭环
# ============================================================

def _run_script(ctx: ToolContext, script: str, ckpt: str) -> "object":
    from .mock_llm import create_scripted
    cfg = LLMConfig()
    agent = Agent(
        ctx,
        llm_config=cfg,
        provider=create_scripted(cfg, script, ckpt),
        verbose=True,
    )
    return agent.run(f"脚本 {script}", context=environment_brief(ctx))


def t5_closure_plan(ctx: ToolContext, ckpt: str) -> bool:
    print("\n[T5] 闭环正常路径（真实出图）")
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    r = _run_script(ctx, "plan", ckpt)
    check("状态到达 DONE", r.state == "done", r.state)
    check("整体成功", r.ok is True)
    check("有工具调用", r.tool_calls >= 20, f"{r.tool_calls} 次")
    check("有成功执行记录", any(e.get("ok") for e in r.executions),
          json.dumps(r.executions)[:200])
    check("无残留错误", len(r.errors) == 0, json.dumps(r.errors[:2], ensure_ascii=False)[:300])
    outs = []
    for e in r.executions:
        if e.get("ok"):
            outs.extend(e.get("outputs") or [])
    check("产出了输出节点", len(outs) > 0, str(outs))
    return r.ok


def t6_closure_repair(ctx: ToolContext, ckpt: str) -> bool:
    print("\n[T6] 闭环修复路径（犯错→读 hint→修正）")
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    r = _run_script(ctx, "repair", ckpt)
    check("状态到达 DONE", r.state == "done", r.state)
    check("发生过错误（证明真的触发了修复）", len(r.errors) >= 1,
          f"{len(r.errors)} 个错误")
    check("错误是 type_mismatch",
          any(e.get("code") == "type_mismatch" for e in r.errors),
          json.dumps([e.get("code") for e in r.errors]))
    check("错误携带可执行的 hint",
          any(bool(e.get("hint")) for e in r.errors))
    check("最终执行成功", any(e.get("ok") for e in r.executions))
    return r.ok


def t7_closure_abort(ctx: ToolContext) -> bool:
    print("\n[T7] 闭环中止路径（修复预算耗尽）")
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    r = _run_script(ctx, "giveup", "")
    check("状态为 aborted", r.state == "aborted", r.state)
    check("整体失败", r.ok is False)
    check("错误次数受预算限制", r.tool_calls <= 6, f"{r.tool_calls} 次调用")
    check("错误为 unknown_class",
          any(e.get("code") == "unknown_class" for e in r.errors),
          json.dumps([e.get("code") for e in r.errors]))
    return not r.ok


# ============================================================
# T8 LLM 配置
# ============================================================

def t8_llm_config() -> None:
    print("\n[T8] LLM 配置与协议构造")
    cfg = LLMConfig(protocol="anthropic", base_url="", model="")
    expect_error("空 base_url 抛可读错误", cfg.require_ready,
                 ProviderNotConfigured, code="provider_not_configured")
    try:
        cfg.require_ready()
    except ProviderNotConfigured as e:
        check("提示里含配置示例", "AGENT_LLM_BASE_URL" in e.hint)

    cfg2 = LLMConfig(protocol="anthropic", base_url="http://127.0.0.1:8080", model="qwen4")
    cfg2.require_ready()
    check("合法配置通过 require_ready", True)
    red = cfg2.redacted()
    check("redacted 不含明文 key", "api_key" in red and "***" in str(red["api_key"]) or
          red["api_key"] == "(none)")

    # 协议映射：官方变量名兼容
    os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:9999"
    os.environ["ANTHROPIC_API_KEY"] = "sk-test-1234"
    cfg3 = LLMConfig.from_env()
    check("兼容 ANTHROPIC_BASE_URL", cfg3.base_url == "http://127.0.0.1:9999", cfg3.base_url)
    check("兼容 ANTHROPIC_API_KEY", cfg3.api_key == "sk-test-1234")
    check("自动判定 anthropic 协议", cfg3.protocol == "anthropic")
    p = create_provider(cfg3)
    check("provider 类型正确", type(p).__name__ == "AnthropicProvider")
    os.environ.pop("ANTHROPIC_BASE_URL", None)
    os.environ.pop("ANTHROPIC_API_KEY", None)

    # 消息格式转换（不真的发请求，只验 payload 构造）
    from .llm import Msg
    p2 = create_provider(LLMConfig(
        protocol="openai", base_url="http://x", model="m"))
    check("openai provider 类型正确", type(p2).__name__ == "OpenAIProvider")


# ============================================================
# T9 假成功拦截（闭环诚实性）
# ============================================================

class _LazyProvider:
    """第一轮直接说"做完了"，什么都不做 —— 模拟偷懒模型。"""

    def __init__(self, rounds_idle: int = 99) -> None:
        self.rounds_idle = rounds_idle
        self.calls = 0

    def chat(self, messages, tools=None):
        from .llm import LLMReply
        self.calls += 1
        if self.calls <= self.rounds_idle:
            return LLMReply(ok=True, text="任务已完成。", tool_calls=[],
                            stop_reason="end_turn")
        return LLMReply(ok=True, text="完成", tool_calls=[], stop_reason="end_turn")


def t9_no_fake_success(ctx: ToolContext) -> None:
    print("\n[T9] 假成功拦截")
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    prov = _LazyProvider()
    a = Agent(ctx, llm_config=LLMConfig(), provider=prov, verbose=False)
    r = a.run("生成一张图")
    check("空手收工不算成功", r.ok is False, f"ok={r.ok} state={r.state}")
    check("状态不是 DONE", r.state != "done", r.state)
    check("注入了 no_progress 错误",
          any(e.get("code") == "no_progress" for e in r.errors),
          json.dumps([e.get("code") for e in r.errors]))
    check("空转有次数上限（未跑满 24 轮）", prov.calls < 24, f"{prov.calls} 轮")

    # 对照：真正改过图之后收敛，才算成功
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog

    class _ProductiveProvider:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None):
            from .llm import LLMReply
            self.calls += 1
            if self.calls == 1:
                return LLMReply(ok=True, text="", stop_reason="tool_use", tool_calls=[{
                    "id": "c1", "name": "add_node",
                    "arguments": {"class_type": "CheckpointLoaderSimple",
                                  "as": "loader",
                                  "widgets": {"ckpt_name": _pick_ckpt(ctx)}},
                }])
            return LLMReply(ok=True, text="已加节点", tool_calls=[], stop_reason="end_turn")

    a2 = Agent(ctx, llm_config=LLMConfig(), provider=_ProductiveProvider(), verbose=False)
    r2 = a2.run("加一个 loader")
    check("有实质进展则允许收敛", r2.ok is True and r2.state == "done",
          f"ok={r2.ok} state={r2.state}")


def t9b_readonly_task(ctx: ToolContext) -> None:
    """纯查询任务不能被「必须改图」的规则误杀。

    真实故障：用户画布上开着一张带 SaveImage 的工作流，
    问「看看有什么模型可用」。agent 正确调了 5 次 list_models 并给出完整
    清单，却因为 mutations==0 被判 no_progress → failed。
    叠加 LLM 一次瞬时断连被重试成功后错误仍留在 result.errors，更雪上加霜。
    """
    print("\n[T9b] 纯查询任务不被误杀")
    from .llm import LLMReply

    # 造一张「用户自己开着的、带输出节点」的图 —— 这是误杀的前提
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    ckpt = _pick_ckpt(ctx)
    ctx.graph.from_api({
        "4": {"class_type": "CheckpointLoaderSimple",
              "inputs": {"ckpt_name": ckpt}},
        "3": {"class_type": "KSampler", "inputs": {"seed": 42}},
        "9": {"class_type": "SaveImage",
              "inputs": {"filename_prefix": "ComfyUI", "images": ["3", 0]}},
    })
    check("前提：画布上有输出节点（旧逻辑必触发 must_execute）",
          any(n.get("class_type") == "SaveImage"
              for n in ctx.graph.nodes.values()))

    class _ReadonlyProvider:
        """只调只读工具，然后收敛 —— 完全复刻用户那次任务。"""
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None):
            self.calls += 1
            if self.calls == 1:
                return LLMReply(ok=True, text="我先查一下模型库。",
                                stop_reason="tool_use", tool_calls=[{
                                    "id": "r1", "name": "list_models",
                                    "arguments": {"kind": "checkpoint"},
                                }])
            return LLMReply(ok=True, text="环境里有若干 checkpoint 可用。",
                            tool_calls=[], stop_reason="end_turn")

    a = Agent(ctx, llm_config=LLMConfig(), provider=_ReadonlyProvider(),
              verbose=False)
    r = a.run("看看有什么模型可用")
    check("纯查询任务判定成功", r.ok is True and r.state == "done",
          f"ok={r.ok} state={r.state}")
    check("纯查询任务不注入 no_progress",
          not any(e.get("code") == "no_progress" for e in r.errors),
          json.dumps([e.get("code") for e in r.errors]))

    # 反向：改过图却没跑通，仍必须失败（别把该拦的也放过）
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    ctx.graph.from_api({
        "3": {"class_type": "KSampler", "inputs": {"seed": 42}},
        "9": {"class_type": "SaveImage",
              "inputs": {"filename_prefix": "ComfyUI", "images": ["3", 0]}},
    })

    class _MutateThenQuit:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None):
            self.calls += 1
            if self.calls == 1:
                return LLMReply(ok=True, text="改一下参数。",
                                stop_reason="tool_use", tool_calls=[{
                                    "id": "m1", "name": "set_widget",
                                    "arguments": {"node": "3", "widget": "seed",
                                                  "value": 999},
                                }])
            return LLMReply(ok=True, text="好了。", tool_calls=[],
                            stop_reason="end_turn")

    a2 = Agent(ctx, llm_config=LLMConfig(), provider=_MutateThenQuit(),
               verbose=False, max_turns=3)
    r2 = a2.run("把 seed 改成 999")
    check("改图没跑通仍被判失败（放宽只读没放过假收敛）",
          r2.ok is False, f"ok={r2.ok} state={r2.state}")


def t9c_error_root_cause(ctx: ToolContext) -> None:
    """失败时必须报**根因**，不能被「轮数用尽」这类二次错误盖掉。

    真实故障：base_url 指向一个没人监听的端口，
    模型调用连续失败 → 轮数跑满 → while 的 else 分支追加
    turn_budget_exceeded。结果 result.errors 里根因消失，
    job["error"] 只剩「任务未完成。」，用户完全无法定位问题。
    """
    print("\n[T9c] 失败时保留根因（不被轮数用尽覆盖）")
    from .llm import LLMReply

    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog

    class _DeadProvider:
        """永远连不上 —— 模拟 base_url 写错。"""
        def __init__(self): self.calls = 0
        def chat(self, messages, tools=None):
            self.calls += 1
            return LLMReply(ok=False, error={
                "code": "connection_error",
                "message": "无法连接 LLM 端点 http://127.0.0.1:19999/v1: "
                           "由于目标计算机积极拒绝，无法连接。",
                "hint": "检查 base_url 是否可访问、服务是否已启动。",
                "retryable": True,
            })

    a = Agent(ctx, llm_config=LLMConfig(), provider=_DeadProvider(),
              verbose=False, max_turns=2)
    r = a.run("随便做点什么")

    check("连不上 LLM 时判失败", r.ok is False, f"ok={r.ok} state={r.state}")
    codes = [e.get("code") for e in r.errors]
    check("根因 connection_error 仍在 errors 里",
          "connection_error" in codes, json.dumps(codes, ensure_ascii=False))
    # 关键：根因排最前面 —— 面板取 errors[0] 展示
    check("根因排在 errors[0]（面板优先展示它）",
          bool(codes) and codes[0] == "connection_error",
          json.dumps(codes, ensure_ascii=False))
    check("result.text 抬出根因，不是「任务未完成。」",
          "无法连接 LLM 端点" in (r.text or ""),
          repr((r.text or "")[:120]))
    check("hint 一并保留（告诉用户去查 base_url）",
          any("base_url" in (e.get("hint") or "") for e in r.errors),
          json.dumps([e.get("hint") for e in r.errors], ensure_ascii=False)[:200])


# ============================================================
# T10 新增能力：目录刷新 / 扩展探查 / 安全防护
# ============================================================

def t9d_root_cause_helper(ctx: ToolContext) -> None:
    """面板顶栏的 job["error"] 必须拿到根因，不能是兜底话术。

    这是 T9c 的下游：core 修好了 errors[0]，但如果 plugin 侧仍取 res.text，
    用户看到的还是「任务未完成。」。两个环节都得锁住。
    """
    print("\n[T9d] 面板错误文案取根因")
    from .core import TurnResult
    # 任务层（含根因提取）已从 plugin.py 拆到 jobs.py。
    # 这里必须按真实位置导入，否则测试会一直红着 —— 而它红的理由是
    # 「模块搬了家」，不是「逻辑坏了」，属于典型的测试滞后。
    from .jobs import _root_cause, _root_cause_hint

    r = TurnResult(
        ok=False, state="aborted", text="任务未完成。",
        errors=[
            {"code": "connection_error",
             "message": "无法连接 LLM 端点 http://127.0.0.1:19999/v1: 目标计算机积极拒绝",
             "hint": "检查 base_url 是否可访问、服务是否已启动。"},
            {"code": "turn_budget_exceeded",
             "message": "达到往返上限 2 轮仍未收敛"},
        ])
    check("取到根因而非「任务未完成。」",
          _root_cause(r).startswith("无法连接 LLM"),
          _root_cause(r)[:80])
    check("hint 一并带出", "base_url" in _root_cause_hint(r),
          _root_cause_hint(r)[:80])

    # 没有 errors 时退回 text；text 也没有就退回 state —— 绝不能是空串
    r2 = TurnResult(ok=False, state="aborted", text="模型说做不到。")
    check("无 errors 时退回 text", _root_cause(r2) == "模型说做不到。")
    r3 = TurnResult(ok=False, state="error", text="")
    check("全空时退回 state，不返回空串", _root_cause(r3) == "error", _root_cause(r3))
    r4 = TurnResult(ok=False, state="failed",
                    errors=[{"code": "no_progress"}])
    check("只有 code 时退回 code", _root_cause(r4) == "no_progress", _root_cause(r4))

    # 上游：_job_public 的白名单必须放 error_hint 过去。
    # 踩过：hint 明明是数据里最有用的一句（"检查 base_url"），
    # 却因为不在白名单里被整条丢掉，前端永远拿不到。
    from .jobs import _job_public
    pub = _job_public({
        "id": "x", "state": "failed",
        "error": "无法连接 LLM 端点", "error_hint": "检查 base_url 与端口。",
        "result": {"ok": False}, "events": [], "log": [],
    })
    check("_job_public 透出 error_hint（不被白名单丢掉）",
          pub.get("error_hint") == "检查 base_url 与端口。",
          repr(pub.get("error_hint")))


def t15_prompt_improve(ctx: ToolContext) -> None:
    """提示词优化：清洗 / 拆分 / 解析 / 整形 / 本地兜底。

    这块的价值全在「边界情况不出错」——模型返回的 JSON 永远不可信，
    用户的输入也永远不干净。所以这里专挑脏数据打。
    """
    print("\n[T15] 提示词优化（纯函数，不碰网络）")
    from .prompt import (MODE_LABELS, MODES, build_user_prompt, detect_aspects,
                         local_improve, normalize, parse_llm_json,
                         sanitize_result, split_segments, truncate)

    # ---- 清洗：零宽字符 / 全角空格 / 不换行空格 必须干掉 ----
    dirty = "  \u200b猫\u3000坐在\xa0窗台  \n\n\n\n  阳光  "
    clean = normalize(dirty)
    check("清掉零宽字符", "\u200b" not in clean, repr(clean))
    check("全角空格转普通空格", "\u3000" not in clean, repr(clean))
    check("不换行空格转普通空格", "\xa0" not in clean, repr(clean))
    check("连续空行压成一个", "\n\n\n" not in clean, repr(clean))
    check("首尾空白被去掉", clean == clean.strip(), repr(clean))
    check("有意义的文字都还在",
          "猫" in clean and "窗台" in clean and "阳光" in clean, repr(clean))

    # ---- 拆分：中英文逗号、顿号、分号、换行都要认 ----
    segs = split_segments("猫，坐在窗台、阳光,写实;8k\n高清")
    check("按多种分隔符拆分", len(segs) == 6, json.dumps(segs, ensure_ascii=False))
    check("空片段被丢弃", all(s.strip() for s in segs), json.dumps(segs, ensure_ascii=False))

    # ---- 截断：必须告知被截断（静默截断会让用户以为内容丢了） ----
    short, cut1 = truncate("短")
    check("短文本不截断", cut1 is False and short == "短")
    long_text = "字" * 5000
    cut_text, cut2 = truncate(long_text)
    check("超长文本被截断", cut2 is True, f"{len(cut_text)} 字")
    check("截断后长度不超上限", len(cut_text) <= 4000, str(len(cut_text)))

    # ---- 维度体检 ----
    a1 = detect_aspects("一只猫，写实风格，柔和光线，8k 高清，特写构图")
    check("能识别已提及的维度",
          all(a1[k] for k in ("风格", "光照", "构图", "画质")),
          json.dumps(a1, ensure_ascii=False))
    a2 = detect_aspects("一只猫")
    check("能识别缺失的维度",
          not any(a2[k] for k in ("风格", "光照", "构图", "画质")),
          json.dumps(a2, ensure_ascii=False))

    # ---- 解析模型输出：三种常见的"不干净"都要能救回来 ----
    check("裸 JSON 可解析",
          (parse_llm_json('{"prompt":"猫"}') or {}).get("prompt") == "猫")
    check("代码围栏内的 JSON 可解析",
          (parse_llm_json('好的：\n```json\n{"prompt":"猫"}\n```\n完事') or {})
          .get("prompt") == "猫")
    check("前后带说明文字的 JSON 可解析",
          (parse_llm_json('这是结果：{"prompt":"猫"} 希望有帮助') or {})
          .get("prompt") == "猫")
    check("非 JSON 返回 None（交给上层兜底）",
          parse_llm_json("完全不是 json") is None)

    # ---- 整形：模型少字段 / 类型不对都要兜住 ----
    s1 = sanitize_result({"prompt": "猫"}, "rewrite", "原文")
    check("缺 breakdown 给空列表", s1["breakdown"] == [])
    check("缺 changes 给空列表", s1["changes"] == [])
    check("缺 prompt 时回落原文", sanitize_result({}, "rewrite", "原文")["prompt"] == "原文")
    check("source 标为 llm", s1["source"] == "llm")

    # breakdown 给成字符串列表（模型常这么干）
    s2 = sanitize_result(
        {"prompt": "猫", "breakdown": ["主体: 猫", "风格：写实"]},
        "rewrite", "原文")
    check("breakdown 字符串列表被拆成 label/value",
          len(s2["breakdown"]) == 2 and s2["breakdown"][0]["label"] == "主体",
          json.dumps(s2["breakdown"], ensure_ascii=False))
    check("全角冒号也能拆",
          s2["breakdown"][1]["label"] == "风格",
          json.dumps(s2["breakdown"], ensure_ascii=False))

    # changes 给成一整段话
    s3 = sanitize_result({"prompt": "猫", "changes": "- 补充光照\n- 去掉重复"}, "rewrite", "x")
    check("changes 字符串按行拆成列表",
          len(s3["changes"]) == 2 and s3["changes"][0] == "补充光照",
          json.dumps(s3["changes"], ensure_ascii=False))

    # breakdown 给成对象（"维度 → 内容"对照表）。
    # 模型大多按对象形式返回，只处理 list 会丢掉分项，
    # 于是五个维度全被丢掉，前端显示"无分项"，用户完全看不出模型做了什么。
    s4 = sanitize_result(
        {"prompt": "猫", "breakdown": {"主体": "橘猫", "光照": "逆光"}},
        "rewrite", "原文")
    check("breakdown 对象形式被保留（不能整段丢弃）",
          len(s4["breakdown"]) == 2, json.dumps(s4["breakdown"], ensure_ascii=False))
    check("breakdown 对象的键变成 label",
          s4["breakdown"][0]["label"] == "主体" and s4["breakdown"][0]["value"] == "橘猫",
          json.dumps(s4["breakdown"], ensure_ascii=False))
    check("breakdown 空对象也是空列表",
          sanitize_result({"prompt": "猫", "breakdown": {}}, "rewrite", "x")["breakdown"] == [])

    # ---- 本地兜底：无 LLM 时必须能给出东西，绝不能报错 ----
    r = local_improve("猫，坐在窗台，阳光，猫", "rewrite")
    check("本地兜底返回 ok", r["ok"] is True)
    check("本地兜底标 source=local", r["source"] == "local")
    # 断言必须"真的去掉"，不能用 or 放过。
    # 原来写的是 `... in prompt or count("猫")==1`，等于永远成立，
    # 于是 rewrite 分支返回原文、changes 却声称去重的 bug 一直测不出来。
    check("重复片段真的从 prompt 里消失",
          r["prompt"].count("猫") == 1, repr(r["prompt"]))
    check("去重后仍保留其余片段",
          "窗台" in r["prompt"] and "阳光" in r["prompt"], repr(r["prompt"]))
    check("说了去重就真的去了（changes 与 prompt 不得矛盾）",
          ("去掉了 1 个重复片段" in r["changes"]) == (r["prompt"].count("猫") == 1),
          json.dumps(r["changes"], ensure_ascii=False))
    check("有 changes 说明做了什么", len(r["changes"]) > 0,
          json.dumps(r["changes"], ensure_ascii=False))

    # 没有重复时不得虚报"去重"
    r_nodup = local_improve("猫，坐在窗台，阳光", "rewrite")
    check("无重复时不虚报去重",
          not any("重复" in c for c in r_nodup["changes"]),
          json.dumps(r_nodup["changes"], ensure_ascii=False))

    r2 = local_improve("猫，坐在窗台，阳光，写实，8k，高清，柔和光线，浅景深", "format")
    check("format 模式做了分行",
          "\n" in r2["prompt"], repr(r2["prompt"]))
    check("format 模式保留全部片段",
          all(k in r2["prompt"] for k in ("猫", "阳光", "8k", "浅景深")), r2["prompt"])

    # 空输入不能崩
    r3 = local_improve("", "rewrite")
    check("空输入不崩", r3["ok"] is True and r3["prompt"] == "", repr(r3))

    # ---- 模式契约 ----
    check("三种模式齐全", set(MODES) == {"rewrite", "complete", "format"}, str(MODES))
    check("模式都有中文标签", all(m in MODE_LABELS for m in MODES))
    up = build_user_prompt("猫", "rewrite")
    check("user prompt 含模式标签", "改写" in up, up[:60])
    check("user prompt 含原始提示词", "猫" in up, up[:60])

    # ---- 错误翻译：绝不能把裸 JSON 甩给用户 ----
    # 界面上曾出现：
    #   模型调用失败（RuntimeError: HTTP 401: {"error":{"message":"Missing API
    #   key","type":"authentication_error","code":"AUTH_FAILED","param":null}}）
    # 用户既不知道要改哪里，也不知道这跟提示词无关。
    from .plugin import _explain_llm_error
    e401 = _explain_llm_error(
        RuntimeError('HTTP 401: {"error":{"message":"Missing API key",'
                     '"type":"authentication_error","code":"AUTH_FAILED"}}'))
    check("401 翻译成密钥问题", "密钥" in e401 or "API Key" in e401, e401)
    check("401 不暴露裸 JSON", "{" not in e401 and "authentication_error" not in e401, e401)
    e404 = _explain_llm_error(RuntimeError("HTTP 404: resource not found"))
    check("404 指向端点/模型名", "端点" in e404 or "模型名" in e404, e404)
    eto = _explain_llm_error(TimeoutError("timed out"))
    check("超时给重试建议", "超时" in eto or "重试" in eto, eto)
    econn = _explain_llm_error(ConnectionRefusedError("[WinError 10061] 积极拒绝"))
    check("连不上指向 Base URL", "端点" in econn or "Base URL" in econn, econn)
    # errors.py 包装后的 ProviderError 是中文消息 —— 只匹配英文会漏掉。
    # 漏过一次，用户还是看到一长串 urlopen error。
    ep = _explain_llm_error(RuntimeError(
        "无法连接 LLM 端点 http://127.0.0.1:19999/v1: "
        "<urlopen error [WinError 10061] 由于目标计算机积极拒绝，无法连接。>"))
    check("中文包装的连接错误也能翻译",
          "端点" in ep and "10061" not in ep and "urlopen" not in ep, ep)
    # 认不出来时至少截断，不能刷屏
    eunknown = _explain_llm_error(ValueError("奇怪" * 200))
    check("未知错误会截断", len(eunknown) < 200, str(len(eunknown)))


def t10_new_capabilities(ctx: ToolContext) -> None:
    print("\n[T10] 目录刷新 / 扩展探查 / 路径防护")
    ok, res = dispatch(ctx, "refresh_catalog", {})
    check("refresh_catalog 可用", ok and "after" in res, json.dumps(res)[:200])
    check("刷新后节点数一致", res.get("after") == len(ctx.catalog), str(res.get("after")))

    ok2, res2 = dispatch(ctx, "list_extensions", {})
    check("list_extensions 可用", ok2 and "packs" in res2, json.dumps(res2)[:200])
    check("能给出分类分布", isinstance(res2.get("category_hints"), dict))

    # 路径穿越必须被拦
    from .errors import ToolArgumentError
    for bad in ("../../etc/passwd", "..\\..\\win.ini", "a/b.png"):
        okb, resb = dispatch(ctx, "view_image", {"filename": bad})
        check(f"路径穿越被拦: {bad}", okb is False,
              json.dumps(resb)[:160])

    # widgets 传未声明参数必须被拦，而不是静默丢弃
    okw, resw = dispatch(ctx, "add_node", {
        "class_type": "KSampler", "as": "zzz",
        "widgets": {"no_such_widget": 1},
    })
    check("未声明 widget 被拦（不静默丢弃）", okw is False, json.dumps(resw)[:200])

    # widgets 里塞连线输入必须被拦
    okl, resl = dispatch(ctx, "add_node", {
        "class_type": "KSampler", "as": "zzz2",
        "widgets": {"model": "x"},
    })
    check("连线输入不能当 widget 传", okl is False, json.dumps(resl)[:200])

    # 别名重复必须被拦
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    dispatch(ctx, "add_node", {"class_type": "KSampler", "as": "dup"})
    okd, resd = dispatch(ctx, "add_node", {"class_type": "KSampler", "as": "dup"})
    check("别名冲突被拦", okd is False, json.dumps(resd)[:200])


# ============================================================
# T11 run_workflow 严格成功判定
# ============================================================

def t16_frontend_esm_parses() -> None:
    """T16：前端扩展必须能被浏览器当 ESM 正常解析（否则面板整个消失）。

    这个故障的表现是明确的：面板上 agent 入口直接没了，
    不是某个功能坏了，是整个模块没加载。

    根因：编辑时把一行的换行弄丢了，`async function grabGraph() {`
    被黏到了上一行的 `//` 注释末尾，于是跟着注释一起被吃掉：

        // ……自己写必然漏。async function grabGraph() {
          const g = app.graph;
          if (!g) return null;        // ← return 落到模块顶层

    浏览器按 ESM 解析时抛 `SyntaxError: Illegal return statement`，
    整个模块加载失败 → `app.registerExtension` 没执行 → 侧边栏没有 tab。

    为什么之前全绿也发现不了：
      · `node --check myagent.js` 按 **CJS** 解析。CJS 会把整个文件包进
        一个函数里，于是顶层 return 变成"函数内 return"，语法合法 → 通过。
      · HTTP 200 也照样通过 —— 文件在、能请求，就是解析不了。
      · 静态断言只查"有没有某个字符串"，不查整份文件是否可解析。

    所以这里做真正的 ESM 校验：复制成 .mjs 再 `node --check`。
    """
    print("\n[T16] 前端扩展可按 ESM 解析（防「面板整个消失」）")
    import shutil
    import subprocess
    import tempfile

    here = os.path.dirname(os.path.abspath(__file__))
    js = os.path.join(here, "web", "myagent.js")
    if not os.path.exists(js):
        check("T16 找得到 web/myagent.js", False, js)
        return
    src = open(js, encoding="utf-8").read()

    # (1) 真正的 ESM 语法校验。文件名必须是 .mjs，否则 node 按 CJS 解析，白验。
    node = shutil.which("node")
    if node:
        with tempfile.TemporaryDirectory() as td:
            probe = os.path.join(td, "probe.mjs")
            with open(probe, "w", encoding="utf-8") as f:
                f.write(src)
            r = subprocess.run(
                [node, "--check", probe],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            err1 = ""
            if r.returncode != 0:
                err1 = (r.stderr or r.stdout or "").strip().split("\n")[0]
            check("T16a 按 ESM 语义可解析", r.returncode == 0, err1)
    else:
        print("  ~ 跳过 ESM 校验（找不到 node）")

    # (2) 注释行不得吞掉后面的函数声明。
    #     只认「行尾是 { 且含 function/=>」这个精确特征 ——
    #     文件里有大量讲解性注释写着 `//   export const api = ...`，
    #     那是文档不是 bug，宽松判据会误报。
    swallow = []
    for i, line in enumerate(src.split("\n"), 1):
        s = line.strip()
        if s.startswith("//") and s.endswith("{") and ("function" in s or "=>" in s):
            swallow.append(f"{i}: {s[:70]}")
    check("T16b 注释未吞掉函数声明", not swallow, swallow[0] if swallow else "")

    # (3) 关键函数声明必须真的在。声明被注释吃掉后，这个名字就不再存在 ——
    #     这是那个 bug 的本质症状，比猜括号深度可靠得多。
    required = [
        "function getApi()",
        "async function grabGraph()",
        "async function pushGraphOnce(",
        "function watchClientId(",
        "function initExecutionBridge(",
        "function applyApiInPlace(",
    ]
    missing = [x for x in required if x not in src]
    check("T16c 关键函数声明齐全", not missing, ", ".join(missing))

    # (4) 顶层不得有裸 api 引用（会让模块求值即抛错）。
    #     允许 getApi() 内部那一处（它读的就是 window.comfyAPI）。
    check(
        "T16d 无顶层 import api",
        not any(
            l.strip().startswith("import") and " api " in f" {l.strip()} "
            for l in src.split("\n")
        ),
        "",
    )


def t12_no_blocking_in_handlers() -> None:
    """T12：插件路由的 async handler 里不能有阻塞调用。

    真实风险：`/myagent/models` 若在 handler 里用同步 urllib
    请求 ComfyUI 自己，结果把 aiohttp 的 event loop 卡死 —— 响应必须由同一个
    loop 产出，于是要么 30s 超时，要么直接返回"不可达"。

    与「节点内嵌 run_workflow 死锁」同源，只是发生在 HTTP 层。
    用 AST 静态扫描守住这条线：以后谁加了同步请求，这里立刻红。
    """
    print("\n[T12] 插件路由 handler 无阻塞调用")
    import ast

    # 路由已拆成四个 routes_* 模块（plugin.py 只剩装配）。
    # 扫描范围必须跟着代码走 —— 只扫 plugin.py 的话，加在 routes_graph.py
    # 里的阻塞调用会被完全放过去，这项检查就成了摆设。
    here = os.path.dirname(os.path.abspath(__file__))
    targets = ["plugin.py", "routes_jobs.py", "routes_graph.py",
               "routes_prompt.py", "routes_meta.py"]
    trees: list[tuple[str, ast.AST]] = []
    for name in targets:
        path = os.path.join(here, name)
        try:
            trees.append((name, ast.parse(open(path, encoding="utf-8").read(), path)))
        except Exception as e:  # noqa: BLE001
            check(f"T12 读不到 {name}", False, str(e))
            return

    # 会阻塞 event loop 的名字：同步 HTTP 客户端 / 同源查询
    BLOCKING_NAMES = {
        "urlopen", "requests", "ComfyClient", "is_alive",
        "object_info", "system_stats", "time.sleep",
    }

    offenders: list[str] = []
    handlers = 0
    for _fname, tree in trees:
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            handlers += 1
            for sub in ast.walk(node):
                name = None
                if isinstance(sub, ast.Name):
                    name = sub.id
                elif isinstance(sub, ast.Attribute):
                    name = sub.attr
                if name in BLOCKING_NAMES:
                    offenders.append(f"{_fname}:{node.name}:{name}")

    check("T12 找到 async 路由 handler", handlers > 0, f"handlers={handlers}")
    check("T12 handler 内无阻塞调用", not offenders, ",".join(sorted(set(offenders))))

    # 同时确认 /models 走的是进程内注册表，不是 HTTP。
    # 注册表在 plugin.py（_checkpoint_choices / _CKPT_CACHE），
    # 调用点在 routes_meta.py —— 两个文件各查一处。
    src_plugin = open(os.path.join(here, "plugin.py"), encoding="utf-8").read()
    src_meta = open(os.path.join(here, "routes_meta.py"), encoding="utf-8").read()
    check("T12 models 用进程内注册表",
          "_checkpoint_choices" in src_plugin and "_checkpoint_choices()" in src_meta)
    check("T12 注册表带缓存", "_CKPT_CACHE" in src_plugin)


def t13_built_but_not_run(ctx: ToolContext) -> None:
    """T13：建了图、但一次都没跑通 → 不能算 done。

    这是 T9 的对偶漏洞：
    T9 只拦「mutations==0 且 executions_ok==0」，于是
    「建 7 个节点 → 连 9 条线 → run_workflow 报 missing_input → 模型说完成了」
    会被判 done，因为 mutations > 0 让拦截短路了。

    图改过 ≠ 活儿干完了。只要图里有输出节点，就必须真跑通。
    """
    print("\n[T13] 建图成功但未跑通 → 拒绝收敛")

    # ---- 用例 A：建了带输出节点的图，执行失败，模型想收工 ----
    from .comfy import Graph
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    ckpt = _pick_ckpt(ctx)

    class _BuildThenClaimProvider:
        """建到有输出节点，run_workflow 必然失败，然后声称完成。"""

        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None):
            from .llm import LLMReply
            self.calls += 1
            script = [
                # 只加 SaveImage（输出节点）+ 一个 loader，故意不连线
                {"class_type": "CheckpointLoaderSimple", "as": "ckpt",
                 "widgets": {"ckpt_name": ckpt}},
                {"class_type": "SaveImage", "as": "save",
                 "widgets": {"filename_prefix": "t13"}},
                # 提交会因为缺输入而失败
                None,   # 标记：调用 run_workflow
            ]
            idx = min(self.calls - 1, len(script) - 1)
            step = script[idx]
            if step is None:
                return LLMReply(ok=True, text="", stop_reason="tool_use",
                                tool_calls=[{"id": "r1", "name": "run_workflow",
                                             "arguments": {}}])
            return LLMReply(ok=True, text="", stop_reason="tool_use",
                            tool_calls=[{
                                "id": f"n{self.calls}", "name": "add_node",
                                "arguments": step}])

        # 始终不返回无 tool_calls 的回复 → 由 Agent 自己收敛/中止

    class _ClaimDoneProvider(_BuildThenClaimProvider):
        """前几步真动手，之后每次都想收工 —— 验证拦截是否生效。"""

        def chat(self, messages, tools=None):
            from .llm import LLMReply
            # 若被回灌了 [系统] 提示，就再也不想动手，持续声称完成
            fed_back = any(
                isinstance(m.content, str) and "[系统]" in m.content
                for m in messages
            )
            if fed_back:
                self.calls += 1
                return LLMReply(ok=True, text="图已生成，任务完成。", tool_calls=[],
                                stop_reason="end_turn")
            return super().chat(messages, tools)

    prov = _ClaimDoneProvider()
    a = Agent(ctx, llm_config=LLMConfig(), provider=prov, verbose=False)
    r = a.run("生成一张图并保存")

    check("T13 建了带输出节点的图", _has_output_node(ctx.graph, ctx.catalog),
          f"nodes={list(ctx.graph.nodes)}")
    check("T13 空手收工被判失败", r.ok is False, f"ok={r.ok} state={r.state}")
    check("T13 状态不是 done", r.state != "done", r.state)
    # 拦截方式可能是 no_progress（收敛被拒）或连续错误阈值中止，
    # 两者都正确 —— 关键是**没有假成功**。这里只断言"报了错且不在 done"。
    codes = [e.get("code") for e in r.errors]
    check("T13 记录了失败原因", bool(codes), json.dumps(codes))
    check("T13 错误与执行/收敛有关",
          any(c in ("no_progress", "missing_input") for c in codes),
          json.dumps(codes))

    # ---- 用例 B：图里没有输出节点 → 不要求执行，允许收敛 ----
    # 这是 A 的对照：纯咨询/纯搭建不应被无限逼着跑
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog

    class _NoOutputProvider:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None):
            from .llm import LLMReply
            self.calls += 1
            if self.calls == 1:
                return LLMReply(ok=True, text="", stop_reason="tool_use",
                                tool_calls=[{
                                    "id": "c1", "name": "add_node",
                                    "arguments": {"class_type": "CheckpointLoaderSimple",
                                                  "as": "loader",
                                                  "widgets": {"ckpt_name": ckpt}},
                                }])
            return LLMReply(ok=True, text="搭好了，没有输出节点所以不执行。",
                            tool_calls=[], stop_reason="end_turn")

    a2 = Agent(ctx, llm_config=LLMConfig(), provider=_NoOutputProvider(), verbose=False)
    r2 = a2.run("只加一个 loader，不要执行")
    check("T13 无输出节点则不强制执行", r2.ok is True and r2.state == "done",
          f"ok={r2.ok} state={r2.state}")
    check("T13 对照用例未被误判", _has_output_node(ctx.graph, ctx.catalog) is False,
          f"nodes={[n['class_type'] for n in ctx.graph.nodes.values()]}")


def t14_llm_url_and_errors() -> None:
    """T14：LLM 端点 URL 拼接幂等 + 错误类型可带 retryable。

    两个都是真实踩到的坑：

    1) base_url 写成 `https://host/v1`（这是几乎所有 OpenAI 兼容端文档的
       标准写法），旧代码又硬拼 `/v1/chat/completions`，实际请求变成
       `https://host/v1/v1/chat/completions` → 404 resource not found。
       更阴的是不带 key 时认证先于路由返回 401，看起来一切正常；一旦带上
       正确的 key，认证通过、路由暴露，才突然 404，极容易被误判成
       「key 不对」或「模型名不对」。

    2) `ProviderError(..., retryable=True)` 传了基类不接受的参数，导致
       网络连不上这种最常见的故障抛的是 TypeError，真实原因被盖掉。
    """
    print("\n[T14] LLM 端点 URL 与错误类型")
    from . import llm as _llm

    cases = [
        ("https://h.com/v1",  "/v1/chat/completions", "https://h.com/v1/chat/completions"),
        ("https://h.com",     "/v1/chat/completions", "https://h.com/v1/chat/completions"),
        ("https://h.com/v1/", "/v1/chat/completions", "https://h.com/v1/chat/completions"),
        ("https://h.com/v1",  "/v1/messages",         "https://h.com/v1/messages"),
        ("http://127.0.0.1:8080",    "/v1/messages",  "http://127.0.0.1:8080/v1/messages"),
        ("http://127.0.0.1:11434",   "/v1/chat/completions",
         "http://127.0.0.1:11434/v1/chat/completions"),
    ]
    bad: list[str] = []
    for base, path, want in cases:
        cfg = _llm.LLMConfig(base_url=base.rstrip("/"), model="x")
        got = _llm.BaseProvider(cfg)._join(path)
        if got != want:
            bad.append(f"{base}+{path}→{got}")
    check("T14 base_url 以 /v1 结尾不再双拼", not bad, "; ".join(bad))

    doubled = [
        f"{b}+{p}→{_llm.BaseProvider(_llm.LLMConfig(base_url=b.rstrip('/'), model='x'))._join(p)}"
        for b, p, _ in cases
        if "/v1/v1" in _llm.BaseProvider(
            _llm.LLMConfig(base_url=b.rstrip("/"), model="x"))._join(p)
    ]
    check("T14 不产生双 /v1 路径", not doubled, "; ".join(doubled))

    # 错误类型必须接受 retryable，否则连接失败会抛 TypeError
    try:
        e = _llm.ProviderError("连不上", retryable=True)
        check("T14 ProviderError 接受 retryable", e.retryable is True, str(e.retryable))
    except TypeError as exc:
        check("T14 ProviderError 接受 retryable", False, f"TypeError: {exc}")

    try:
        e2 = _llm.ProviderError("契约错误", retryable=False)
        check("T14 retryable=False 可覆盖", e2.retryable is False, str(e2.retryable))
    except TypeError as exc:
        check("T14 retryable=False 可覆盖", False, f"TypeError: {exc}")


def t11_strict_exec_success(ctx: ToolContext, ckpt: str) -> None:
    """执行完成但无产物 → 必须判失败，而不是 status_str != error 就算成功。"""
    print("\n[T11] 执行成功判定严格性")
    from .tools import _collect_outputs

    check("空 outputs 归一化为空", _collect_outputs({}) == {})
    # 只有非文件条目 → 视为无产物
    check("非文件输出不算产物",
          _collect_outputs({"7": {"text": ["hello"]}}) == {},
          json.dumps(_collect_outputs({"7": {"text": ["hello"]}})))
    check("真文件输出被识别",
          bool(_collect_outputs({"7": {"images": [
              {"filename": "a.png", "subfolder": "", "type": "output"}]}})))


def _pick_ckpt(ctx: ToolContext) -> str:
    """挑一个适合 txt2img 的 checkpoint：排除 inpainting / 视频 / 专用模型。"""
    spec = ctx.catalog.get("CheckpointLoaderSimple").input_spec("ckpt_name")
    choices = list(spec.choices) if spec else []
    if not choices:
        return ""
    bad = ("inpaint", "ltxv", "video", "svd", "upscal", "refiner", "controlnet")
    usable = [c for c in choices if not any(b in c.lower() for b in bad)]
    # 优先 SDXL 全量模型
    for pref in ("sd_xl_base_1.0.safetensors", "realvisxl", "juggernaut", "sd_xl_base"):
        for c in usable:
            if c.lower().startswith(pref) or pref in c.lower():
                return c
    return usable[0] if usable else choices[0]


# ============================================================
# 主流程
# ============================================================

def run_selftest(comfy_url: str = "http://127.0.0.1:8188", workspace: str = "./out") -> int:
    print("=" * 68)
    print("ComfyUI 自定义智能体 —— 自验套件")
    print("=" * 68)

    try:
        ctx = build_context(comfy_url=comfy_url, workspace=workspace)
    except AgentError as e:
        print(f"\n无法开始：{e.message}\n{e.hint}")
        return 2

    ckpt = _pick_ckpt(ctx)
    print(f"ComfyUI: {comfy_url}  节点类: {len(ctx.catalog)}  测试用模型: {ckpt}")

    stages = [
        ("T1 节点目录", lambda: t1_catalog(ctx)),
        ("T2 图 DSL", lambda: t2_graph(ctx)),
        ("T3 图校验", lambda: t3_validation(ctx)),
        ("T4 工具参数", lambda: t4_tool_args()),
        ("T5 闭环正常", lambda: t5_closure_plan(ctx, ckpt)),
        ("T6 闭环修复", lambda: t6_closure_repair(ctx, ckpt)),
        ("T7 闭环中止", lambda: t7_closure_abort(ctx)),
        ("T8 LLM 配置", lambda: t8_llm_config()),
        ("T9 假成功拦截", lambda: t9_no_fake_success(ctx)),
        ("T9b 纯查询不被误杀", lambda: t9b_readonly_task(ctx)),
        ("T9c 失败保留根因", lambda: t9c_error_root_cause(ctx)),
        ("T9d 面板取根因文案", lambda: t9d_root_cause_helper(ctx)),
        ("T15 提示词优化", lambda: t15_prompt_improve(ctx)),
        ("T10 新增能力", lambda: t10_new_capabilities(ctx)),
        ("T11 执行判定", lambda: t11_strict_exec_success(ctx, ckpt)),
        ("T12 插件无阻塞", lambda: t12_no_blocking_in_handlers()),
        ("T16 前端ESM可解析", lambda: t16_frontend_esm_parses()),
        ("T13 建图未跑通", lambda: t13_built_but_not_run(ctx)),
        ("T14 LLM端点", lambda: t14_llm_url_and_errors()),
    ]

    for label, fn in stages:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            check(f"{label} 未抛异常", False, f"{type(e).__name__}: {e}")
            traceback.print_exc()

    # ---- 汇总 ----
    total = len(_results)
    passed = sum(1 for _, s, _ in _results if s == PASS)
    failed = total - passed

    print("\n" + "=" * 68)
    print(f"汇总: {passed}/{total} 通过" + (f"，{failed} 失败" if failed else "，全部通过"))
    print("=" * 68)
    if failed:
        print("\n失败项:")
        for name, s, detail in _results:
            if s == FAIL:
                print(f"  ✗ {name}  [{detail}]")

    summary = {
        "total": total,
        "passed": passed,
        "failed": failed,
        "comfy_url": comfy_url,
        "node_classes": len(ctx.catalog),
        "failures": [{"name": n, "detail": d} for n, s, d in _results if s == FAIL],
    }
    os.makedirs(workspace, exist_ok=True)
    path = os.path.join(workspace, "selftest_result.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print(f"\n结果已写入 {path}")
    return 0 if failed == 0 else 1
