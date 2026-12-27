"""画布状态与回写。

**这一层管什么**

ComfyUI 后端不知道「用户打开了什么工作流」—— 画布只存在于浏览器内存里。
所以本模块维护一份进程内的画布快照，并提供两条路：

    前端 POST /myagent/graph  ──► _GRAPH（快照 + 版本号 + 指纹）
    agent 改完图               ──► _enqueue_apply_frame（回写帧队列）
                              ──► 前端 GET /myagent/graph/apply 拉走逐帧重放

**为什么要独立成模块**

画布状态是插件里最复杂的一块（多标签页版本互顶、任务运行期拒收推送、
回写帧被吞导致「没有实时连线」、水位线用常量导致只同步一刀），
单独成模块，改这一块时不必翻路由和任务池。

**线程模型**

`_GRAPH` 被 HTTP handler（event loop 线程）、agent 线程、Timer 线程同时读写，
所以**任何读写都必须持 `STATE_LOCK`**。唯一的例外是单次 dict 的赋值/读取
（CPython 下原子），但即便如此也不要依赖它 —— 版本号 + 内容必须成对更新。

⚠️ 注意 `_GRAPH` 是**模块级可变对象**，不是重新绑定的名字。
   外部（含测试）通过 `graph_state._GRAPH["x"] = ...` 就地修改是安全的；
   但 monkeypatch 本模块的函数（如 `_publish_graph_if_changed`）时，
   **调用方必须走模块属性**（`graph_state._publish_graph_if_changed(...)`），
   不能写 `from .graph_state import _publish_graph_if_changed` 后直接调用 ——
   那样拿到的是绑定时的函数对象，补丁打不上。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any

# 当前画布快照。ComfyUI 后端不知道「用户打开了什么」，只能由前端推上来。
#   prompt        API 格式 {"6": {"class_type":..., "inputs":{...}}}
#   ui            litegraph 格式（有 pos/size/widgets_values），用于回绘
#   version       内容变化时才 +1（同内容重复推不涨，防多标签页互顶）
#   apply_version 后端改图后 +1，前端轮询发现变化就重绘
# 全局状态锁。
#
# `_JOBS` 与 `_GRAPH` 共用**同一把**锁。这两份状态由同一条线程链
# （emit → tick → publish）串联读写，拆成两把锁会引入
# 「拿到 A 锁时 B 是否还一致」的新问题。
STATE_LOCK = threading.Lock()

_GRAPH: dict[str, Any] = {
    "prompt": {},
    "ui": None,
    "version": 0,
    "updated_at": 0.0,
    "apply_version": 0,
    # 最近一帧的回写内容（保留给外部脚本/旧前端读，不再是唯一存储位）。
    "apply_payload": None,
    # ★ 回写帧队列（「实时连线」的关键）
    #
    # 为什么不能只有 apply_payload 一个格子：
    #   agent 一次 reply 常返回 5-10 个 tool_calls，几十毫秒内就跑完。
    #   后端一次回写就把 apply_payload **覆盖**成最新状态 → 前端 200ms 后
    #   来拉的时候只看得到最后一帧，中间那些「节点一个个出现、线一条条
    #   连上」的帧全被吞了。用户看到的就是「突然整张图出现」。
    # 改成队列后，每一帧都有独立 version，前端按 version 从小到大逐帧取走
    #   → 画布上真的能看到线在一条条长出来。
    # 每帧都是**全量快照**（Graph.to_api() 的输出），不是增量 —— 因为
    #   前端 applyApiInPlace 是幂等的、只连「还没连对」的边，
    #   按顺序喂全量快照的效果正好就是「逐条连线」，不需要写增量协议。
    "apply_frames": [],
    # 上次推送内容的 sha256 指纹。相同就不递增 version。
    # 多标签页场景必需：否则两个页面会把版本号互相顶高，形成推送死循环。
    "prompt_digest": None,
    # 任务开始时载入的 API 图基线。任务结束拿它判断 agent 到底改没改。
    # 不能拿 _GRAPH["prompt"] 比 —— 那是前端原样输出，带 _meta 等私有字段，
    # 和 to_api() 的结果永远不相等，会导致「没改也回写」。
    "loaded_api": None,
    # 前端浏览器的 /ws clientId。agent 提交时用它做 client_id，
    # 执行事件才会定向发给浏览器（见「运行期事件」那节长注释），
    # 从而激活 ComfyUI 原生节点高亮与进度条 —— 这是「运行在画布内可见」的关键。
    # 为空时退回自己的独立 id，能力降级但不报错（可能是首次加载还没握手）。
    "client_id": "",
}

# 帧队列上限。一次任务最多约 2 帧/秒（0.45s 节流），跑 60 秒也就 130 帧；
# 256 足够覆盖，超出就丢最旧的（前端反正也追不上那么多）。
# 必须有上限：agent 跑飞时（比如死循环改图）不能把内存吃光。
_MAX_APPLY_FRAMES = 256


def _enqueue_apply_frame(api_graph: dict) -> int:
    """把一个**全量快照**推进回写队列，返回它对应的 version。

    调用方必须持有 STATE_LOCK。抽成函数是因为有三个写入点：搭建期节流回写、
    收尾强制回写、以及外部脚本的 POST /graph/apply。
    """
    ver = _GRAPH.get("apply_version", 0) + 1
    _GRAPH["apply_version"] = ver
    frames = _GRAPH.get("apply_frames")
    if frames is None:
        frames = []
        _GRAPH["apply_frames"] = frames
    # 带上入队时间戳：验证脚本要看「帧之间的真实时间间隔」，
    # 只看前端采样时刻会把「同时拉到多帧」误判成「没有间隔」。
    frames.append({"version": ver, "prompt": api_graph, "t": time.time()})
    if len(frames) > _MAX_APPLY_FRAMES:
        del frames[: len(frames) - _MAX_APPLY_FRAMES]
    _GRAPH["apply_payload"] = {"format": "api", "prompt": api_graph}
    return ver

def _publish_graph_if_changed(ctx, loaded_n: int, emit,
                              consumed_ver: int = -1,
                              quiet: bool = False) -> bool:
    """把 agent 改过的图回写给前端画布。

    quiet=True 时不发「画布已更新」事件 —— 搭建过程中的节流回写每 0.45 秒
    就一次，每次都往时间线塞一条会把真正的进展冲掉。

    **难点：API 格式没有坐标。**
    /prompt 用的 API 格式只有 class_type + inputs，没有 pos/size，
    直接丢给前端 loadGraphData 会让所有节点堆在原点（全叠在一起）。

    优先交给官方 `app.loadApiJson(prompt)` 处理（前端 payload 带 `format:
    "api"`）：它会 createNode、把 inputs 里非连线的值写进对应的 widget、
    用 `i.connect()` 建连线，最后 `arrange()` 自动排版。这是唯一能保证
    **widget 值与 agent 实际执行参数一致**的路径。

    手写的 `_merge_ui` 只作为兜底（老前端没有 loadApiJson 时）。它保留
    旧 widgets_values，意味着 agent 改了 seed 之后画布仍显示旧值 ——
    能看，但会误导，所以不作为首选。

    返回是否真的产生了新的 apply_version（供节流逻辑判断要不要刷新水位线）。
    """
    from .comfy import Graph

    try:
        current = ctx.graph.to_api()
    except Exception:  # noqa: BLE001
        return False

    n_now = len([k for k, v in current.items()
                 if isinstance(v, dict) and v.get("class_type")])

    # 判断「agent 到底改没改」必须拿同一形态的东西比。
    # 踩过：原来拿 current 跟 _GRAPH["prompt"] 比，但后者是前端 graphToPrompt
    # 的原样输出，带 _meta / 各种前端私有字段，而 current 是 to_api() 洗过的，
    # 两者永远不相等 → 每次任务都判「改了」→ 什么都没动也会回写重绘画布。
    # 正确做法：跟「任务开始时从画布载入的那份 API 图」比。
    with STATE_LOCK:
        prev_loaded = _GRAPH.get("loaded_api")
    if prev_loaded is not None and prev_loaded == current:
        return False
    if prev_loaded is None:
        # 老路径兜底：没有记录载入基线时，只能按节点数粗判
        if n_now == loaded_n:
            with STATE_LOCK:
                prev = _GRAPH.get("prompt") or {}
            if prev == current:
                return False

    with STATE_LOCK:
        # 竞态保护：任务跑的时候用户可能已经切到别的工作流了（前端 3s 推一次）。
        # 如果快照版本在这之后又涨了，说明画布已经不是我们载入的那张，
        # 此时回写会把用户切走的图强行覆盖回来。宁可丢弃这次回写。
        cur_ver = _GRAPH.get("version", 0)
        if cur_ver != consumed_ver:
            # ⚠️ 版本变了**不等于**画布被换掉了。
            #
            # 踩过：浏览器标签页 / curl 把**同一张图**推上来，内容指纹没变、
            # 但（老逻辑里）version 照样 +1 → 这里判「图被换了」→ agent 的
            # 每一帧回写全被静默丢弃，任务跑完了画布还是空的。
            # 现在 /graph 已经加了「运行期拒收」+「指纹相同不递增版本」，
            # 但历史版本号可能已经被顶高了（任务提交那一瞬间的窗口期）。
            # 所以这里再看一眼内容：如果当前图跟载入基线还是同一张，
            # 说明只是版本号涨了、画布没换 —— 应该继续回写。
            with STATE_LOCK:
                cur_prompt = _GRAPH.get("prompt") or {}
            same_canvas = False
            if prev_loaded is not None:
                try:
                    same_canvas = (
                        hashlib.sha256(
                            json.dumps(cur_prompt, sort_keys=True,
                                       ensure_ascii=False).encode("utf-8")
                        ).hexdigest()[:32]
                        == hashlib.sha256(
                            json.dumps(prev_loaded, sort_keys=True,
                                       ensure_ascii=False).encode("utf-8")
                        ).hexdigest()[:32])
                except Exception:  # noqa: BLE001
                    same_canvas = False
            if same_canvas:
                # 画布内容确实没变，只是版本号被顶高了：以当前版本为新基线继续
                cur_ver = _GRAPH.get("version", cur_ver)
            else:
                return False
        _GRAPH["prompt"] = current
        _GRAPH["updated_at"] = time.time()
        _GRAPH["version"] = cur_ver + 1
        # 同步内容指纹，否则前端把这张图推回来时会因为「指纹没变」而
        # 不递增 version，看起来像推送被吞掉了。
        try:
            _GRAPH["prompt_digest"] = hashlib.sha256(
                json.dumps(current, sort_keys=True,
                           ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:32]
        except Exception:  # noqa: BLE001
            _GRAPH["prompt_digest"] = None

    # 首选：直接把 API 格式交给前端，由 app.loadApiJson 全权处理。
    # 兜底：手写合并（保住旧坐标，但 widget 值可能是旧的）。
    #
    # 注意走 _enqueue_apply_frame 而不是直接覆盖 apply_payload：
    # 覆盖会让前端「一次只拿到最新帧」，中间那些节点逐个出现、连线逐条连上
    # 的帧全被吞掉 —— 这就是用户说的「没有实时连线」。
    with STATE_LOCK:
        _enqueue_apply_frame(current)

    if not quiet:
        try:
            emit({"state": "done",
                  "message": f"画布已更新：{n_now} 个节点（已同步到界面）",
                  "kind": "note"})
        except Exception:  # noqa: BLE001
            pass
    return True

# ============================================================
# 搭建过程实时回写（节流）
# ============================================================
#
# 用户要求「搭建与运行统一在同一画布：执行过程中实时同步画布布局和元素状态」。
# 原来的实现只在任务**结束后**回写一次（见 _run_job 末尾），搭建期间画布
# 一动不动 —— 用户只能读文字流水，看不到图在被改。
#
# 为什么不能「每次改图就回写」：
#   一轮任务动几十次图（add_node / connect / set_widget 各算一次），
#   每次回写都会让前端 disconnect 再 reconnect 全部连线，
#   → 画布闪成幻灯片，且 UI 线程被占满导致拖拽都卡。
#
# 所以做**节流 + 内容去重**：
#   · 至少间隔 _PUBLISH_MIN_GAP 秒才真正推一次
#   · 内容与上次推出的完全一致就直接跳过（不做无意义的重绘）
#   · 定时器合并：间隔内的多次改动只在最后一次生效，不排队

_PUBLISH_MIN_GAP = 0.45        # 两次回写之间的最小间隔（秒）
_PUBLISH_TIMER_LOCK = threading.Lock()


class _GraphPublisher:
    """搭建期节流回写器。

    **必须在 agent 线程里被调用**（挂在 emit 上）。原因是 `ctx.graph` 只有
    agent 线程在改；从定时器线程去读 `to_api()` 可能读到改了一半的图，
    轻则丢失节点，重则抛出并污染任务状态。

    ⚠️ 水位线（consumed_ver）必须是**可变的**。
    踩到过：一开始用任务开始时的 canvas_ver 常量传给 _publish_graph_if_changed。
    第一次回写成功后 _GRAPH["version"] 变成 canvas_ver+1，
    第二次进 _publish 就命中「版本不一致 ⇒ 用户切走了图 ⇒ 丢弃」，
    于是**整个任务只同步了一刀**，后面的改动全部静默丢失。
    正确做法：每次自己推送成功，就把水位线跟着 agent 推高的版本走一步。
    这样「版本 != 水位线」依然能识别出**别人**（前端推图）动了画布。
    """

    def __init__(self, ctx, emit, consumed_ver: int, loaded_n: int) -> None:
        self.ctx = ctx
        self.emit = emit
        self.consumed_ver = consumed_ver
        self.loaded_n = loaded_n
        self.last_at = 0.0
        self.last_digest = ""
        self.pushes = 0            # 实际回写次数（诊断用）
        self.skipped = 0           # 被节流/去重挡下的次数（诊断用）
        # 被节流挡下的「还有改动没推出去」标记。
        # 见 tick() 里的 trailing 补偿说明 —— 没有这个标记，一次密集
        # 建图只会推出第一帧，用户看到的是「画布一片空白 → 突然整张图」。
        self.pending = False

    def _digest(self) -> str:
        try:
            cur = self.ctx.graph.to_api()
        except Exception:  # noqa: BLE001
            return ""
        try:
            return hashlib.sha256(
                json.dumps(cur, sort_keys=True,
                           ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:32]
        except Exception:  # noqa: BLE001
            return ""

    def tick(self, *, force: bool = False) -> None:
        """有改动且过了最小间隔才推。force=True 无视间隔（阶段边界用）。

        ⚠️ **必须有 trailing 补偿**（self.pending）。
        踩过的坑：agent 一轮 reply 里常常一次返回 5-10 个 tool_calls
        （见 mock_llm 的 batch 逻辑，真实模型也一样贪心），而 emit 是
        逐条同步调用的 —— 第一个 tool 成功后 tick() 真的推了一帧，
        后面 7 个全落在 0.45s 窗口内，一律 `skipped += 1; return`。
        更致命的是：**这 7 个之后再没有触发点**（下一轮 LLM 调用可能要
        好几秒），于是整个搭建期只推出了第一帧。
        用户看到的现象就是「画布一直空着，任务结束时整张图一次性冒出来」
        —— 也就是「没有实时连线」。
        正确做法：被节流挡掉时置 pending=True，并把「那一刀」延后到
        间隔到期时补推，保证**最后一帧一定会出去**。
        这里用 threading.Timer 而不是自己起循环线程：ComfyUI 进程退出时
        daemon 线程不会拖住关闭，代价也可忽略（一次任务几个 Timer）。
        """
        now = time.time()
        wait = _PUBLISH_MIN_GAP - (now - self.last_at)
        if not force and wait > 0:
            self.skipped += 1
            # 预约一次补推（已有的定时器不重复排，靠 pending 去重）
            self._schedule_trailing(wait)
            return
        d = self._digest()
        if not d:
            return
        if d == self.last_digest and not force:
            self.skipped += 1
            return
        if _publish_graph_if_changed(self.ctx, self.loaded_n, self.emit,
                                     self.consumed_ver, quiet=True):
            self.last_at = now
            self.last_digest = d
            self.pushes += 1
            self.pending = False
            # 自己推的，水位线同步跟上；否则下一次会被误判成「别人改了图」
            with STATE_LOCK:
                self.consumed_ver = _GRAPH.get("version", self.consumed_ver)

    def _schedule_trailing(self, delay: float) -> None:
        """在 delay 秒后补推一次（若期间没有别的推送成功过）。

        必须从**独立线程**回调，但读图是危险的（ctx.graph 只有 agent
        线程在改）。所以这里的 Timer 只做一件事：调 tick()，而 tick()
        内部第一件事就是检查 pending —— 也就是说补推依然依赖 tick 自己
        的 serialize 时机。为避免读到改了一半的图，_digest / to_api 出错
        时静默放弃（下一帧会补上），绝不抛出污染任务。
        """
        if self.pending:
            # 已经排过一次了，别重复排（否则密集 tick 会排出几十个 Timer）
            return
        self.pending = True

        def _fire() -> None:
            if not self.pending:
                return
            try:
                self.tick(force=True)
            except Exception:  # noqa: BLE001 - 补推失败不能影响任务
                self.pending = False

        t = threading.Timer(max(0.05, delay + 0.02), _fire)
        t.daemon = True
        t.start()


def _graph_mutation_names() -> tuple[str, ...]:
    """会改变图结构的工具名。用作节流回写的触发条件。

    不在这里的工具（list_models / search_nodes / run_workflow ...）不会改图，
    触发回写纯属浪费带宽。新增改图工具时记得同步这里 —— 漏了不会报错，
    只是那一步的画布变化要等下一刀才看得到。
    """
    return (
        "add_node", "remove_node", "connect", "set_widget",
        "reset_graph", "load_workflow",
    )


_GRAPH_MUTATION_NAMES_SET = frozenset(_graph_mutation_names())

# ============================================================
# 运行期事件：为什么要「借用浏览器的 clientId」
# ============================================================
#
# ⚠️ 这一节的前提与直觉相反，来自 ComfyUI 源码，务必保留说明。
#
# 直觉：执行事件是广播给所有 /ws 客户端的，前端订阅一下就能高亮。
# 事实：**不是广播**。
#   execution.py:518  server.send_sync("executing", {...}, server.client_id)
#   server.py:1501    send_json(sid 非空) 只发给 self.sockets[sid] 这一个
#   execution.py:758  server.client_id = run.client_id（提交该 prompt 的客户端）
# 所以 agent 用自己的 local-agent-<pid> 提交时，浏览器一个执行事件都收不到，
# 画布上就是「点运行 → 一片死寂 → 突然出图」。
#
# 反过来的坑（server.py:340）：
#   sid = request.query.get("clientId");  if sid: self.sockets.pop(sid, None)
# 同一个 clientId 再连一次会把旧 socket 顶掉。所以后端**绝不能**用浏览器的
# clientId 自己开 ws 去抢 —— 那会把用户界面踢失联。
#
# 正解：前端把自己的 clientId 随画布一起推上来，agent 提交时用它作为
# client_id。事件于是直达浏览器，ComfyUI 原生就会：
#   · 高亮当前执行节点（executing）
#   · 画节点进度条（progress / progress_state）
#   · 更新输出节点的预览图（executed）
# 全部是官方实现，不用我们自绘，也就不会和官方视觉打架、不会闪烁。
#
# 面板这条链路（时间线文字）由前端在收到同批事件时顺手写入，
# 后端不再重复开 ws（既省依赖，也避免抢占）。

def _merge_ui(base_ui, api: dict) -> dict:
    """把 API 格式的图合并进前端 ui 格式，尽量保住原坐标。

    ui 格式（litegraph）关键字段：
      {"nodes": [{"id":6,"type":"CheckpointLoaderSimple","pos":[x,y],
                  "size":[w,h],"widgets_values":[...]}],
       "links": [[link_id, from_node, from_slot, to_node, to_slot, type]], ...}

    策略：
      - 节点按 id 匹配：ui 里有就保留 pos/size，只更新 type/widgets_values
      - ui 里没有的新节点：按网格排布（每行 4 个，间距 320x220）
      - 连线按 API 的 inputs 重建（API 的 ["6", 0] → link）
    """
    nodes_out: list[dict] = []
    links_out: list[list] = []

    old_nodes: dict[str, dict] = {}
    if isinstance(base_ui, dict):
        # 前端可能把 ui 包在 workflow 里
        wf = base_ui.get("workflow") if "workflow" in base_ui else base_ui
        if isinstance(wf, dict):
            for nd in wf.get("nodes") or []:
                if isinstance(nd, dict) and nd.get("id") is not None:
                    old_nodes[str(nd["id"])] = nd

    # 决定每个节点的位置
    def slot_pos(idx: int) -> list[int]:
        col, row = idx % 4, idx // 4
        return [80 + col * 320, 80 + row * 220]

    link_id = 1
    # 按数字 id 排序，让布局稳定（每次跑结果一致，不会跳来跳去）
    try:
        ordered = sorted(
            api.items(),
            key=lambda kv: (0, int(kv[0])) if str(kv[0]).isdigit() else (1, 0),
        )
    except Exception:  # noqa: BLE001
        ordered = list(api.items())

    for idx, (nid, spec) in enumerate(ordered):
        if not isinstance(spec, dict) or not spec.get("class_type"):
            continue
        old = old_nodes.get(str(nid)) or {}
        nd = {
            "id": int(nid) if str(nid).isdigit() else idx + 1,
            "type": spec["class_type"],
            "pos": old.get("pos") or slot_pos(idx),
            "size": old.get("size") or [300, 130],
            "flags": old.get("flags") or {},
            "order": old.get("order", idx),
            "mode": old.get("mode", 0),
            "inputs": [],
            "outputs": [],
            "properties": old.get("properties") or {},
        }
        # widgets_values 是位置数组，顺序必须和节点定义一致。
        # 我们不知道顺序，所以保留旧值；新节点留空，由前端按默认值补。
        if "widgets_values" in old:
            nd["widgets_values"] = old["widgets_values"]
        nodes_out.append(nd)

    # 重建连线：API inputs 里的 ["6", 0] 表示「节点 6 的第 0 号输出」
    by_id = {str(n["id"]): n for n in nodes_out}
    for nid, spec in ordered:
        if not isinstance(spec, dict):
            continue
        target = by_id.get(str(nid))
        if not target:
            continue
        for key, val in (spec.get("inputs") or {}).items():
            if (isinstance(val, (list, tuple)) and len(val) == 2
                    and isinstance(val[0], (str, int))
                    and isinstance(val[1], int)):
                src = by_id.get(str(val[0]))
                if not src:
                    continue
                # 目标槽位索引：用输入顺序近似（litegraph 允许这样）
                slot = len(target["inputs"])
                target["inputs"].append({"name": key, "type": "*", "link": link_id})
                src["outputs"].append({"name": "", "type": "*",
                                       "links": [link_id], "slot_index": val[1]})
                links_out.append([link_id, src["id"], val[1],
                                  target["id"], slot, "*"])
                link_id += 1

    out = {
        "nodes": nodes_out,
        "links": links_out,
        "groups": (base_ui or {}).get("groups", []) if isinstance(base_ui, dict) else [],
        "config": {},
        "extra": {},
        "version": 0.4,
    }
    return {"workflow": out}
