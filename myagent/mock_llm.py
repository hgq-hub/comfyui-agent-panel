"""确定性 Mock Provider —— 用于可复现验证，不依赖任何外部 LLM。

它按预置脚本逐步返回 tool_calls，模拟一个"听话的模型"。
关键点：它走的是与真实 provider 完全相同的接口（chat(messages, tools)），
因此验证的是 agent 的完整闭环逻辑，而不是 mock 本身的逻辑。

脚本模式：
  plan    正常路径：搜索 → 建图 → 连线 → 设参 → 校验 → 执行
  repair  故意先犯错（类型不匹配），读取 error.hint 后自我修正
  giveup  故意死循环犯同一错误，验证修复预算耗尽后中止
"""
from __future__ import annotations

import json
from typing import Any

from .llm import BaseProvider, LLMConfig, LLMReply, Msg


class ScriptedProvider(BaseProvider):
    """按脚本返回 tool_calls 的假模型。"""

    def __init__(self, cfg: LLMConfig, script: str = "plan", ckpt: str = "",
                 batch_size: int = 8) -> None:
        super().__init__(cfg)
        self.script = script
        self.ckpt = ckpt
        self.batch_size = batch_size
        self.step = 0
        self.seen_tool_results: list[dict] = []

    # ---------- 主入口 ----------

    def chat(self, messages: list[Msg], tools: list[dict] | None = None) -> LLMReply:
        # 记录最近一条工具结果，供 repair 模式判断
        for m in reversed(messages):
            if m.role == "tool":
                try:
                    self.seen_tool_results.append(json.loads(m.content))
                except json.JSONDecodeError:
                    self.seen_tool_results.append({"raw": m.content})
                break

        steps = getattr(self, "_script_" + self.script)()
        if self.step >= len(steps):
            return LLMReply(ok=True, text=self._final_text(), stop_reason="end_turn")

        # 一轮内批量执行，模拟真实模型一次返回多个 tool_calls
        batch: list[dict] = []
        while self.step < len(steps) and len(batch) < self.batch_size:
            item = steps[self.step]
            self.step += 1
            if callable(item):
                item = item(self, messages)
            kind, name, args = item
            if kind == "text":
                # 文本收尾：停止本轮工具调用
                return LLMReply(ok=True, text=name, stop_reason="end_turn")
            batch.append({"id": f"call_{self.step}", "name": name, "arguments": args})
            # 执行类工具单独成轮：它的结果会决定后续走向
            if name in ("run_workflow", "validate_graph"):
                break

        if not batch:
            return LLMReply(ok=True, text=self._final_text(), stop_reason="end_turn")
        return LLMReply(ok=True, text="", tool_calls=batch, stop_reason="tool_use")

    def _final_text(self) -> str:
        return {
            "plan": "已构建并执行 SDXL 工作流，产物已保存到工作区。",
            "repair": "首次连线类型不匹配，依据错误提示改用 VAEDecode 后执行成功。",
            "giveup": "无法完成：反复遇到同一错误，已中止以避免无限重试。",
        }.get(self.script, "完成。")

    # ---------- 脚本 ----------

    def _script_plan(self) -> list:
        ckpt = self.ckpt
        return [
            ("tool", "list_models", {"kind": "checkpoint"}),
            (lambda self, msgs: ("tool", "add_node",
                {"class_type": "CheckpointLoaderSimple", "as": "loader",
                 "widgets": {"ckpt_name": ckpt}})),
            ("tool", "add_node", {"class_type": "CLIPTextEncode", "as": "pos"}),
            ("tool", "add_node", {"class_type": "CLIPTextEncode", "as": "neg"}),
            ("tool", "add_node", {"class_type": "EmptyLatentImage", "as": "latent",
                                  "widgets": {"width": 512, "height": 512, "batch_size": 1}}),
            ("tool", "connect", {"from": "$loader.CLIP", "to": "$pos.clip"}),
            ("tool", "connect", {"from": "$loader.CLIP", "to": "$neg.clip"}),
            ("tool", "set_widget", {"node": "$pos", "widget": "text",
                                    "value": "a serene mountain lake at sunrise, photorealistic"}),
            ("tool", "set_widget", {"node": "$neg", "widget": "text",
                                    "value": "blurry, low quality, watermark"}),
            ("tool", "add_node", {"class_type": "KSampler", "as": "sampler"}),
            ("tool", "connect", {"from": "$loader.MODEL", "to": "$sampler.model"}),
            ("tool", "connect", {"from": "$pos.CONDITIONING", "to": "$sampler.positive"}),
            ("tool", "connect", {"from": "$neg.CONDITIONING", "to": "$sampler.negative"}),
            ("tool", "connect", {"from": "$latent.LATENT", "to": "$sampler.latent_image"}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "seed", "value": 12345}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "steps", "value": 6}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "cfg", "value": 2.0}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "sampler_name", "value": "euler"}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "scheduler", "value": "normal"}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "denoise", "value": 1.0}),
            ("tool", "add_node", {"class_type": "VAEDecode", "as": "decode"}),
            ("tool", "connect", {"from": "$sampler.LATENT", "to": "$decode.samples"}),
            ("tool", "connect", {"from": "$loader.VAE", "to": "$decode.vae"}),
            ("tool", "add_node", {"class_type": "SaveImage", "as": "save",
                                  "widgets": {"filename_prefix": "agent_selftest"}}),
            ("tool", "connect", {"from": "$decode.IMAGE", "to": "$save.images"}),
            ("tool", "validate_graph", {}),
            ("tool", "run_workflow", {"timeout": 300}),
        ]

    def _script_repair(self) -> list:
        """故意制造类型错配 → 读到 hint → 自行修正 → 执行成功。

        模拟真实模型的试错：先错误地把 VAE 接到 latent_image（要 LATENT），
        失败后按 hint 改用 EmptyLatentImage 的 LATENT 输出。
        """
        ckpt = self.ckpt
        return [
            (lambda self, msgs: ("tool", "add_node",
                {"class_type": "CheckpointLoaderSimple", "as": "loader",
                 "widgets": {"ckpt_name": ckpt}})),
            ("tool", "add_node", {"class_type": "CLIPTextEncode", "as": "pos"}),
            ("tool", "add_node", {"class_type": "CLIPTextEncode", "as": "neg"}),
            ("tool", "add_node", {"class_type": "EmptyLatentImage", "as": "latent",
                                  "widgets": {"width": 256, "height": 256, "batch_size": 1}}),
            ("tool", "connect", {"from": "$loader.CLIP", "to": "$pos.clip"}),
            ("tool", "connect", {"from": "$loader.CLIP", "to": "$neg.clip"}),
            ("tool", "set_widget", {"node": "$pos", "widget": "text", "value": "a blue circle"}),
            ("tool", "set_widget", {"node": "$neg", "widget": "text", "value": "blurry"}),
            ("tool", "add_node", {"class_type": "KSampler", "as": "sampler"}),
            ("tool", "connect", {"from": "$loader.MODEL", "to": "$sampler.model"}),
            ("tool", "connect", {"from": "$pos.CONDITIONING", "to": "$sampler.positive"}),
            ("tool", "connect", {"from": "$neg.CONDITIONING", "to": "$sampler.negative"}),

            # ↓ 故意的类型错配：VAE 输出 VAE 类型，latent_image 要 LATENT
            ("tool", "connect", {"from": "$loader.VAE", "to": "$sampler.latent_image"}),

            # ↓ 读到 hint 后修正：改用 EmptyLatentImage 的 LATENT
            ("tool", "connect", {"from": "$latent.LATENT", "to": "$sampler.latent_image"}),

            ("tool", "set_widget", {"node": "$sampler", "widget": "seed", "value": 7}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "steps", "value": 4}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "cfg", "value": 1.5}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "sampler_name", "value": "euler"}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "scheduler", "value": "normal"}),
            ("tool", "set_widget", {"node": "$sampler", "widget": "denoise", "value": 1.0}),
            ("tool", "add_node", {"class_type": "VAEDecode", "as": "decode"}),
            ("tool", "connect", {"from": "$sampler.LATENT", "to": "$decode.samples"}),
            ("tool", "connect", {"from": "$loader.VAE", "to": "$decode.vae"}),
            ("tool", "add_node", {"class_type": "SaveImage", "as": "save",
                                  "widgets": {"filename_prefix": "agent_repair"}}),
            ("tool", "connect", {"from": "$decode.IMAGE", "to": "$save.images"}),
            ("tool", "validate_graph", {}),
            ("tool", "run_workflow", {"timeout": 300}),
        ]

    def _script_giveup(self) -> list:
        """永远请求不存在的节点类，验证修复预算耗尽→中止。"""
        return [("tool", "add_node", {"class_type": "ThisNodeDoesNotExist"})] * 30


def create_scripted(cfg: LLMConfig, script: str, ckpt: str = "") -> ScriptedProvider:
    return ScriptedProvider(cfg, script=script, ckpt=ckpt)
