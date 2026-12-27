"""工具注册表：智能体可调用的全部能力。

每个工具都是纯函数式契约：
  - `params_schema` 声明入参（JSON Schema 子集），供 LLM 与校验器共用
  - `handler(ctx, **kwargs)` 返回 (ok: bool, payload: dict)
  - 失败不抛异常，返回 ok=False + error 结构，让闭环能读错误并修正

这是"输入 → 执行 → 校验 → 反馈"闭环里唯一能改变世界的那一层。
"""
from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .comfy import ComfyClient, Graph, NodeCatalog
from .errors import (
    AgentError,
    ToolArgumentError,
    ToolNotFound,
    TypeMismatch,
    UnknownWidget,
)


# ============================================================
# 上下文
# ============================================================

@dataclass
class ToolContext:
    """工具执行所需的全部外部依赖。一次会话共享一个实例。"""
    client: ComfyClient
    catalog: NodeCatalog
    graph: Graph = field(default_factory=Graph)
    workspace: str = "."
    last_prompt_id: str = ""
    last_outputs: dict = field(default_factory=dict)
    trace: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        # 让图能解析输出端口名
        self.graph._catalog = self.catalog


# ============================================================
# 工具定义
# ============================================================

@dataclass
class Tool:
    name: str
    description: str
    params_schema: dict
    handler: Callable[..., tuple[bool, dict]]
    mutates: bool = False     # 是否改变图/世界状态
    # 外部参数名 → handler 形参名的映射（用于 from/to 等保留字）
    arg_alias: dict = field(default_factory=dict)

    def openai_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.params_schema,
            },
        }

    def call_kwargs(self, clean: dict) -> dict:
        """把外部参数名换成 handler 的真实形参名。"""
        if not self.arg_alias:
            return clean
        return {self.arg_alias.get(k, k): v for k, v in clean.items()}


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": props,
        "required": required or [],
        "additionalProperties": False,
    }


def _s(desc: str, **extra) -> dict:
    d = {"type": "string", "description": desc}
    d.update(extra)
    return d


def _i(desc: str, **extra) -> dict:
    d = {"type": "integer", "description": desc}
    d.update(extra)
    return d


def _b(desc: str) -> dict:
    return {"type": "boolean", "description": desc}


# ---------- 参数校验 ----------

_TYPE_MAP = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def validate_args(tool: Tool, args: dict) -> dict:
    """严格校验入参：拒绝未声明字段、类型不符、缺必填。"""
    schema = tool.params_schema
    props: dict = schema.get("properties") or {}
    required: list[str] = schema.get("required") or []

    if not isinstance(args, dict):
        raise ToolArgumentError(
            f"{tool.name}: 参数必须是对象，收到 {type(args).__name__}",
            hint="把参数包在 {} 里。",
        )

    missing = [r for r in required if r not in args or args[r] is None]
    if missing:
        spec_parts = []
        for k in required:
            t = (props.get(k) or {}).get("type", "any")
            spec_parts.append("%s(%s)" % (k, t))
        raise ToolArgumentError(
            f"{tool.name}: 缺少必填参数 {', '.join(missing)}",
            hint="需要: " + ", ".join(spec_parts),
        )

    unknown = [k for k in args if k not in props]
    if unknown:
        raise ToolArgumentError(
            f"{tool.name}: 未知参数 {', '.join(unknown)}",
            hint=f"允许的参数: {', '.join(props)}",
        )

    clean: dict[str, Any] = {}
    for k, v in args.items():
        if v is None:
            continue
        expected = props[k].get("type")
        # type 可以是字符串，也可以是联合类型列表（如 ["string","integer"]）
        types = expected if isinstance(expected, list) else ([expected] if expected else [])
        if types:
            allowed = tuple(
                py for t in types for py in _TYPE_MAP.get(t, ())
            )
            # ⚠️ bool 是 int 的子类（isinstance(True, int) is True），
            # 所以联合类型 ["string","integer","number","boolean"] 里，
            # True 会先被 integer 的 isinstance 检查通过 —— 但这里必须
            # 反过来：**只有当联合类型里没有 boolean 时**，bool 才不能当数字用。
            # 之前写的是「遇到 integer/number 且值是 bool 就报错」，
            # 结果 set_widget(value=True) 直接失败：
            #   "set_widget.value: 需要 integer，收到 boolean"
            # 明明 schema 里 boolean 就是合法选项之一。
            # 正确逻辑：先看值能不能匹配某个具体类型（bool 只匹配 boolean）。
            matched = False
            for t in types:
                if t == "boolean":
                    if isinstance(v, bool):
                        matched = True
                        break
                    continue
                # 非 boolean 分支不接受 bool（否则 True 会被当成 1）
                if isinstance(v, bool):
                    continue
                if isinstance(v, _TYPE_MAP.get(t, ())):
                    matched = True
                    break
            if not matched:
                raise ToolArgumentError(
                    f"{tool.name}.{k}: 需要 {'/'.join(types)}，收到 {type(v).__name__}",
                )
        if "enum" in props[k] and v not in props[k]["enum"]:
            raise ToolArgumentError(
                f"{tool.name}.{k}: 值 {v!r} 不在 {props[k]['enum']}",
            )
        clean[k] = v
    return clean


