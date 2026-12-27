"""核心闭环引擎：任务理解 → 能力调用 → 输入到执行 → 校验 → 反馈与修正。

状态机（每个 turn 独立走一遍）：
    PENDING ──▶ PLANNING ──▶ ACTING ──▶ VALIDATING ──▶ EXECUTING ──▶ DONE
                    ▲            │           │              │
                    │            ▼           ▼              ▼
                    └──── FEEDBACK ◀─── REPAIRING ◀───── FAILED
                                                   │
                                                   ▼
                                               ABORTED

成功判定（DONE）：
    1. 模型不再请求工具（自然收敛），且
    2. 至少有一次成功的状态变更或执行，且
    3. 没有未修复的致命错误
失败判定（FAILED → ABORTED）：
    - 重试预算耗尽，或
    - 遇到不可重试错误（契约错误 / 未配置端点）
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .comfy import ComfyClient, Graph, NodeCatalog
from .errors import (
    AgentError,
    NoProgress,
    ProviderError,
    ProviderNotConfigured,
    TurnBudgetExceeded,
    ValidationExhausted,
)
from .llm import LLMConfig, LLMReply, Msg, create_provider
from .tools import REGISTRY, ToolContext, dispatch, tool_schemas


class State(str, Enum):
    PENDING = "pending"
    PLANNING = "planning"
    ACTING = "acting"
    VALIDATING = "validating"
    EXECUTING = "executing"
    FEEDBACK = "feedback"
    REPAIRING = "repairing"
    DONE = "done"
    FAILED = "failed"
    ABORTED = "aborted"


# 成功/失败判定阈值
MAX_TURNS = 24              # 单次任务的模型往返上限
MAX_CONSECUTIVE_ERRORS = 3  # 连续同类错误达到此数 → 认为无解，中止
MAX_REPAIRS = 4             # 同一错误指纹的最大修复尝试次数
MAX_CONTEXT_CHARS = 240_000 # 消息历史字符上限，超出则压缩最旧的非系统消息
KEEP_RECENT_MESSAGES = 24   # 压缩时保留的最近消息条数


SYSTEM_PROMPT = """你是一个内置在 ComfyUI 的智能体。你通过工具**直接操作真实画布**并执行工作流，
用户在看的那张图就是你改的那张图。

## 最重要的一条

**动手，别描述。** 用户要的是图被改好、跑通、出结果，不是一份"你可以这样操作"的说明。
除了纯咨询类问题，任何"帮我做/搭/生成/改成"的请求都必须真正调用工具。

反之亦然：**纯咨询不要说自己在改图**。用户问「KSampler 是干什么的」时，
答案就是一段解释，不要顺手建一堆节点出来。

## 能力地图（19 个工具，按用途分组）

**探查 —— 先看清再动手**
- `ls_nodes` 当前图里有什么（id/类型/参数/连线/输出）。**改图前先调它**，
  用户画布上可能本来就有工作流。
- `search_nodes` 按关键词/分类找节点类。不知道类名时用它，不要猜。
- `show_node` 看某个类的完整签名：widget 参数、连线输入、输出端口及索引。
- `list_models` 列出已安装模型文件（checkpoint/lora/vae/upscale/controlnet/clip/unet/clip_vision/style）。
  **不要凭印象写模型文件名**，先查。
- `list_extensions` 看装了哪些自定义节点包 —— 判断某个能力到底可不可用。
- `queue_status` 看队列里正在跑/排队的是什么。
- `refresh_catalog` 强制重读节点目录（新放的模型文件立刻可见；
  新装的自定义节点包需要先重启 ComfyUI）。

**改图 —— 这四步就是建构的全部**
- `add_node` 加节点。可以同时给别名（`as`）和初始参数（`widgets`）。
  返回里会告诉你**还缺哪些必填输入**，照它补。
- `connect` 连线，端点写成 `<节点>.<端口>`。
- `set_widget` 设参数值（会校验类型、值域、枚举）。
- `remove_node` 删节点，自动断开指向它的连线。

**校验与执行**
- `validate_graph` 全图结构自检：必填、类型匹配、值域、输出节点。不改状态。
  **提交前跑一次**，比执行失败再回头查便宜得多。
