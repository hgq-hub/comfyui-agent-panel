"""ComfyUI 自定义智能体。

一个能直接操作 ComfyUI 画布的自主 agent：19 个工具、完整校验闭环、
零第三方依赖（仅需 Python 3.10+ 标准库）。
"""
from __future__ import annotations

__version__ = "1.0.0"
__all__ = ["comfy", "tools", "llm", "core", "run", "selftest", "mock_llm", "errors"]
