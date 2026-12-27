"""统一错误类型与错误码。

设计原则：
- 每个错误都携带机器可读的 `code`、人类可读的 `message`、以及可执行的 `hint`。
- `hint` 会被原样回灌给 LLM，构成"反馈与修正"闭环的依据。
- `retryable` 标识该错误是否值得重试（区分瞬时故障与契约错误）。
"""
from __future__ import annotations

from typing import Any


class AgentError(Exception):
    """所有本 agent 抛出异常的基类。"""

    code: str = "agent_error"
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        hint: str = "",
        detail: Any = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.detail = detail
        # 允许实例级覆盖类级默认值。
        # 之前这里不收 retryable，而 llm.py 在多处写了
        # `ProviderError(..., retryable=True)`，于是「网络连不上」这种最常见的
        # 故障会变成 TypeError: unexpected keyword argument 'retryable'，
        # 真实原因被异常类型盖掉，排查时看不到「无法连接」这句话。
        if retryable is not None:
            self.retryable = bool(retryable)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "retryable": self.retryable,
            "detail": self.detail,
        }


# ---------- 连接层 ----------

class ComfyUnavailable(AgentError):
    code = "comfy_unavailable"
    retryable = True


class ComfyHTTPError(AgentError):
    code = "comfy_http_error"

    def __init__(self, status: int, message: str, *, hint: str = "", detail: Any = None) -> None:
        super().__init__(f"HTTP {status}: {message}", hint=hint, detail=detail)
        self.status = status
        # 5xx 视为瞬时故障，4xx 视为契约错误
        self.retryable = status >= 500 or status == 429


# ---------- 图与校验层 ----------

class GraphError(AgentError):
    code = "graph_error"


class UnknownNode(GraphError):
    code = "unknown_node"


class UnknownClass(GraphError):
    code = "unknown_class"


class UnknownWidget(GraphError):
    code = "unknown_widget"


class TypeMismatch(GraphError):
    code = "type_mismatch"


class MissingInput(GraphError):
    code = "missing_input"


class GraphValidationError(GraphError):
    code = "graph_validation_error"


# ---------- 执行层 ----------

class NodeExecutionError(AgentError):
    code = "node_execution_error"
    retryable = True


class ExecutionTimeout(AgentError):
    code = "execution_timeout"
    retryable = True


# ---------- 工具层 ----------

class ToolNotFound(AgentError):
    code = "tool_not_found"


class ToolArgumentError(AgentError):
    code = "tool_argument_error"


# ---------- 模型层 ----------

class ProviderError(AgentError):
    code = "provider_error"
    retryable = True


class ProviderNotConfigured(AgentError):
    code = "provider_not_configured"

    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(
            message,
            hint=hint
            or (
                "配置 LLM 端点：设置环境变量 AGENT_LLM_BASE_URL + AGENT_LLM_MODEL，"
                "或写入 agent.config.json 的 llm 段。本地可用 Basalt 的 /v1/messages（Anthropic 协议）。"
            ),
        )


# ---------- 闭环层 ----------

class TurnBudgetExceeded(AgentError):
    code = "turn_budget_exceeded"


class ValidationExhausted(AgentError):
    code = "validation_exhausted"


class NoProgress(AgentError):
    """模型收敛但未产生任何实质进展——不能算成功。"""
    code = "no_progress"


class ExecutionFailed(AgentError):
    """工作流已提交但执行期失败（节点异常 / 中断）。"""
    code = "execution_failed"
    retryable = True


# ---------- 目录 / 扩展层 ----------

class CatalogStale(AgentError):
    code = "catalog_stale"


class ExtensionError(AgentError):
    code = "extension_error"


class ConfigError(AgentError):
    code = "config_error"