# ============================================================
# 工具实现
# ============================================================

def t_search_nodes(ctx: ToolContext, query: str = "", limit: int = 15, category: str = "") -> tuple[bool, dict]:
    if category:
        hits = [
            s for s in ctx.catalog.search(category, limit=400)
            if category.lower() in s.category.lower()
        ][:limit]
    else:
        hits = ctx.catalog.search(query, limit=limit)
    return True, {
        "total_nodes": len(ctx.catalog),
        "count": len(hits),
        "results": [
            {
                "class_type": s.class_type,
                "category": s.category,
                "display_name": s.display_name,
                "outputs": [f"{t}/{n}" for t, n in s.outputs],
                "is_output_node": s.output_node,
            }
            for s in hits
        ],
        "hint": "" if hits else "换个关键词，或用 category 浏览（如 sampling、loaders）。",
    }


def t_show_node(ctx: ToolContext, class_type: str) -> tuple[bool, dict]:
    spec = ctx.catalog.get(class_type)
    return True, {
        "class_type": spec.class_type,
        "display_name": spec.display_name,
        "category": spec.category,
        "description": spec.description[:500],
        "is_output_node": spec.output_node,
        "widgets": [i.describe() for i in spec.inputs if i.kind == "widget"],
        "link_inputs": [
            {"name": i.name, "type": i.type_name, "required": i.required}
            for i in spec.inputs if i.kind == "link"
        ],
        "outputs": [
            {"index": i, "type": t, "name": n} for i, (t, n) in enumerate(spec.outputs)
        ],
    }


def t_ls_nodes(ctx: ToolContext) -> tuple[bool, dict]:
    g = ctx.graph
    out = []
    for nid, node in g.nodes.items():
        ct = node["class_type"]
        try:
            spec = ctx.catalog.get(ct)
            outs = [f"{i}:{t}" for i, (t, _) in enumerate(spec.outputs)]
            wnames = set(spec.widget_names())
        except AgentError:
            outs, wnames = [], set()
        inputs = node.get("inputs") or {}
        out.append({
            "id": nid,
            "class_type": ct,
            "widgets_set": {k: v for k, v in inputs.items()
                            if k in wnames and not isinstance(v, list)},
            "links": {k: f"{v[0]}.{v[1]}" for k, v in inputs.items()
                      if isinstance(v, list) and len(v) == 2},
            "outputs": outs,
        })
    aliases = {a: i for a, i in g.aliases.items()}
    return True, {"nodes": out, "aliases": aliases, "count": len(out)}


def t_add_node(
    ctx: ToolContext, class_type: str, as_: str = "", node_id: str = "", widgets: dict | None = None
) -> tuple[bool, dict]:
    spec = ctx.catalog.get(class_type)     # 未知名抛错

    # 提前校验初始参数名，避免静默丢弃（validate 阶段才丢会造成"设了却没生效"的假象）
    if widgets:
        declared = {i.name: i for i in spec.inputs}
        bad = [k for k in widgets if k not in declared]
        if bad:
            raise UnknownWidget(
                f"{class_type} 没有参数 {', '.join(bad)}",
                hint="可用参数: " + ", ".join(spec.widget_names())
                + ("；连线输入需用 connect 而非 widgets" if spec.link_names() else ""),
            )
        link_keys = [k for k in widgets if declared[k].kind == "link"]
        if link_keys:
            raise TypeMismatch(
                f"{class_type} 的 {', '.join(link_keys)} 是连线输入，不能作为 widgets 传值",
                hint="用 add_node 建节点，再用 connect 连上这些输入。",
            )

    nid = ctx.graph.add_node(
        class_type, as_=(as_ or None), node_id=(node_id or None), widgets=widgets
    )
    return True, {
        "node_id": nid,
        "class_type": class_type,
        "inputs_needed": [
            {"name": i.name, "kind": i.kind, "type": i.type_name, "required": i.required}
            for i in spec.inputs
            if i.required and i.name not in (widgets or {})
        ],
        "next": "用 connect 接必填的 link 输入，用 set_widget 补必填参数。",
    }