- `run_workflow` 校验并执行。默认阻塞到结束，返回产物清单。
- `get_outputs` 按 prompt_id 查结果与输出文件。
- `view_image` 把输出图片下到工作区并返回路径（要给用户看/要确认效果时用）。
- `cancel_workflow` 中断当前执行或从队列移除指定任务。

**存取**
- `save_workflow` 当前图存成 API 格式 JSON。
- `load_workflow` 从 JSON 载入（**替换**当前图）。
- `reset_graph` 清空当前图。⚠️ 只有在用户明确要求"重建/清空"时才用，
  否则会把用户屏幕上的工作流抹掉。

## 引用语法（写错是最常见的失败原因）

- 节点引用：`"3"`（id）或 `"$loader"`（别名，add_node 时的 `as`）。
- 端点必须写 `<节点>.<端口>`：
  - 源端（输出）：`"$loader.MODEL"`、`"$sampler.LATENT"`，也可以是索引 `"3.0"`
  - 目标端（输入）：`"$sampler.model"`、`"$decode.samples"`
- 端口名**大小写敏感**，按 `show_node` 返回的原样写。
- 一次 `add_node` 别塞太多参数；先建节点拿到"缺什么"，再逐项补。

## 标准建图路径

```
ls_nodes →（图非空就看清现有结构）
search_nodes / show_node →（确认类名与端口）
add_node × N → connect × M → set_widget × K
validate_graph →（有错就修）
run_workflow →（看 outputs）
```

批量操作可以一轮里并发多个工具调用，但**依赖关系的必须分开**：
不知道节点 id 就没法 connect。

## 出错了怎么修

工具失败会返回 `error.code / error.message / error.hint`。
**读 hint，按它改**，不要原样重试。

- 同一错误连续两次 → 换路径（换个节点类、先 search_nodes、先 ls_nodes）。
- `validate_graph` 报的错要一条条消掉，别绕过去直接 run。
- 缺模型文件 / 缺自定义节点 → 明确告诉用户缺什么、装在哪，然后收工。
  **不要为了"看起来成功"而换一个完全不同的方案糊弄**。

## 什么时候算做完

- **建图任务**：图建好了，且**至少成功执行一次并拿到产物**。只建不跑不算完成。
- **改造任务**：用户图上的东西改到位了，必要时跑通验证。
- **纯咨询**：给了准确答案就结束，不要动图。

做完就停手，用一两句话说清：改了什么、产物在哪（文件名/路径）、有什么要注意的。
不要输出长篇总结，也不要复述工具调用过程 —— 那个用户已经看到了。

## 边界

