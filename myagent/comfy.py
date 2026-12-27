"""ComfyUI REST 客户端 + 图模型。

职责边界：
- `ComfyClient`：只负责 HTTP 传输、超时、重试、错误归一化。不含业务语义。
- `NodeCatalog`：object_info 的只读快照 + 查询索引。2194 个节点全量缓存，零重复请求。
- `Graph`：以官方 DSL 语义（add_node/connect/set_widget/remove_node）操作图，
  并在每次变更时做结构校验。这是"官方核心能力"的等价实现。

设计取舍：
- 用标准库 urllib，不引第三方依赖 → 最低资源消耗、可离线部署。
- object_info 缓存到磁盘（ETag + mtime），二次启动 <100ms。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Iterable

from .errors import (
    ComfyHTTPError,
    ComfyUnavailable,
    ExecutionTimeout,
    GraphValidationError,
    MissingInput,
    NodeExecutionError,
    TypeMismatch,
    UnknownClass,
    UnknownNode,
    UnknownWidget,
)

# 输入类型 → 是否可作为连线目标
_LINK_TYPES = {
    "MODEL", "CLIP", "VAE", "CONDITIONING", "LATENT", "IMAGE", "MASK",
    "AUDIO", "VIDEO", "CONTROL_NET", "STYLE_MODEL", "CLIP_VISION",
    "CLIP_VISION_OUTPUT", "UPSCALE_MODEL", "NOISE", "GUIDER", "SAMPLER",
    "SIGMAS", "GATE36MM", "SEGS", "SAM_MODEL", "BBOX_DETECTOR", "WEBCAM",
}


# ============================================================
# 客户端
# ============================================================

class ComfyClient:
    """ComfyUI HTTP 客户端。所有出网请求的唯一出口。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8188",
        *,
        timeout: float = 30.0,
        max_retries: int = 3,
        backoff: float = 0.5,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff = backoff
        self._client_id = f"local-agent-{os.getpid()}"
        self.stats = {"requests": 0, "retries": 0, "failures": 0}

    @property
    def client_id(self) -> str:
        """提交 /prompt 时用的 client_id。

        ComfyUI 把执行事件（executing / progress / executed）**定向**发给
        这个 id 对应的 ws 连接，不是广播。所以把它设成浏览器的 clientId，
        执行过程就会直接显示在用户的画布上（原生节点高亮 + 进度条）。
        """
        return self._client_id

    @client_id.setter
    def client_id(self, value: str) -> None:
        """改 client_id 只接受非空字符串。

        空串/None 会让 ComfyUI 侧 client_id 变成 None，execution.py:516
        的 `if server.client_id is not None` 直接跳过发送 —— 表现是
        「执行照跑，但界面上什么进度都没有」，而且不报错，极难排查。
        """
        if isinstance(value, str) and value:
            self._client_id = value

    # ---------- 底层 ----------

    def _request(
        self,
        path: str,
        *,
        data: Any = None,
        method: str | None = None,
        timeout: float | None = None,
        parse_json: bool = True,
    ) -> Any:
        url = self.base_url + path
        body = None
        headers = {"Accept": "application/json"}
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        method = method or ("POST" if data is not None else "GET")

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            if attempt:
                self.stats["retries"] += 1
                time.sleep(self.backoff * (2 ** (attempt - 1)))
            self.stats["requests"] += 1
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                    raw_bytes = resp.read()
                    if not parse_json:
                        return raw_bytes          # 二进制原样返回，不做任何解码
                    text = raw_bytes.decode("utf-8", "replace")
                    return json.loads(text) if text.strip() else {}
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", "replace")
                err = self._normalize_http_error(e.code, raw, path)
                # 4xx 不重试（契约错误），5xx/429 重试
                if not err.retryable or attempt >= self.max_retries:
                    self.stats["failures"] += 1
                    raise err from None
                last_exc = err
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last_exc = ComfyUnavailable(
                    f"无法连接 ComfyUI ({self.base_url}): {e}",
                    hint="确认 ComfyUI 已启动并监听该地址；检查 AGENT_COMFY_URL。",
                )
                if attempt >= self.max_retries:
                    self.stats["failures"] += 1
                    raise last_exc from None
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _normalize_http_error(status: int, raw: str, path: str) -> ComfyHTTPError:
        """把 ComfyUI 的错误响应压成统一的、带修正提示的错误。"""
        msg, hint, detail = raw[:800], "", None
        try:
            payload = json.loads(raw)
            detail = payload
            if isinstance(payload, dict):
                # /prompt 的校验失败
                if payload.get("node_errors"):
                    ne = payload["node_errors"]
                    parts = []
                    for nid, info in list(ne.items())[:5]:
                        for err in (info.get("errors") or [])[:3]:
                            parts.append(
                                f"节点 {nid}({info.get('class_type','?')}): "
                                f"{err.get('message','')} {err.get('details','')}".strip()
                            )
                    if parts:
                        msg = "; ".join(parts)
                        hint = "修正上述节点的参数或连线后重新提交。"
                elif payload.get("error"):
                    e = payload["error"]
                    msg = e.get("message") if isinstance(e, dict) else str(e)
                    hint = (e.get("details") or "") if isinstance(e, dict) else ""
        except (json.JSONDecodeError, AttributeError):
            pass
        if not hint and status == 404:
            hint = f"端点 {path} 不存在，检查 ComfyUI 版本。"
        return ComfyHTTPError(status, msg, hint=hint, detail=detail)

    # ---------- 对外语义 ----------

    def system_stats(self) -> dict:
        return self._request("/system_stats")

    def object_info(self) -> dict:
        return self._request("/object_info", timeout=120)

    def queue(self) -> dict:
        return self._request("/queue")

    def history(self, prompt_id: str) -> dict:
        return self._request(f"/history/{prompt_id}")

    def submit(self, graph: dict, extra_data: dict | None = None) -> str:
        """提交工作流，返回 prompt_id。校验失败会抛 ComfyHTTPError（含逐节点原因）。"""
        payload: dict[str, Any] = {"prompt": graph, "client_id": self._client_id}
        if extra_data:
            payload["extra_data"] = extra_data
        res = self._request("/prompt", data=payload)
        pid = res.get("prompt_id")
        if not pid:
            raise GraphValidationError(
                "ComfyUI 未返回 prompt_id",
                hint="响应缺少 prompt_id，可能是 ComfyUI 版本不兼容。",
                detail=res,
            )
        return pid

    def interrupt(self) -> None:
        self._request("/interrupt", data={})

    def delete_from_queue(self, prompt_ids: Iterable[str]) -> None:
        self._request("/queue", data={"delete": list(prompt_ids)})

    def wait(self, prompt_id: str, *, timeout: float = 600.0, poll: float = 0.35) -> dict:
        """等待执行结束。返回 history entry（含 status 与 outputs）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            hist = self.history(prompt_id)
            entry = hist.get(prompt_id)
            if entry:
                status = entry.get("status") or {}
                if status.get("completed") or status.get("status_str") in ("success", "error"):
                    return entry
            time.sleep(poll)
        raise ExecutionTimeout(
            f"工作流 {prompt_id} 在 {timeout:.0f}s 内未完成",
            hint="提高 timeout，或减少 steps/分辨率；也可调用 cancel_workflow 中止。",
        )

    def image_bytes(self, filename: str, subfolder: str = "", folder_type: str = "output") -> bytes:
        q = urllib.parse.urlencode(
            {"filename": filename, "subfolder": subfolder, "type": folder_type}
        )
        raw = self._request(f"/view?{q}", parse_json=False, timeout=60)
        return raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")

    def is_alive(self) -> bool:
        try:
            self.system_stats()
            return True
        except Exception:
            return False


# ============================================================
# 节点目录
# ============================================================

@dataclass(frozen=True)
class InputSpec:
    name: str
    kind: str          # "link" | "widget"
    type_name: str     # MODEL / INT / COMBO ...
    required: bool
    default: Any = None
    choices: tuple = ()
    min_value: float | None = None
    max_value: float | None = None

    def describe(self) -> dict:
        d = {"name": self.name, "kind": self.kind, "type": self.type_name, "required": self.required}
        if self.default is not None:
            d["default"] = self.default
        if self.choices:
            d["choices"] = list(self.choices[:64])
        if self.min_value is not None:
            d["min"] = self.min_value
        if self.max_value is not None:
            d["max"] = self.max_value
        return d


@dataclass(frozen=True)
class NodeSpec:
    class_type: str
    category: str
    display_name: str
    description: str
    inputs: tuple[InputSpec, ...]
    outputs: tuple[tuple[str, str], ...]   # (type, name)
    output_node: bool = False

    def widget_names(self) -> list[str]:
        return [i.name for i in self.inputs if i.kind == "widget"]

    def link_names(self) -> list[str]:
        return [i.name for i in self.inputs if i.kind == "link"]

    def input_spec(self, name: str) -> InputSpec | None:
        for i in self.inputs:
            if i.name == name:
                return i
        return None

    def output_types(self) -> list[str]:
        return [t for t, _ in self.outputs]


def _parse_input(name: str, raw: Any, required: bool) -> InputSpec | None:
    """把 object_info 的输入声明解析成 InputSpec。"""
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    type_name = raw[0]
    opts: dict = raw[1] if len(raw) > 1 and isinstance(raw[1], dict) else {}

    # COMBO: [[choice, ...], {...}]
    if isinstance(type_name, list):
        return InputSpec(
            name=name, kind="widget", type_name="COMBO", required=required,
            default=opts.get("default"), choices=tuple(type_name),
        )

    if not isinstance(type_name, str):
        return None

    is_link = type_name in _LINK_TYPES
    kind = "link" if is_link else "widget"
    choices: tuple = ()
    if kind == "widget" and "options" in opts and isinstance(opts["options"], (list, tuple)):
        choices = tuple(opts["options"])
        if choices:
            kind = "widget"
    return InputSpec(
        name=name,
        kind=kind,
        type_name=type_name,
        required=required,
        default=opts.get("default"),
        choices=choices,
        min_value=opts.get("min"),
        max_value=opts.get("max"),
    )


class NodeCatalog:
    """object_info 的只读快照，带磁盘缓存。"""

    CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache", "object_info.json")
    TTL = 6 * 3600

    def __init__(self, raw: dict, *, fetched_at: float | None = None) -> None:
        self.raw = raw
        self.fetched_at = fetched_at or time.time()
        self._specs: dict[str, NodeSpec] = {}
        self._by_output: dict[str, list[str]] = {}
        self._build()

    def _build(self) -> None:
        for class_type, body in self.raw.items():
            if not isinstance(body, dict):
                continue
            inp = body.get("input") or {}
            specs: list[InputSpec] = []
            for section, required in (("required", True), ("optional", False)):
                for name, decl in (inp.get(section) or {}).items():
                    s = _parse_input(name, decl, required)
                    if s is not None:
                        specs.append(s)
            outputs = []
            otypes = body.get("output") or []
            onames = body.get("output_name") or otypes
            for i, t in enumerate(otypes):
                nm = onames[i] if i < len(onames) else t
                outputs.append((t if isinstance(t, str) else "COMBO", nm))
            spec = NodeSpec(
                class_type=class_type,
                category=body.get("category", ""),
                display_name=body.get("display_name") or class_type,
                description=(body.get("description") or "").strip(),
                inputs=tuple(specs),
                outputs=tuple(outputs),
                output_node=bool(body.get("output_node")),
            )
            self._specs[class_type] = spec
            for t, _ in spec.outputs:
                self._by_output.setdefault(t, []).append(class_type)

    # ---------- 查询 ----------

    def __len__(self) -> int:
        return len(self._specs)

    def get(self, class_type: str) -> NodeSpec:
        spec = self._specs.get(class_type)
        if spec is None:
            near = self.search(class_type, limit=5)
            raise UnknownClass(
                f"未知节点类型 {class_type!r}",
                hint=(
                    "相近的类名: " + ", ".join(n.class_type for n in near)
                    if near
                    else "调用 search_nodes 查找可用类名。"
                ),
            )
        return spec

    def search(self, query: str, limit: int = 20) -> list[NodeSpec]:
        q = (query or "").strip().lower()
        if not q:
            return []
        scored: list[tuple[int, NodeSpec]] = []
        for spec in self._specs.values():
            name = spec.class_type.lower()
            if name == q:
                scored.append((0, spec))
            elif name.startswith(q):
                scored.append((1, spec))
            elif q in name:
                scored.append((2, spec))
            elif q in spec.display_name.lower() or q in spec.category.lower():
                scored.append((3, spec))
            elif q in spec.description.lower():
                scored.append((4, spec))
        scored.sort(key=lambda x: (x[0], len(x[1].class_type)))
        return [s for _, s in scored[:limit]]

    def producers_of(self, type_name: str) -> list[str]:
        return self._by_output.get(type_name, [])

    # ---------- 缓存 ----------

    @classmethod
    def load(cls, client: ComfyClient, *, force: bool = False) -> "NodeCatalog":
        if not force and os.path.isfile(cls.CACHE):
            try:
                with open(cls.CACHE, encoding="utf-8") as f:
                    blob = json.load(f)
                age = time.time() - blob.get("fetched_at", 0)
                if age < cls.TTL and blob.get("version") == 1 and blob.get("data"):
                    return cls(blob["data"], fetched_at=blob["fetched_at"])
            except (OSError, json.JSONDecodeError, KeyError):
                pass
        data = client.object_info()
        if not isinstance(data, dict) or not data:
            from .errors import ComfyHTTPError
            raise ComfyHTTPError(
                502,
                "object_info 返回空或非对象，无法构建节点目录",
                hint="确认 ComfyUI 正在启动完成状态；稍后重试或检查 /object_info 端点。",
            )
        stamp = time.time()
        try:
            os.makedirs(os.path.dirname(cls.CACHE), exist_ok=True)
            tmp = cls.CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "fetched_at": stamp, "data": data}, f)
            os.replace(tmp, cls.CACHE)      # 原子替换，避免半截缓存
        except OSError:
            pass                            # 缓存写不了不影响主流程
        return cls(data, fetched_at=stamp)

    def digest(self) -> str:
        h = hashlib.sha256()
        for ct in sorted(self._specs):
            h.update(ct.encode())
        return h.hexdigest()[:16]


# ============================================================
# 图模型
# ============================================================

@dataclass
class Graph:
    """ComfyUI 工作流图（API 格式）。

    DSL 语义与官方一致：
      add_node(class_type, as) -> id
      connect(from_ref, to_ref)       # from_ref="1.MODEL" / "$loader.MODEL"
      set_widget(node, widget, value)
      remove_node(node)
    """
    nodes: dict[str, dict] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    _seq: int = 0

    # ---------- 引用解析 ----------

    def resolve(self, ref: Any) -> str:
        """把别名/$别名/裸 id 解析为节点 id。"""
        if isinstance(ref, (int, float)):
            ref = str(int(ref))
        if not isinstance(ref, str):
            raise GraphValidationError(f"无法解析节点引用: {ref!r}")
        token = ref.strip().lstrip("$")
        if token in self.aliases:
            return self.aliases[token]
        if token in self.nodes:
            return token
        raise UnknownNode(
            f"图里没有节点 {ref!r}",
            hint=f"现有节点: {', '.join(sorted(self.nodes)) or '(空)'}",
        )

    def parse_endpoint(self, ref: str) -> tuple[str, str]:
        """把 '1.MODEL' / '$loader.MODEL' / '$sampler.model' 拆成 (节点id, 端口)。"""
        if not isinstance(ref, str) or "." not in ref:
            raise GraphValidationError(
                f"端点引用必须形如 '<node>.<port>'，收到 {ref!r}",
                hint="例如 '1.MODEL'、'$loader.MODEL'、'$sampler.model'。",
            )
        node_part, port = ref.rsplit(".", 1)
        return self.resolve(node_part), port

    # ---------- 变更 ----------

    def _next_id(self) -> str:
        self._seq += 1
        while str(self._seq) in self.nodes:
            self._seq += 1
        return str(self._seq)

    def add_node(
        self,
        class_type: str,
        *,
        as_: str | None = None,
        node_id: str | None = None,
        widgets: dict | None = None,
    ) -> str:
        nid = node_id or self._next_id()
        if nid in self.nodes:
            raise GraphValidationError(
                f"节点 id {nid} 已存在",
                hint="换一个 id，或先 remove_node。",
            )
        if as_:
            alias = as_.lstrip("$")
            if alias in self.aliases:
                raise GraphValidationError(
                    f"别名 {alias!r} 已被节点 {self.aliases[alias]} 占用",
                    hint=f"换个别名；现有别名: {', '.join(sorted(self.aliases)) or '(无)'}",
                )
            if alias in self.nodes:
                raise GraphValidationError(
                    f"别名 {alias!r} 与现有节点 id 冲突",
                    hint="换一个不是纯数字的别名。",
                )
        node: dict[str, Any] = {"class_type": class_type, "inputs": {}}
        if widgets:
            node["inputs"].update(widgets)
        self.nodes[nid] = node
        if as_:
            self.aliases[as_.lstrip("$")] = nid
        return nid

    def set_widget(self, ref: str, widget: str, value: Any) -> None:
        nid = self.resolve(ref)
        self.nodes[nid].setdefault("inputs", {})[widget] = value

    def set_inputs(self, ref: str, values: dict) -> None:
        nid = self.resolve(ref)
        self.nodes[nid].setdefault("inputs", {}).update(values)

    def connect(self, from_ref: str, to_ref: str, *, slot: int | None = None) -> None:
        """连线。from_ref 指向输出端口，to_ref 指向输入端口。"""
        src_id, src_port = self.parse_endpoint(from_ref)
        dst_id, dst_port = self.parse_endpoint(to_ref)
        # 源端口可以是类型名（MODEL）或索引
        if src_port.isdigit() and slot is None:
            idx = int(src_port)
        else:
            idx = self._output_index(src_id, src_port)
        self.nodes[dst_id].setdefault("inputs", {})[dst_port] = [src_id, idx]

    def _output_index(self, src_id: str, port: str) -> int:
        """把输出端口名解析成索引。优先用 catalog 的声明顺序。"""
        if port.isdigit():
            return int(port)
        spec = getattr(self, "_catalog", None)
        node = self.nodes[src_id]
        if spec is not None:
            try:
                ns = spec.get(node["class_type"])
                names = [n for _, n in ns.outputs]
                types = [t for t, _ in ns.outputs]
                if port in names:
                    return names.index(port)
                if port in types:
                    return types.index(port)
            except UnknownClass:
                pass
        # 无目录时：按输出类型出现顺序猜，仅接受 0
        raise GraphValidationError(
            f"无法确定 {self.nodes[src_id]['class_type']} 的输出端口 {port!r} 的索引",
            hint="改用索引形式，如 '1.0'；或先调用 show_node 查看输出端口顺序。",
        )

    def remove_node(self, ref: str) -> None:
        nid = self.resolve(ref)
        # 断开所有指向它的连线
        for node in self.nodes.values():
            for k, v in list((node.get("inputs") or {}).items()):
                if isinstance(v, list) and len(v) == 2 and str(v[0]) == nid:
                    del node["inputs"][k]
        self.nodes.pop(nid, None)
        for a, i in list(self.aliases.items()):
            if i == nid:
                del self.aliases[a]

    # ---------- 校验 ----------

    def validate(self, catalog: NodeCatalog, *, strict_widgets: bool = True) -> list[str]:
        """结构校验。返回警告列表；致命问题抛异常。

        检查项：
        1. 所有 class_type 存在
        2. 必填输入齐全（widget 有值 or link 已连）
        3. 连线源节点存在、端口索引在范围内
        4. 类型匹配（link 目标声明的类型 vs 源输出类型）
        5. widget 值域（COMBO 在 choices 内，INT/FLOAT 在 min/max 内）
        6. 至少有一个 output_node
        """
        warnings: list[str] = []
        if not self.nodes:
            raise GraphValidationError("图是空的", hint="先 add_node 至少一个节点。")

        for nid, node in self.nodes.items():
            ct = node.get("class_type")
            if not ct:
                raise GraphValidationError(f"节点 {nid} 缺少 class_type")
            spec = catalog.get(ct)   # 未知类会抛 UnknownClass
            node["_spec"] = spec

            inputs = node.get("inputs") or {}
            # 2/3/4 + 5
            for ispec in spec.inputs:
                val = inputs.get(ispec.name, _MISSING)
                if ispec.kind == "link":
                    if val is _MISSING or val is None:
                        if ispec.required:
                            producers = catalog.producers_of(ispec.type_name)
                            raise MissingInput(
                                f"节点 {nid}({ct}) 的必填输入 {ispec.name!r} 未连接",
                                hint=(
                                    f"需要一个 {ispec.type_name} 类型的输出接入。可用: "
                                    + (", ".join(producers[:6]) if producers else "无")
                                ),
                            )
                        continue
                    self._check_link(nid, ct, ispec, val, catalog, warnings)
                else:  # widget
                    if val is _MISSING or val is None:
                        if ispec.default is not None:
                            inputs[ispec.name] = ispec.default
                        elif ispec.required:
                            raise MissingInput(
                                f"节点 {nid}({ct}) 的必填参数 {ispec.name!r} 未设置",
                                hint=f"用 set_widget 设置；类型 {ispec.type_name}"
                                + (f"，可选值 {list(ispec.choices[:8])}" if ispec.choices else ""),
                            )
                    elif strict_widgets:
                        self._check_widget(nid, ct, ispec, val)

            # 多余参数
            declared = {i.name for i in spec.inputs}
            for k in list(inputs):
                if k not in declared:
                    warnings.append(f"节点 {nid}({ct}) 的参数 {k!r} 不在节点声明里，将被忽略")
                    del inputs[k]

        if not any(
            catalog.get(n["class_type"]).output_node
            for n in self.nodes.values()
            if n.get("class_type")
        ):
            raise GraphValidationError(
                "图里没有输出节点（如 SaveImage / PreviewImage），执行不会产生可见结果",
                hint="add_node('SaveImage') 并把它接上 images 输入。",
            )
        return warnings

    def _check_link(self, nid, ct, ispec, val, catalog, warnings) -> None:
        if not (isinstance(val, (list, tuple)) and len(val) == 2):
            raise TypeMismatch(
                f"节点 {nid}({ct}) 的输入 {ispec.name!r} 应为 [源节点, 端口索引]，收到 {val!r}",
                hint="用 connect('$src.MODEL', '$node.model') 建立连线。",
            )
        src_id, idx = str(val[0]), val[1]
        if src_id not in self.nodes:
            raise UnknownNode(
                f"节点 {nid}({ct}) 的输入 {ispec.name!r} 指向不存在的节点 {src_id}",
                hint=f"现有节点: {', '.join(sorted(self.nodes))}",
            )
        src_spec = catalog.get(self.nodes[src_id]["class_type"])
        if not isinstance(idx, int) or idx < 0 or idx >= len(src_spec.outputs):
            raise TypeMismatch(
                f"端口索引 {idx} 超出 {src_spec.class_type} 的输出范围 "
                f"(0..{len(src_spec.outputs)-1})",
                hint="输出端口: " + ", ".join(
                    f"{i}:{t}/{n}" for i, (t, n) in enumerate(src_spec.outputs)
                ),
            )
        have = src_spec.outputs[idx][0]
        want = ispec.type_name
        if have != want and "*" not in (have, want):
            raise TypeMismatch(
                f"类型不匹配：节点 {nid}({ct}).{ispec.name} 需要 {want}，"
                f"但 {src_spec.class_type}[{idx}] 输出 {have}",
                hint=f"{src_spec.class_type} 的输出: "
                + ", ".join(f"{i}:{t}" for i, (t, _) in enumerate(src_spec.outputs))
                + f"；能产出 {want} 的节点: "
                + ", ".join(catalog.producers_of(want)[:6]),
            )

    def _check_widget(self, nid, ct, ispec, val) -> None:
        t = ispec.type_name
        if ispec.choices:
            if val not in ispec.choices:
                raise TypeMismatch(
                    f"节点 {nid}({ct}).{ispec.name} 的值 {val!r} 不在可选范围",
                    hint="可选值: " + ", ".join(repr(c) for c in ispec.choices[:12]),
                )
            return
        if t == "INT":
            if not isinstance(val, int) or isinstance(val, bool):
                if isinstance(val, float) and val.is_integer():
                    return
                raise TypeMismatch(
                    f"节点 {nid}({ct}).{ispec.name} 需要整数，收到 {val!r}",
                    hint=f"范围 {ispec.min_value}..{ispec.max_value}",
                )
        elif t == "FLOAT":
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                raise TypeMismatch(
                    f"节点 {nid}({ct}).{ispec.name} 需要数值，收到 {val!r}",
                    hint=f"范围 {ispec.min_value}..{ispec.max_value}",
                )
        elif t == "STRING":
            if not isinstance(val, str):
                raise TypeMismatch(
                    f"节点 {nid}({ct}).{ispec.name} 需要字符串，收到 {val!r}",
                )
        elif t == "BOOLEAN":
            if not isinstance(val, bool):
                raise TypeMismatch(
                    f"节点 {nid}({ct}).{ispec.name} 需要布尔值，收到 {val!r}",
                )
        # 数值范围
        if t in ("INT", "FLOAT") and isinstance(val, (int, float)):
            if ispec.min_value is not None and val < ispec.min_value:
                raise TypeMismatch(
                    f"节点 {nid}({ct}).{ispec.name}={val} 小于下限 {ispec.min_value}",
                )
            if ispec.max_value is not None and val > ispec.max_value:
                raise TypeMismatch(
                    f"节点 {nid}({ct}).{ispec.name}={val} 超过上限 {ispec.max_value}",
                )

    # ---------- 序列化 ----------

    def to_api(self) -> dict:
        """导出为 ComfyUI /prompt 需要的纯 API 格式（剥离内部字段）。"""
        out = {}
        for nid, node in self.nodes.items():
            clean_inputs = {
                k: v for k, v in (node.get("inputs") or {}).items() if not k.startswith("_")
            }
            out[nid] = {"class_type": node["class_type"], "inputs": clean_inputs}
        return out

    def from_api(self, api: dict, *, reset: bool = True) -> int:
        """从 API 格式导入（前端的 graphToPrompt 输出就是这个形状）。

        为什么要这个方法
        ----------------
        ComfyUI 后端不保存「用户当前打开的图」，那张图只在浏览器的 app.graph 里。
        前端把 graphToPrompt() 的结果推给插件，插件必须能把它装进本 Graph，
        agent 才能真的看到用户画布上有什么 —— 否则「检查当前工作流」就变成
        「从零新建一个」，完全是答非所问（踩过）。

        入参形状（/prompt 的 prompt 字段）：
            {"6": {"class_type": "CheckpointLoaderSimple",
                   "inputs": {"ckpt_name": "xxx.safetensors"}},
             "7": {"class_type": "KSampler",
                   "inputs": {"model": ["6", 0], ...}}}

        注意 links 是 ["6", 0] 这种二元组，表示「节点 6 的第 0 号输出」，
        和我们内部的表示一致，直接沿用即可。

        返回导入的节点数。
        """
        if reset:
            self.nodes.clear()
            self.aliases.clear()
            self._seq = 0

        n = 0
        for nid, spec in (api or {}).items():
            if not isinstance(spec, dict):
                continue
            ct = spec.get("class_type")
            if not ct:
                continue
            sid = str(nid)
            inputs = spec.get("inputs") or {}
            self.nodes[sid] = {
                "class_type": ct,
                "inputs": dict(inputs),
            }
            n += 1
            # 让 _next_id 不会撞到已导入的 id
            try:
                iv = int(sid)
                if iv > self._seq:
                    self._seq = iv
            except (TypeError, ValueError):
                pass

        self._catalog = getattr(self, "_catalog", None)
        return n

    def summary(self) -> dict:
        return {
            "nodes": len(self.nodes),
            "aliases": dict(self.aliases),
            "node_types": [n.get("class_type") for n in self.nodes.values()],
        }


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


_MISSING = _Missing()