def t_remove_node(ctx: ToolContext, node: str) -> tuple[bool, dict]:
    nid = ctx.graph.resolve(node)
    ctx.graph.remove_node(nid)
    return True, {"removed": nid, "remaining": len(ctx.graph.nodes)}


def t_connect(ctx: ToolContext, from_: str, to: str, slot: int = -1) -> tuple[bool, dict]:
    # 立即做类型校验：尽早暴露错误，而不是攒到 validate_graph 才炸
    src_id, src_port = ctx.graph.parse_endpoint(from_)
    dst_id, dst_port = ctx.graph.parse_endpoint(to)

    dst_node = ctx.graph.nodes[dst_id]
    dst_spec = ctx.catalog.get(dst_node["class_type"])
    dst_ispec = dst_spec.input_spec(dst_port)
    if dst_ispec is None:
        raise UnknownWidget(
            f"{dst_spec.class_type} 没有输入端口 {dst_port!r}",
            hint="可用输入: "
            + ", ".join(i.name for i in dst_spec.inputs),
        )
    if dst_ispec.kind == "widget":
        raise TypeMismatch(
            f"{dst_spec.class_type}.{dst_port} 是参数，不是连线输入",
            hint=f"用 set_widget 设置它（类型 {dst_ispec.type_name}）。",
        )

    # 解析源输出索引，并核对类型
    if slot >= 0:
        idx = slot
    elif src_port.isdigit():
        idx = int(src_port)
    else:
        idx = ctx.graph._output_index(src_id, src_port)
    src_spec = ctx.catalog.get(ctx.graph.nodes[src_id]["class_type"])
    if not (0 <= idx < len(src_spec.outputs)):
        raise TypeMismatch(
            f"端口索引 {idx} 超出 {src_spec.class_type} 输出范围 "
            f"(0..{len(src_spec.outputs)-1})",
            hint="输出端口: "
            + ", ".join(f"{i}:{t}" for i, (t, _) in enumerate(src_spec.outputs)),
        )
    have = src_spec.outputs[idx][0]
    want = dst_ispec.type_name
    if have != want and "*" not in (have, want):
        raise TypeMismatch(
            f"类型不匹配：{dst_spec.class_type}.{dst_port} 需要 {want}，"
            f"但 {src_spec.class_type}[{idx}] 输出 {have}",
            hint=f"{src_spec.class_type} 的输出: "
            + ", ".join(f"{i}:{t}" for i, (t, _) in enumerate(src_spec.outputs))
            + f"；能产出 {want} 的节点: "
            + ", ".join(ctx.catalog.producers_of(want)[:6]),
        )

    ctx.graph.nodes[dst_id].setdefault("inputs", {})[dst_port] = [src_id, idx]
    return True, {
        "connected": {"from": from_, "to": to},
        "link_value": [src_id, idx],
        "type": want,
    }


def t_set_widget(ctx: ToolContext, node: str, widget: str, value: Any) -> tuple[bool, dict]:
    nid = ctx.graph.resolve(node)
    ct = ctx.graph.nodes[nid]["class_type"]
    spec = ctx.catalog.get(ct)
    ispec = spec.input_spec(widget)
    if ispec is None:
        raise ToolArgumentError(
            f"{ct} 没有参数 {widget!r}",
            hint="可用参数: " + ", ".join(spec.widget_names()),
        )
    if ispec.kind == "link":
        raise ToolArgumentError(
            f"{widget!r} 是连线输入，不是参数",
            hint=f"用 connect('$src.{ispec.type_name}', '${node}.{widget}')",
        )
    ctx.graph.set_widget(nid, widget, value)
    return True, {"node": nid, "widget": widget, "value": value, "class_type": ct}