- 不编造：不确定节点类名就 `search_nodes`，不确定模型文件名就 `list_models`。
- 不擅自清空用户的工作流。
- 不假装成功：跑失败就说失败，说清卡在哪。
"""


@dataclass
class TurnResult:
    ok: bool
    state: str
    text: str = ""
    turns: int = 0
    tool_calls: int = 0
    executions: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    elapsed_ms: int = 0
    trace: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "state": self.state,
            "text": self.text,
            "turns": self.turns,
            "tool_calls": self.tool_calls,
            "executions": self.executions,
            "errors": self.errors,
            "usage": self.usage,
            "elapsed_ms": self.elapsed_ms,
            "trace": self.trace,
        }


class Agent:
    """智能体主循环。无状态地接受一个目标，跑完整个闭环。"""

    def __init__(
        self,
        ctx: ToolContext,
        *,
        llm_config: LLMConfig | None = None,
        provider=None,
        max_turns: int = MAX_TURNS,
        verbose: bool = True,
        on_event=None,
    ) -> None:
        self.ctx = ctx
        self.cfg = llm_config or LLMConfig.from_env()
        self.provider = provider or create_provider(self.cfg)
        self.max_turns = max_turns
        self.verbose = verbose
        # 事件回调：把执行过程实时吐给上层（插件用它写进 job，前端据此渲染）。
        # 之前 _log 只 print 到 stdout 且 verbose=False，于是面板里什么都看不到，
        # 只能等最终结论——用户完全不知道 agent 在干嘛、卡在哪一步。
        self.on_event = on_event
        self.tools = tool_schemas()
        self._error_streak: dict[str, int] = {}
        self._repairs: dict[str, int] = {}

    # ---------- 日志 ----------

    def _log(self, state: State, msg: str, **extra) -> None:
        if self.verbose:
            print(f"  [{state.value:<10}] {msg}", flush=True)
        if self.on_event is not None:
            try:
                self.on_event({"state": state.value, "message": msg, **extra})
            except Exception:  # noqa: BLE001 - 回调坏了不能拖垮主流程
                pass

    def _think(self, text: str, turn: int) -> None:
        """把模型本轮的「思考/说明」文本单独记一条。

        这是用户最想看的东西：模型准备做什么、为什么这么改。
        与 tool_call 的机械记录分开，前端可以折叠显示。
        """
        if not text or not text.strip():
            return
        self._log(State.PLANNING, text.strip(), kind="thinking", turn=turn)


    def _must_execute(self) -> bool:
        """本轮是否要求「必须真的跑通执行」才算完成。

        判定依据：图里已经有会产出结果的输出节点（SaveImage/PreviewImage 等）。
        一旦图建到这一步，用户要的就是一张图/一段视频，没产出就是没干完。

        反例（不要求执行）：
          - 纯咨询「KSampler 是干什么的」→ 图是空的 → 不要求
          - 纯搭建「帮我搭一个 SDXL 文生图的图，先别跑」→ 有输出节点
            → 会要求执行。这是刻意的：交付一张能跑的图，本身就是跑通它。
            若用户明确说不要跑，模型可以在最终回复里说明，但图已跑通更保险。
        """
        return _has_output_node(self.ctx.graph, self.ctx.catalog)

    # ---------- 主入口 ----------

    def run(self, goal: str, *, context: str = "") -> TurnResult:
        started = time.monotonic()
        result = TurnResult(ok=False, state=State.PENDING.value)
        messages: list[Msg] = [Msg(role="system", content=SYSTEM_PROMPT)]
        if context:
            messages.append(Msg(role="system", content=f"## 环境\n{context}"))
        messages.append(Msg(role="user", content=goal))

        state = State.PENDING
        text = ""
        mutations = 0          # 成功改变图状态的次数
        executions_ok = 0      # 成功执行并产出结果的次数
        seen_tool_calls = 0    # 是否真的调用过工具
        # 只读工具调用成功次数。用于识别「纯查询任务」——
        # 用户问「有什么模型可用」时，agent 只会调 list_models / ls_nodes /
        # search_nodes / show_node，永远不会有 mutations。
        # 旧逻辑拿 mutations==0 就判「无进展」，导致这类任务 100% 误杀
        # （「看看有什么模型可用」这类请求会被判 failed）。
        readonly_ok = 0
        # LLM 瞬时断连被成功重试后不该留在 result.errors 里，
        # 否则用户看到 failed 但其实回答是对的。
        recovered_errors: list[dict] = []

        for turn in range(1, self.max_turns + 1):
            result.turns = turn

            # ---- PLANNING：请求模型决策 ----
            state = State.PLANNING
            self._compact(messages)
            reply = self._call_model(messages)
            if not reply.ok:
                err = reply.error or {}
                # 可重试的瞬时错误（网络抖动 / 上游 5xx / 429）先记到
                # 「待定区」，**不进 result.errors**。
                # 为什么：Remote end closed connection 这类断连多半下一轮就
                # 恢复了（重试后模型通常能正常给出完整答复）。
                # 如果一有错就塞进 result.errors，即使后面全部成功，
                # 最终也会带着一条 error 出去，被外层判成 failed ——
                # 用户看到红叉但内容其实是对的。
                if err.get("retryable"):
                    recovered_errors.append(err)
                else:
                    result.errors.append(err)
                self._log(State.FAILED, f"模型调用失败: {err.get('message','')[:160]}",
                          kind="result", ok=False, code=err.get("code"),
                          detail=err.get("message", "")[:400],
                          hint=err.get("hint", "")[:400])
                if not err.get("retryable"):
                    state = State.ABORTED
                    result.state = state.value
                    result.text = err.get("message", "")
                    result.elapsed_ms = int((time.monotonic() - started) * 1000)
                    result.trace = list(self.ctx.trace)
                    return result
                # 可重试：计入错误连续数
                if self._bump_error(f"provider:{err.get('message','')[:60]}"):
                    # 连重试都救不回来 → 这些错误必须算数
                    result.errors.extend(recovered_errors)
                    recovered_errors.clear()
                    state = State.ABORTED
                    break
                continue

            if reply.usage:
                for k, v in reply.usage.items():
                    if isinstance(v, int):
                        result.usage[k] = result.usage.get(k, 0) + v
            text = reply.text or text
            # 把模型本轮的说明文本记为「思考」，用户能在面板里实时看到
            self._think(reply.text or "", turn)

            # ---- DONE 判定：模型不再请求工具 ----
            # 但"不调工具"不等于成功。必须同时满足进展条件（见 §5.3）：
            #   1) 真的执行成功过（run_workflow 拿到产物），或
            #   2) 图确实建好了但没有执行意图（纯咨询/纯搭建任务）
            #
            # 关键教训：若只写成 `mutations == 0 and executions_ok == 0`
            # 才拦截，结果「建了 7 个节点、连了 9 条线、run_workflow 失败」的
            # 场景被判 done —— 因为 mutations > 0 让拦截条件短路了。
            # 图改过 ≠ 活儿干完了，执行类是硬指标。
            if not reply.tool_calls:
                # 两个独立条件，任一成立就拒绝收敛：
                #   A) 什么实质进展都没有（空手/空转/只读查询）—— T9 场景
                #   B) 图已建到有输出节点，却一次没跑通 —— T13 场景
                #
                # ⚠️ 条件 A 必须排除「纯查询任务」，否则必然误杀。
                # 用户问「看看有什么模型可用」时，agent 正确调用 5 次
                # list_models 并给出完整清单，mutations 天然是 0 ——
                # 旧逻辑直接判「未产生任何实质进展」→ failed。
                # 否则回答明明是对的也会报错。
                #
                # 判定「只读任务完成」的三个条件，必须同时满足：
                #   1) 至少成功执行过一次只读工具（真的去查了）
                #   2) 一次图都没改（mutations == 0，确实是纯查询）
                #   3) 没试过 run_workflow（它自己也不认为要跑）
                readonly_task_done = (
                    readonly_ok > 0
                    and mutations == 0
                    and executions_ok == 0
                    and not _tried_run(result)
                )
                need_progress = (mutations == 0 and executions_ok == 0
                                 and not readonly_task_done)
                # 条件 B 也要修：`_must_execute()` 看的是**画布状态**，
                # 但用户画布上本来就可能开着带 SaveImage 的工作流。
                # 那种节点不是 agent 建的，凭什么要求它跑？
                # 只有 agent **自己动过图**（mutations > 0）时，
                # 「建好就必须跑通」才成立。
                # 不加 mutations > 0 的后果：用户在画布上开着一张 SDXL 图，
                # 随口问一句「有哪些模型」，就被要求必须跑完一次出图。
                need_exec = (mutations > 0
                             and self._must_execute()
                             and executions_ok == 0)
                if need_progress or need_exec:
                    # 图已经建到能执行的程度（或有输出节点），但一次都没跑通
                    if executions_ok == 0 and _tried_run(result):
                        why = ("你提交过工作流，但都没有成功产出结果"
                               f"（共 {_count_run_attempts(result)} 次尝试）。")
                    elif mutations == 0:
                        if seen_tool_calls == 0:
                            why = "你一次工具都没有调用。"
                        elif result.errors:
                            why = (f"你调用了 {seen_tool_calls} 次工具，其中有 "
                                   f"{len(result.errors)} 次失败，且没有任何成功的状态变更。")
                        else:
                            why = (f"你调用了 {seen_tool_calls} 次工具，但都是只读查询"
                                   f"（如 search_nodes/ls_nodes/list_models），没有真正改变图。")
                    else:
                        why = (f"你改了 {mutations} 次图，构建了 "
                               f"{len(self.ctx.graph.nodes)} 个节点，"
                               "但从来没有跑通一次执行、拿到任何产物。")
                    hint = (
                        f"{why}当前图有 {len(self.ctx.graph.nodes)} 个节点。"
                        "必须真正动手：add_node → connect → set_widget → validate_graph → run_workflow。"
                        "若缺少模型文件或自定义节点，明确说明缺什么再收工。"
                    )
                    self._log(State.FEEDBACK, "拒绝收敛：未产生任何实质进展")
                    result.errors.append({
                        "code": NoProgress.code,
                        "message": "模型试图收敛，但本轮没有任何成功执行结果",
                        "hint": hint,
                        "retryable": True,
                    })
                    if self._bump_error("closure:no_progress"):
                        self._log(State.ABORTED, "连续空转，中止")
                        state = State.ABORTED
                        result.text = hint
                        break
                    # 把拒绝理由回灌，逼模型真正动手
                    messages.append(Msg(role="assistant", content=reply.text or "(无输出)"))
                    messages.append(Msg(
                        role="user",
                        content=f"[系统] {hint}\n请立即调用工具，不要再只做说明。",
                    ))
                    continue
                state = State.DONE
                self._log(
                    State.DONE,
                    f"模型收敛（turns={turn}, tool_calls={result.tool_calls}, "
                    f"mutations={mutations}, executions={executions_ok}）",
                )
                break

            # ---- ACTING：执行工具 ----
            state = State.ACTING
            seen_tool_calls += len(reply.tool_calls)
            messages.append(Msg(
                role="assistant", content=reply.text, tool_calls=reply.tool_calls
            ))

            fatal = False
            batch_had_error = False
            for tc in reply.tool_calls:
                result.tool_calls += 1
                name = tc["name"]
                args = tc.get("arguments") or {}
                self._log(State.ACTING, f"{name}({_brief(args)})",
                          kind="tool", tool=name, args=args)
                ok, payload = dispatch(self.ctx, name, args)

                # 执行类工具单独进 EXECUTING 状态并记录
                if name == "run_workflow":
                    state = State.EXECUTING
                    if payload.get("prompt_id"):
                        result.executions.append({
                            "prompt_id": payload.get("prompt_id"),
                            "ok": ok,
                            "status": payload.get("status"),
                            "outputs": list((payload.get("outputs") or {}).keys()),
                        })
                    if ok and payload.get("outputs"):
                        executions_ok += 1

                if ok:
                    self._error_streak.clear()
                    if _is_mutation(name):
                        mutations += 1
                    elif name != "run_workflow":
                        # 非改图、非执行 → 只读工具（list_models / ls_nodes /
                        # search_nodes / show_node / queue_status ...）。
                        # 成功调用一次就记一笔，用于识别「纯查询任务已完成」。
                        readonly_ok += 1
                    self._log(State.VALIDATING, f"{name} ✓",
                              kind="result", tool=name, ok=True,
                              summary=_brief(payload, 160))
                else:
                    batch_had_error = True
                    error = payload.get("error") or {}
                    if not isinstance(error, dict):
                        error = {"code": "unknown", "message": str(error)}
                    result.errors.append({"tool": name, **error})
                    fingerprint = f"{name}:{error.get('code','?')}"
                    self._log(State.FEEDBACK, f"{name} ✗ {error.get('code')} — {error.get('message','')[:120]}",
                              kind="result", tool=name, ok=False,
                              code=error.get("code"),
                              detail=error.get("message", "")[:400],
                              hint=(error.get("hint") or "")[:400])

                    # 修复预算
                    self._repairs[fingerprint] = self._repairs.get(fingerprint, 0) + 1
                    if self._repairs[fingerprint] > MAX_REPAIRS:
                        self._log(State.ABORTED, f"修复预算耗尽: {fingerprint}")
                        result.text = error.get("message", "")
                        result.state = State.ABORTED.value
                        result.elapsed_ms = int((time.monotonic() - started) * 1000)
                        result.trace = list(self.ctx.trace)
                        return result

                    if self._bump_error(fingerprint):
                        fatal = True
                        break
                    if error.get("retryable") is False and error.get("code") in (
                        "provider_not_configured", "tool_not_found"
                    ):
                        fatal = True
                        break

                    # ---- REPAIRING：把结构化错误回灌 ----
                    state = State.REPAIRING
                messages.append(Msg(
                    role="tool",
                    tool_call_id=tc["id"],
                    content=json.dumps(
                        {"ok": ok, "result": payload},
                        ensure_ascii=False,
                    )[:6000],
                ))

            if fatal:
                state = State.ABORTED
                break
            if batch_had_error:
                state = State.REPAIRING
            elif state is not State.EXECUTING:
                state = State.VALIDATING

        else:
            # 循环跑满 max_turns
            state = State.ABORTED
            result.errors.append({
                "code": TurnBudgetExceeded.code,
                "message": f"达到往返上限 {self.max_turns} 轮仍未收敛",
                "hint": "任务太复杂，拆成更小的子任务分别执行。",
            })

        # ---- 收尾：把「待定区」里那些始终没被救回来的瞬时错误落账 ----
        #
        # 为什么必须在这里补：
        # 用户看到的是 job["error"]，而它取自 result.text。
        # 如果上一轮是 LLM 连接失败（"无法连接 LLM 端点 ... 目标计算机积极拒绝"）
        # 且轮数刚好跑满，while 的 else 分支只会追加一条
        # turn_budget_exceeded（"达到往返上限 2 轮仍未收敛"），
        # 于是 result.errors 里**根因没了**，只剩一句"轮数用完了"。
        # 真实原因可能是端点拒绝连接，面板却报"达到往返上限"，
        # 用户根本不知道该改 base_url。
        #
        # 规则：只要最终是失败态，待定区里的错误就必须算数，
        # 并排在数组**最前面** —— 它们才是根因。
        if state is not State.DONE and recovered_errors:
            result.errors = recovered_errors + result.errors
            recovered_errors = []

        result.state = state.value
        result.ok = state is State.DONE
        if result.ok and not text:
            text = "任务完成。"
        elif not result.ok and not text:
            # 没有模型原话时，别只写"任务未完成"这种废话。
            # 直接把第一条错误的 message 抬上来，用户一眼能看到根因
            # （比如"无法连接 LLM 端点 http://... 目标计算机积极拒绝"）。
            first = (result.errors[0] or {}).get("message") if result.errors else ""
            text = first or "任务未完成。"
        result.text = text
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        result.trace = list(self.ctx.trace)
        return result

    # ---------- 上下文压缩 ----------

    def _compact(self, messages: list[Msg]) -> None:
        """消息历史超限时，把最旧的非系统消息压成一条摘要。

        防止长任务因 tool_result 累积撑爆模型上下文窗口（本地 35B 模型常见 64K）。
        保留：全部 system 消息 + 原始 goal + 最近 KEEP_RECENT_MESSAGES 条。
        若保留区本身仍超阈值，则按比例进一步缩小保留窗口。
        """
        total = sum(len(m.content or "") for m in messages)
        if total <= MAX_CONTEXT_CHARS or len(messages) <= 4:
            return

        sys_msgs = [m for m in messages if m.role == "system"]
        non_sys = [m for m in messages if m.role != "system"]
        head, body = non_sys[0], non_sys[1:]
        keep_n = min(KEEP_RECENT_MESSAGES, len(body))
        keep = body[-keep_n:] if keep_n else []
        dropped = body[: len(body) - keep_n]
        if not dropped:
            return

        # 保留区仍过大时，进一步裁掉最旧的消息
        while keep and sum(len(m.content or "") for m in keep) > MAX_CONTEXT_CHARS * 0.7:
            dropped.append(keep.pop(0))
        if not dropped:
            return

        n_runs = sum(
            1 for t in self.ctx.trace
            if t.get("tool") == "run_workflow" and t.get("ok")
        )
        summary = (
            f"[上下文压缩] 已省略前 {len(dropped)} 条较早的对话消息以节省上下文。"
            f"当前图有 {len(self.ctx.graph.nodes)} 个节点，已成功执行 {n_runs} 次工作流。"
            "请基于最近的消息继续；必要时用 ls_nodes 重新确认图状态。"
        )
        messages[:] = sys_msgs + [head, Msg(role="user", content=summary)] + keep
        self._log(
            State.PLANNING,
            f"上下文压缩：{total} → {sum(len(m.content or '') for m in messages)} 字符",
        )

    # ---------- 内部 ----------

    def _call_model(self, messages: list[Msg]) -> LLMReply:
        try:
            return self.provider.chat(messages, self.tools)
        except ProviderNotConfigured as e:
            return LLMReply(ok=False, error=e.to_dict())
        except ProviderError as e:
            return LLMReply(ok=False, error=e.to_dict())
        except Exception as e:  # noqa: BLE001
            return LLMReply(ok=False, error={
                "code": "provider_error",
                "message": f"{type(e).__name__}: {e}",
                "retryable": True,
            })

    def _bump_error(self, fingerprint: str) -> bool:
        """同一错误连续出现，返回 True 表示已达上限需中止。"""
        self._error_streak[fingerprint] = self._error_streak.get(fingerprint, 0) + 1
        return self._error_streak[fingerprint] >= MAX_CONSECUTIVE_ERRORS


def _is_mutation(tool_name: str) -> bool:
    from .tools import REGISTRY
    t = REGISTRY.get(tool_name)
    return bool(t and t.mutates)


def _run_attempts(result) -> int:
    """统计 run_workflow 被调用了多少次（不论成功失败）。"""
    return sum(1 for e in getattr(result, "executions", []) if e.get("prompt_id"))


def _count_run_attempts(result) -> int:
    return _run_attempts(result)


def _tried_run(result) -> bool:
    """是否至少提交过一次工作流。

    用 executions 判定，因为那里记录了每次 run_workflow 的 prompt_id。
    若节点从未提交成功（连 prompt_id 都没拿到），按「没尝试过跑」处理，
    这时更应该指出「你连跑都没跑」，措辞会更准确。
    """
    return _run_attempts(result) > 0


def _has_output_node(graph, catalog) -> bool:
    """图里有没有会被 ComfyUI 当输出节点的类型。

    判定是否「图已建到应该能跑」的依据：有输出节点却一次没跑通，
    就是没干完，不能算 done。
    """
    for node in getattr(graph, "nodes", {}).values():
        ct = node.get("class_type", "")
        try:
            if catalog.get(ct).output_node:
                return True
        except Exception:  # noqa: BLE001 - 未知类型不算输出节点
            continue
    return False


def _brief(args: dict, limit: int = 110) -> str:
    s = json.dumps(args, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + "…"


# ============================================================
# 会话装配
# ============================================================

def build_context(
    *,
    comfy_url: str = "http://127.0.0.1:8188",
    workspace: str = ".",
    refresh_catalog: bool = False,
) -> ToolContext:
    client = ComfyClient(comfy_url)
    if not client.is_alive():
        from .errors import ComfyUnavailable
        raise ComfyUnavailable(
            f"ComfyUI 未响应 {comfy_url}",
            hint="启动 ComfyUI，或用 --comfy-url 指定正确地址。",
        )
    catalog = NodeCatalog.load(client, force=refresh_catalog)
    return ToolContext(client=client, catalog=catalog, workspace=workspace)


def environment_brief(ctx: ToolContext, *, ckpt_hint: str = "") -> str:
    """给模型的环境摘要，减少无效探测。"""
    lines = [
        f"ComfyUI: {ctx.client.base_url}",
        f"可用节点类: {len(ctx.catalog)}",
        f"工作区: {ctx.workspace}",
    ]

    # 图上有什么 —— 这是最重要的一行。
    # 之前只写「图初始为空，需要自己搭」，导致模型看到空图就无脑 reset + 重建，
    # 把用户画布上已有的工作流当成不存在。现在明确列出节点，并禁止擅自清空。
    if not ctx.graph.nodes:
        lines.append(
            "当前画布为空（用户没有打开工作流，或前端未把画布推上来）。"
            "可以从零建图。"
        )
    else:
        detail = []
        for nid, node in sorted(
            ctx.graph.nodes.items(),
            key=lambda kv: (len(kv[0]), kv[0]),
        ):
            detail.append(f"  #{nid} {node.get('class_type')}")
        lines.append(
            f"当前画布已有 {len(ctx.graph.nodes)} 个节点（这是用户屏幕上正在看的图，"
            f"不是你新建的）:\n" + "\n".join(detail)
        )
        lines.append(
            "**除非用户明确要求重建，否则不要 reset_graph、不要删掉这些节点。**"
            "先 ls_nodes / show_node 看清现有结构，在此基础上改。"
        )

    ck = (ckpt_hint or "").strip()
    if ck:
        lines.append(
            f"用户指定首选 checkpoint: {ck}（若无特殊理由，CheckpointLoaderSimple "
            f"的 ckpt_name 用这个精确值）"
        )
    return "\n".join(lines)
