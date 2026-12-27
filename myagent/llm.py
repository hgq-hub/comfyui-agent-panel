"""LLM 后端抽象层。

连接是一条直线：Agent → BaseProvider → {base_url} → 你的模型服务。
没有中转、没有网关、没有需要另行签发的凭据 —— 你要连哪个端点，是自己的选择。
本地 Basalt / Ollama / vLLM / LiteLLM，以及官方 Anthropic、OpenAI，都是换个
base_url 的事。

两种协议：
  - anthropic: POST {base}/v1/messages   (Basalt / Claude 原生)
  - openai:    POST {base}/v1/chat/completions  (Ollama / vLLM / 绝大多数兼容端)

统一内部表示：
  Msg = {"role": "system"|"user"|"assistant"|"tool", "content": str,
         "tool_calls": [{"id","name","arguments"}], "tool_call_id": str}
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .errors import ProviderError, ProviderNotConfigured


# ============================================================
# 配置
# ============================================================

@dataclass
class LLMConfig:
    protocol: str = "anthropic"        # anthropic | openai
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    max_tokens: int = 4096
    temperature: float = 0.2
    timeout: float = 180.0
    max_retries: int = 3
    extra_headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "LLMConfig":
        """读取配置。优先级：环境变量 > agent.config.json > 默认值。

        三层优先级是刻意的：CI 里一份 env 就能压过所有本机配置，
        不会出现「本机能跑、CI 连到别的端点」这类问题。
        """
        cfg = cls()

        # 1) 配置文件
        for path in _config_candidates():
            if os.path.isfile(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        blob = json.load(f)
                    llm = blob.get("llm") or {}
                    for k, v in llm.items():
                        if hasattr(cfg, k) and v not in (None, ""):
                            setattr(cfg, k, v)
                except (OSError, json.JSONDecodeError):
                    pass
                break

        # 2) 环境变量（覆盖）
        env = os.environ
        if env.get("AGENT_LLM_PROTOCOL"):
            cfg.protocol = env["AGENT_LLM_PROTOCOL"].strip().lower()
        if env.get("AGENT_LLM_BASE_URL"):
            cfg.base_url = env["AGENT_LLM_BASE_URL"].strip()
        if env.get("AGENT_LLM_MODEL"):
            cfg.model = env["AGENT_LLM_MODEL"].strip()
        # 兼容官方变量名，便于直接迁移
        if not cfg.base_url and env.get("ANTHROPIC_BASE_URL"):
            cfg.base_url = env["ANTHROPIC_BASE_URL"].strip()
            cfg.protocol = "anthropic"
        for k in ("AGENT_LLM_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
            if not cfg.api_key and env.get(k):
                cfg.api_key = env[k].strip()
                break
        for k in ("AGENT_LLM_MAX_TOKENS", "AGENT_MAX_TOKENS"):
            if env.get(k):
                try:
                    cfg.max_tokens = int(env[k])
                except ValueError:
                    pass
        if env.get("AGENT_LLM_TEMPERATURE"):
            try:
                cfg.temperature = float(env["AGENT_LLM_TEMPERATURE"])
            except ValueError:
                pass

        # 3) 推断协议
        if cfg.base_url and not env.get("AGENT_LLM_PROTOCOL"):
            b = cfg.base_url.lower()
            if "/v1/messages" in b or "anthropic" in b:
                cfg.protocol = "anthropic"
            elif any(k in b for k in ("ollama:11434", "11434", "v1/chat")):
                cfg.protocol = "openai"
        cfg.base_url = cfg.base_url.rstrip("/")
        return cfg

    def require_ready(self) -> None:
        if not self.base_url:
            raise ProviderNotConfigured(
                "未配置 LLM 端点（base_url 为空）",
                hint=(
                    "三种方式任一：\n"
                    "  1) export AGENT_LLM_BASE_URL=http://127.0.0.1:8080 AGENT_LLM_MODEL=qwen4\n"
                    "  2) export ANTHROPIC_BASE_URL=http://127.0.0.1:8080  (兼容官方变量名)\n"
                    "  3) 写 agent.config.json: {\"llm\":{\"protocol\":\"anthropic\","
                    "\"base_url\":\"http://127.0.0.1:8080\",\"model\":\"qwen4\"}}\n"
                    "本地 Basalt 原生支持 /v1/messages，无需任何转换网关。"
                ),
            )
        if not self.model:
            raise ProviderNotConfigured(
                "未配置模型名（model 为空）",
                hint="设置 AGENT_LLM_MODEL，例如 qwen4 / claude-sonnet-4。",
            )

    def redacted(self) -> dict:
        return {
            "protocol": self.protocol,
            "base_url": self.base_url,
            "model": self.model,
            "api_key": ("***" + self.api_key[-4:]) if self.api_key else "(none)",
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
        }


def _config_candidates() -> list[str]:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [
        os.path.join(os.getcwd(), "agent.config.json"),
        os.path.join(here, "agent.config.json"),
        os.path.join(os.path.expanduser("~"), ".comfy-local-agent", "agent.config.json"),
    ]


# ============================================================
# 统一消息
# ============================================================

@dataclass
class Msg:
    role: str
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    tool_call_id: str = ""

    def to_dict(self) -> dict:
        d = {"role": self.role, "content": self.content}
        if self.tool_calls:
            d["tool_calls"] = self.tool_calls
        if self.tool_call_id:
            d["tool_call_id"] = self.tool_call_id
        return d


@dataclass
class LLMReply:
    ok: bool
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    stop_reason: str = ""
    usage: dict = field(default_factory=dict)
    error: dict | None = None
    raw: Any = None


# ============================================================
# Provider
# ============================================================

class BaseProvider:
    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg

    def chat(self, messages: list[Msg], tools: list[dict] | None = None) -> LLMReply:
        raise NotImplementedError

    # ---------- 通用 HTTP ----------

    def _join(self, path: str) -> str:
        """把 base_url 与 path 拼成幂等的 URL。

        踩过的坑：绝大多数 OpenAI 兼容端（含官方 SDK 约定）文档里给的是
        `https://host/v1`，而我们内部 path 也带 `/v1`，直接相加就成了
        `https://host/v1/v1/chat/completions` → 404 resource not found。
        更阴的是：不带 key 时认证先于路由，返回 401 看起来一切正常；
        一旦带上正确的 key，认证通过、路由暴露，才突然变成 404。
        极易误判为「key 不对」或「模型名不对」。

        规则：base_url 已以 `/v1` 结尾，就去掉 path 的 `/v1` 前缀。
        """
        base = self.cfg.base_url.rstrip("/")
        p = path if path.startswith("/") else "/" + path
        if base.endswith("/v1") and p.startswith("/v1/"):
            p = p[len("/v1"):]
        return base + p

    def _post(self, path: str, payload: dict, headers: dict) -> tuple[int, dict | str]:
        url = self._join(path)
        body = json.dumps(payload).encode("utf-8")
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        h.update(headers)
        last: Exception | None = None
        for attempt in range(self.cfg.max_retries + 1):
            if attempt:
                time.sleep(0.6 * (2 ** (attempt - 1)))
            req = urllib.request.Request(url, data=body, headers=h, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.cfg.timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    try:
                        return resp.status, json.loads(raw)
                    except json.JSONDecodeError:
                        return resp.status, raw
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", "replace")
                # 4xx（除 429）不重试
                if e.code < 500 and e.code != 429:
                    return e.code, raw
                last = ProviderError(f"HTTP {e.code}: {raw[:300]}", retryable=True)
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last = ProviderError(
                    f"无法连接 LLM 端点 {self.cfg.base_url}: {e}",
                    hint="确认服务已启动；检查 base_url 与端口。",
                    retryable=True,
                )
        raise last or ProviderError("LLM 请求失败")


class AnthropicProvider(BaseProvider):
    """POST {base}/v1/messages —— Basalt / Claude 原生协议。"""

    def _headers(self) -> dict:
        h = {"anthropic-version": "2023-06-01"}
        if self.cfg.api_key:
            h["x-api-key"] = self.cfg.api_key
            h["authorization"] = f"Bearer {self.cfg.api_key}"
        h.update(self.cfg.extra_headers)
        return h

    def _split(self, messages: list[Msg]) -> tuple[str, list[dict]]:
        system_parts, conv = [], []
        for m in messages:
            if m.role == "system":
                system_parts.append(m.content)
                continue
            if m.role == "tool":
                # Anthropic: tool_result 必须放在 user 消息里
                conv.append({
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": m.tool_call_id,
                        "content": m.content or "(empty)",
                    }],
                })
                continue
            if m.role == "assistant" and m.tool_calls:
                blocks: list[dict] = []
                if m.content:
                    blocks.append({"type": "text", "text": m.content})
                for tc in m.tool_calls:
                    blocks.append({
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": tc["name"],
                        "input": tc.get("arguments") or {},
                    })
                conv.append({"role": "assistant", "content": blocks})
                continue
            conv.append({"role": m.role, "content": m.content})
        # 合并相邻同角色（Anthropic 要求 user/assistant 交替）
        merged: list[dict] = []
        for m in conv:
            if merged and merged[-1]["role"] == m["role"]:
                a, b = merged[-1]["content"], m["content"]
                if isinstance(a, str) and isinstance(b, str):
                    merged[-1]["content"] = a + "\n\n" + b
                else:
                    aa = a if isinstance(a, list) else [{"type": "text", "text": a}]
                    bb = b if isinstance(b, list) else [{"type": "text", "text": b}]
                    merged[-1]["content"] = aa + bb
            else:
                merged.append(m)
        if not merged or merged[0]["role"] != "user":
            merged.insert(0, {"role": "user", "content": "(start)"})
        return "\n\n".join(system_parts), merged

    def chat(self, messages: list[Msg], tools: list[dict] | None = None) -> LLMReply:
        self.cfg.require_ready()
        system, conv = self._split(messages)
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens,
            "messages": conv,
        }
        if system:
            payload["system"] = system
        if self.cfg.temperature is not None:
            payload["temperature"] = self.cfg.temperature
        if tools:
            payload["tools"] = [
                {
                    "name": t["function"]["name"],
                    "description": t["function"]["description"],
                    "input_schema": t["function"]["parameters"],
                }
                for t in tools
            ]

        status, data = self._post("/v1/messages", payload, self._headers())
        if status != 200 or not isinstance(data, dict):
            url = self._join("/v1/messages")
            if status == 404:
                hint = (
                    f"端点返回 404，先核对 URL 路径（模型名次之）。\n"
                    f"  实际请求：POST {url}\n"
                    f"  base_url：{self.cfg.base_url}\n"
                    f"  base_url 填 https://your-host 或 https://your-host/v1 都可以，\n"
                    f"  插件会自动补成 /v1/messages，不会出现双 /v1。\n"
                    f"  若该服务只支持 OpenAI 协议，改 protocol=openai。"
                )
            else:
                hint = f"检查模型名、API key。实际请求：POST {url}"
            return LLMReply(ok=False, error={
                "code": "provider_error",
                "message": f"HTTP {status}: {str(data)[:400]}",
                "hint": hint,
                "retryable": status >= 500 or status == 429,
            }, raw=data)

        text_parts: list[str] = []
        calls: list[dict] = []
        for block in data.get("content") or []:
            btype = block.get("type")
            if btype == "text":
                text_parts.append(block.get("text") or "")
            elif btype == "tool_use":
                calls.append({
                    "id": block.get("id") or f"call_{len(calls)}",
                    "name": block.get("name"),
                    "arguments": block.get("input") or {},
                })
        return LLMReply(
            ok=True,
            text="\n".join(t for t in text_parts if t).strip(),
            tool_calls=calls,
            stop_reason=data.get("stop_reason") or "",
            usage=data.get("usage") or {},
            raw=data,
        )


class OpenAIProvider(BaseProvider):
    """POST {base}/v1/chat/completions —— Ollama / vLLM / 通用兼容端。"""

    def _headers(self) -> dict:
        h = {}
        if self.cfg.api_key:
            h["authorization"] = f"Bearer {self.cfg.api_key}"
        h.update(self.cfg.extra_headers)
        return h

    def chat(self, messages: list[Msg], tools: list[dict] | None = None) -> LLMReply:
        self.cfg.require_ready()
        conv: list[dict] = []
        for m in messages:
            if m.role == "tool":
                conv.append({
                    "role": "tool",
                    "tool_call_id": m.tool_call_id,
                    "content": m.content or "(empty)",
                })
            elif m.role == "assistant" and m.tool_calls:
                conv.append({
                    "role": "assistant",
                    "content": m.content or None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc.get("arguments") or {},
                                                        ensure_ascii=False),
                            },
                        }
                        for tc in m.tool_calls
                    ],
                })
            else:
                conv.append({"role": m.role, "content": m.content})

        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": conv,
            "max_tokens": self.cfg.max_tokens,
            "temperature": self.cfg.temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        status, data = self._post("/v1/chat/completions", payload, self._headers())
        if status != 200 or not isinstance(data, dict):
            # 404 几乎总是「路径拼错」而不是「模型名不对」。把真实 URL 打在
            # hint 里，省得再靠猜。双 /v1 与漏 /v1 是两种最常见形态。
            url = self._join("/v1/chat/completions")
            if status == 404:
                hint = (
                    f"端点返回 404，通常不是模型名的问题，而是 URL 路径不对。\n"
                    f"  实际请求：POST {url}\n"
                    f"  base_url：{self.cfg.base_url}\n"
                    f"  正确写法（任选其一）：\n"
                    f"    base_url = https://your-host/v1   → 自动拼成 /v1/chat/completions\n"
                    f"    base_url = https://your-host      → 自动补 /v1/chat/completions\n"
                    f"  若该服务不提供 OpenAI 协议，改 protocol=anthropic 试 /v1/messages。"
                )
            else:
                hint = (
                    f"检查模型名与端点。实际请求：POST {url}"
                )
            return LLMReply(ok=False, error={
                "code": "provider_error",
                "message": f"HTTP {status}: {str(data)[:400]}",
                "hint": hint,
                "retryable": status >= 500 or status == 429,
            }, raw=data)

        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                parsed = {"__raw__": raw_args}
            calls.append({
                "id": tc.get("id") or f"call_{len(calls)}",
                "name": fn.get("name"),
                "arguments": parsed,
            })
        return LLMReply(
            ok=True,
            text=(msg.get("content") or "").strip(),
            tool_calls=calls,
            stop_reason=choice.get("finish_reason") or "",
            usage=data.get("usage") or {},
            raw=data,
        )


def create_provider(cfg: LLMConfig) -> BaseProvider:
    if cfg.protocol == "openai":
        return OpenAIProvider(cfg)
    return AnthropicProvider(cfg)