def t_validate_graph(ctx: ToolContext, strict: bool = True) -> tuple[bool, dict]:
    """校验图。注意：致命问题由 Graph.validate 抛异常（→ ok=False + error），
    这里返回 ok=True 只表示"校验确实执行完了"，warnings 是软性问题。
    """
    warnings = ctx.graph.validate(ctx.catalog, strict_widgets=strict)
    return True, {
        "valid": True,
        "warnings": warnings,
        "nodes": len(ctx.graph.nodes),
        "output_nodes": [
            nid for nid, n in ctx.graph.nodes.items()
            if _safe_output_node(ctx, n.get("class_type"))
        ],
        "api_format_preview": _truncate_json(ctx.graph.to_api(), 1200),
    }


def _safe_output_node(ctx: ToolContext, class_type: str) -> bool:
    try:
        return ctx.catalog.get(class_type).output_node
    except AgentError:
        return False


def t_run_workflow(
    ctx: ToolContext, timeout: float = 600.0, wait: bool = True
) -> tuple[bool, dict]:
    warnings = ctx.graph.validate(ctx.catalog)
    api_graph = ctx.graph.to_api()

    # ---- 提交 ----
    pid = ctx.client.submit(api_graph)
    ctx.last_prompt_id = pid
    if not wait:
        return True, {"prompt_id": pid, "status": "queued", "warnings": warnings}

    # ---- 等待 ----
    entry = ctx.client.wait(pid, timeout=timeout)
    status = entry.get("status") or {}
    outputs = entry.get("outputs") or {}
    ctx.last_outputs = outputs

    status_str = status.get("status_str")
    completed = bool(status.get("completed"))
    collected = _collect_outputs(outputs)

    # 严格成功判定：completed 为真 且 status_str 不是 error/interrupted 且确实有产物
    ok = completed and status_str not in ("error", "interrupted") and bool(collected)

    payload: dict[str, Any] = {
        "prompt_id": pid,
        "status": status_str,
        "completed": completed,
        "warnings": warnings,
        "outputs": collected,
    }
    if not ok:
        if status_str == "interrupted":
            payload["error"] = {
                "code": "execution_interrupted",
                "message": "执行被中断",
                "hint": "工作流被取消或 ComfyUI 中断了执行。确认队列状态后重新 run_workflow。",
                "retryable": True,
            }
        elif not collected and completed:
            payload["error"] = {
                "code": "no_outputs",
                "message": "执行完成但没有任何输出文件",
                "hint": "确认图里有 SaveImage/PreviewImage 之类的输出节点，且已接上 images 输入。",
                "retryable": False,
            }
        else:
            payload["error"] = _extract_exec_error(status)
            payload["error"].setdefault("code", "execution_failed")
            payload["hint"] = "查看 error.node 的 class_type，修正该节点参数后重试。"
        return False, payload
    return True, payload


def t_get_outputs(ctx: ToolContext, prompt_id: str = "") -> tuple[bool, dict]:
    pid = prompt_id or ctx.last_prompt_id
    if not pid:
        raise ToolArgumentError("没有可查询的 prompt_id", hint="先 run_workflow。")
    entry = ctx.client.history(pid)
    e = entry.get(pid)
    if not e:
        return False, {"prompt_id": pid, "status": "not_found",
                       "hint": "该 prompt 不在 history 里，可能被清空或 id 有误。"}
    return True, {
        "prompt_id": pid,
        "status": (e.get("status") or {}).get("status_str"),
        "outputs": _collect_outputs(e.get("outputs") or {}),
    }


def t_view_image(
    ctx: ToolContext, filename: str, subfolder: str = "", folder_type: str = "output"
) -> tuple[bool, dict]:
    # 路径穿越防护：filename 必须是纯文件名
    safe = os.path.basename(filename.replace("\\", "/"))
    if not safe or safe in (".", "..") or "/" in safe:
        raise ToolArgumentError(
            f"文件名非法: {filename!r}",
            hint="只传文件名本身，如 'ComfyUI_00001_.png'，不要带路径。",
        )
    data = ctx.client.image_bytes(filename, subfolder, folder_type)
    # 校验确实是图片，而不是 HTML 错误页
    magic = {
        b"\x89PNG": "png", b"\xff\xd8\xff": "jpeg", b"GIF8": "gif",
        b"RIFF": "webp", b"BM": "bmp",
    }
    kind = next((v for k, v in magic.items() if data.startswith(k)), "")
    if not kind:
        raise AgentError(
            f"{filename} 返回的不是图片（前 16 字节: {data[:16]!r}）",
            hint="确认文件在 output 目录里，且 folder_type 正确（output/temp/input）。",
        )
    os.makedirs(ctx.workspace, exist_ok=True)
    path = os.path.join(ctx.workspace, safe)
    # 不覆盖已有文件：同名则加序号
    if os.path.exists(path):
        stem, ext = os.path.splitext(safe)
        i = 1
        while os.path.exists(os.path.join(ctx.workspace, f"{stem}_{i}{ext}")):
            i += 1
        path = os.path.join(ctx.workspace, f"{stem}_{i}{ext}")
    with open(path, "wb") as f:
        f.write(data)
    return True, {
        "saved": path,
        "bytes": len(data),
        "format": kind,
        "note": "已保存到工作区。",
    }


def t_cancel_workflow(ctx: ToolContext, prompt_id: str = "") -> tuple[bool, dict]:
    if prompt_id:
        ctx.client.delete_from_queue([prompt_id])
    ctx.client.interrupt()
    return True, {"cancelled": prompt_id or "current", "note": "已发送中断指令。"}


def t_queue_status(ctx: ToolContext) -> tuple[bool, dict]:
    q = ctx.client.queue()
    return True, {
        "running": [
            {"prompt_id": x[1], "nodes": len(x[2]) if len(x) > 2 else None}
            for x in q.get("queue_running", [])
        ],
        "pending": len(q.get("queue_pending", [])),
    }


def t_list_models(ctx: ToolContext, kind: str = "checkpoint") -> tuple[bool, dict]:
    # 模型类型 → (节点 class_type, 字段名)
    # 键名要覆盖 LLM 自然会写的词：它常把 CLIPLoader 叫 clip、把 UNETLoader
    # 叫 unet/diffusion。之前只有 5 个键，LLM 传 kind='clip' 直接报
    # "未知类型 'clip'，可选: checkpoint, lora, vae, upscale, controlnet"，
    # 然后只能靠 show_node 挨个查。
    mapping = {
        "checkpoint": ("CheckpointLoaderSimple", "ckpt_name"),
        "lora": ("LoraLoader", "lora_name"),
        "vae": ("VAELoader", "vae_name"),
        "upscale": ("UpscaleModelLoader", "model_name"),
        "controlnet": ("ControlNetLoader", "control_net_name"),
        "clip": ("CLIPLoader", "clip_name"),
        "text_encoder": ("CLIPLoader", "clip_name"),
        "unet": ("UNETLoader", "unet_name"),
        "diffusion": ("UNETLoader", "unet_name"),
        "clip_vision": ("CLIPVisionLoader", "clip_name"),
        "style": ("StyleModelLoader", "style_model_name"),
    }
    # 常见别名归一化，少一次无谓的失败重试
    alias = {
        "ckpt": "checkpoint", "checkpoints": "checkpoint",
        "loras": "lora", "vaes": "vae", "upscaler": "upscale",
        "upscale_model": "upscale", "control_nets": "controlnet",
        "clips": "clip", "text_encoders": "text_encoder",
        "unets": "unet", "diffusers": "diffusion",
    }
    kind = alias.get(kind.strip().lower(), kind.strip().lower()) if isinstance(kind, str) else kind
    if kind not in mapping:
        raise ToolArgumentError(
            f"未知类型 {kind!r}", hint=f"可选: {', '.join(mapping)}"
        )
    ct, field_name = mapping[kind]
    try:
        spec = ctx.catalog.get(ct)
    except AgentError:
        return False, {"kind": kind, "error": f"该 ComfyUI 没有 {ct} 节点"}
    ispec = spec.input_spec(field_name)
    choices = list(ispec.choices) if ispec else []
    return True, {"kind": kind, "count": len(choices), "items": choices[:200]}


def t_save_workflow(ctx: ToolContext, name: str = "workflow") -> tuple[bool, dict]:
    os.makedirs(ctx.workspace, exist_ok=True)
    safe = "".join(c for c in name if c.isalnum() or c in "-_") or "workflow"
    path = os.path.join(ctx.workspace, f"{safe}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ctx.graph.to_api(), f, ensure_ascii=False, indent=1)
    return True, {"saved": path, "nodes": len(ctx.graph.nodes)}


def t_load_workflow(ctx: ToolContext, path: str) -> tuple[bool, dict]:
    if not os.path.isfile(path):
        raise ToolArgumentError(f"文件不存在: {path}")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    g = Graph()
    g._catalog = ctx.catalog
    for nid, node in data.items():
        g.nodes[str(nid)] = {
            "class_type": node["class_type"],
            "inputs": dict(node.get("inputs") or {}),
        }
        try:
            g._seq = max(g._seq, int(nid))
        except (ValueError, TypeError):
            pass
    ctx.graph = g
    ctx.graph._catalog = ctx.catalog
    return True, {"loaded": path, "nodes": len(g.nodes)}


def t_reset_graph(ctx: ToolContext) -> tuple[bool, dict]:
    ctx.graph = Graph()
    ctx.graph._catalog = ctx.catalog
    return True, {"reset": True}


# ---------- 目录刷新 / 扩展探查（对应官方 refresh_catalog / list_extensions） ----------

def t_refresh_catalog(ctx: ToolContext) -> tuple[bool, dict]:
    """强制重读 ComfyUI 的 object_info，让新装的模型/节点包立即可见。

    对应官方 refresh_catalog：官方在启动时 pin 住目录，新装的东西不可见，
    必须显式刷新。本实现默认 6h TTL，此处提供手动强制刷新。
    """
    before = len(ctx.catalog)
    before_digest = ctx.catalog.digest()
    try:
        fresh = NodeCatalog.load(ctx.client, force=True)
    except AgentError:
        raise
    ctx.catalog = fresh
    ctx.graph._catalog = fresh
    after = len(fresh)
    changed = after - before
    return True, {
        "before": before,
        "after": after,
        "delta": changed,
        "digest_before": before_digest,
        "digest_after": fresh.digest(),
        "changed": changed != 0 or before_digest != fresh.digest(),
        "note": (
            "目录已刷新。若是新装的自定义节点包，ComfyUI 需要重启才会注册新节点类；"
            "模型文件新增无需重启。"
        ),
    }


def t_list_extensions(ctx: ToolContext) -> tuple[bool, dict]:
    """列出已安装的自定义节点包（通过 /extensions 或 /object_info 分类推断）。"""
    try:
        raw = ctx.client._request("/extensions")
    except AgentError:
        raw = None
    packs: list[str] = []
    if isinstance(raw, list):
        packs = [str(p) for p in raw]
    # 从节点分类反推扩展：分类里常带包名
    cats: dict[str, int] = {}
    for ct in ctx.catalog._specs:
        spec = ctx.catalog.get(ct)
        top = (spec.category or "").split("/")[0].strip()
        if top and top not in ("", "api node", "advanced", "image", "latent", "loaders",
                               "sampling", "conditioning", "mask", "utils", "_for_testing"):
            cats[top] = cats.get(top, 0) + 1
    return True, {
        "pack_count": len(packs),
        "packs": packs[:200],
        "category_hints": dict(sorted(cats.items(), key=lambda kv: -kv[1])[:30]),
        "note": (
            "新装节点包后必须重启 ComfyUI 才会注册；重启后调用 refresh_catalog 刷新目录。"
            if not packs else "已从 /extensions 读取包清单。"
        ),
    }


# ---------- 内部辅助 ----------

def _collect_outputs(outputs: dict) -> dict:
    """把 history 的 outputs 压成易读结构。"""
    res: dict[str, Any] = {}
    for nid, node_out in outputs.items():
        items = []
        for kind, lst in node_out.items():
            if not isinstance(lst, list):
                continue
            for it in lst:
                if isinstance(it, dict) and "filename" in it:
                    items.append({
                        "kind": kind,
                        "filename": it["filename"],
                        "subfolder": it.get("subfolder", ""),
                        "type": it.get("type", "output"),
                        "metadata": it.get("metadata"),
                    })
        if items:
            res[nid] = items
    return res


def _extract_exec_error(status: dict) -> dict:
    for msg in status.get("messages") or []:
        if not (isinstance(msg, (list, tuple)) and len(msg) == 2):
            continue
        tag, data = msg
        if tag == "execution_error":
            return {
                "node": data.get("node_id"),
                "node_type": data.get("node_type"),
                "exception_type": data.get("exception_type"),
                "message": (data.get("exception_message") or "").strip()[:600],
                "traceback": (data.get("traceback") or [])[-4:],
            }
        if tag == "execution_interrupted":
            return {"message": "执行被中断（interrupted）", "node": data.get("node_id")}
    return {"message": "执行失败但未提供详细信息", "raw": _truncate_json(status, 600)}


def _truncate_json(obj: Any, limit: int) -> Any:
    s = json.dumps(obj, ensure_ascii=False)
    if len(s) <= limit:
        return obj
    return s[:limit] + f"...(truncated, {len(s)} chars)"


# ============================================================
# 注册表
# ============================================================

def build_registry() -> dict[str, Tool]:
    tools = [
        Tool(
            name="search_nodes",
            description="按关键词或分类搜索可用节点类。返回 class_type、输出、是否输出节点。",
            params_schema=_obj({
                "query": _s("搜索关键词，如 'ksampler'、'lora'、'upscale'"),
                "category": _s("按分类过滤，如 'sampling'、'loaders'、'image'"),
                "limit": _i("返回条数上限", minimum=1, maximum=100),
            }),
            handler=t_search_nodes,
        ),
        Tool(
            name="show_node",
            description="查看单个节点类的完整签名：参数（widgets）、连线输入、输出端口及索引。",
            params_schema=_obj({"class_type": _s("节点类名，如 KSampler")}, ["class_type"]),
            handler=t_show_node,
        ),
        Tool(
            name="ls_nodes",
            description="列出当前图里的所有节点：id、类型、已设参数、连线、输出。",
            params_schema=_obj({}),
            handler=t_ls_nodes,
        ),
        Tool(
            name="add_node",
            description="向图里添加节点。可同时给别名(as)和初始参数(widgets)，返回仍需补的必填输入。",
            params_schema=_obj({
                "class_type": _s("节点类名"),
                "as": _s("别名，之后可用 $别名 引用"),
                "node_id": _s("显式指定节点 id（数字字符串）"),
                "widgets": {"type": "object", "description": "初始参数键值对",
                            "additionalProperties": True},
            }, ["class_type"]),
            handler=t_add_node,
            arg_alias={"as": "as_"},
            mutates=True,
        ),
        Tool(
            name="remove_node",
            description="删除节点，并自动断开所有指向它的连线。",
            params_schema=_obj({"node": _s("节点 id 或别名")}, ["node"]),
            handler=t_remove_node,
            mutates=True,
        ),
        Tool(
            name="connect",
            description="连接两个端口。from 形如 '1.MODEL' 或 '$loader.MODEL'；to 形如 '$sampler.model'。",
            params_schema=_obj({
                "from": _s("源端点：<节点>.<输出端口>"),
                "to": _s("目标端点：<节点>.<输入名>"),
                "slot": _i("可选：输出端口索引（覆盖端口名）"),
            }, ["from", "to"]),
            handler=t_connect,
            arg_alias={"from": "from_"},
            mutates=True,
        ),
        Tool(
            name="set_widget",
            description="设置节点的参数值（非连线输入）。会校验类型、取值范围与枚举。",
            params_schema=_obj({
                "node": _s("节点 id 或别名"),
                "widget": _s("参数名"),
                "value": {"description": "参数值（字符串/数字/布尔）",
                          "type": ["string", "integer", "number", "boolean"]},
            }, ["node", "widget", "value"]),
            handler=t_set_widget,
            mutates=True,
        ),
        Tool(
            name="validate_graph",
            description="对当前图做完整结构校验：必填输入、类型匹配、值域、输出节点。不改状态。",
            params_schema=_obj({"strict": _b("是否严格校验参数值域，默认 true")}),
            handler=t_validate_graph,
        ),
        Tool(
            name="run_workflow",
            description="校验并执行当前图。默认阻塞到执行结束，返回输出文件与状态。",
            params_schema=_obj({
                "timeout": {"type": "number", "description": "等待上限秒数，默认 600"},
                "wait": _b("是否等待完成，默认 true"),
            }),
            handler=t_run_workflow,
        ),
        Tool(
            name="get_outputs",
            description="按 prompt_id 查询执行结果与输出文件清单。",
            params_schema=_obj({"prompt_id": _s("留空则查最近一次")}),
            handler=t_get_outputs,
        ),
        Tool(
            name="view_image",
            description="下载输出图片到本地工作区并返回路径。",
            params_schema=_obj({
                "filename": _s("输出文件名"),
                "subfolder": _s("子目录，默认空"),
                "folder_type": _s("output / temp / input，默认 output"),
            }, ["filename"]),
            handler=t_view_image,
        ),
        Tool(
            name="cancel_workflow",
            description="中断当前执行或从队列删除指定 prompt。",
            params_schema=_obj({"prompt_id": _s("要删除的 prompt_id，留空则只中断当前")}),
            handler=t_cancel_workflow,
            mutates=True,
        ),
        Tool(
            name="queue_status",
            description="查看执行队列：正在运行与排队的任务。",
            params_schema=_obj({}),
            handler=t_queue_status,
        ),
        Tool(
            name="list_models",
            description=(
                "列出已安装的模型文件。可选类型："
                "checkpoint / lora / vae / upscale / controlnet / "
                "clip（文本编码器）/ unet（扩散模型）/ clip_vision / style。"
            ),
            params_schema=_obj({"kind": _s("模型类型，默认 checkpoint")}),
            handler=t_list_models,
        ),
        Tool(
            name="save_workflow",
            description="把当前图保存为 API 格式 JSON 到工作区。",
            params_schema=_obj({"name": _s("文件名（不含扩展名）")}),
            handler=t_save_workflow,
        ),
        Tool(
            name="load_workflow",
            description="从 API 格式 JSON 载入图，替换当前图。",
            params_schema=_obj({"path": _s("JSON 文件绝对路径")}, ["path"]),
            handler=t_load_workflow,
            mutates=True,
        ),
        Tool(
            name="reset_graph",
            description="清空当前图，从零开始。",
            params_schema=_obj({}),
            handler=t_reset_graph,
            mutates=True,
        ),
        Tool(
            name="refresh_catalog",
            description=(
                "强制重读 ComfyUI 的节点目录。新装的模型文件立刻可见；"
                "新装的自定义节点包需先重启 ComfyUI 再调用本工具。"
            ),
            params_schema=_obj({}),
            handler=t_refresh_catalog,
        ),
        Tool(
            name="list_extensions",
            description="列出已安装的自定义节点包与节点分类分布，用于确认某能力是否可用。",
            params_schema=_obj({}),
            handler=t_list_extensions,
        ),
    ]
    return {t.name: t for t in tools}


REGISTRY = build_registry()


def get_tool(name: str) -> Tool:
    tool = REGISTRY.get(name)
    if tool is None:
        raise ToolNotFound(
            f"未知工具 {name!r}",
            hint="可用工具: " + ", ".join(sorted(REGISTRY)),
        )
    return tool


def tool_schemas() -> list[dict]:
    return [t.openai_schema() for t in REGISTRY.values()]


def dispatch(ctx: ToolContext, name: str, args: dict) -> tuple[bool, dict]:
    """统一的工具入口：校验 → 执行 → 归一化异常。"""
    started = time.monotonic()
    tool = get_tool(name)
    record: dict[str, Any] = {"tool": name, "args": args}
    try:
        clean = validate_args(tool, args or {})
        ok, payload = tool.handler(ctx, **tool.call_kwargs(clean))
        record.update(ok=ok, ms=int((time.monotonic() - started) * 1000))
        if not ok:
            record["error"] = payload.get("error") or payload.get("status")
        return ok, payload
    except AgentError as e:
        record.update(ok=False, ms=int((time.monotonic() - started) * 1000),
                      error=e.code)
        return False, {"error": e.to_dict()}
    except Exception as e:  # noqa: BLE001 - 兜底，绝不因工具异常而中断会话
        record.update(ok=False, ms=int((time.monotonic() - started) * 1000),
                      error="internal_error")
        return False, {
            "error": {
                "code": "internal_error",
                "message": f"{type(e).__name__}: {e}",
                "hint": "这是实现内部错误，换个方式重试或报告该问题。",
                "retryable": False,
            }
        }
    finally:
        ctx.trace.append(record)
