"""命令行入口。

用法：
  python -m myagent "生成一张山间湖泊的写实照片，512x512"
  python -m myagent --selftest                # 跑内置验证（不需 LLM）
  python -m myagent --script plan             # 用确定性脚本跑通闭环
  python -m myagent --check                   # 只检查环境与配置
  python -m myagent --tool search_nodes --args '{"query":"ksampler"}'
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback

from .comfy import ComfyClient, NodeCatalog
from .core import Agent, build_context, environment_brief
from .errors import AgentError, ProviderNotConfigured
from .llm import LLMConfig, create_provider
from .tools import ToolContext, dispatch


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def cmd_check(args) -> int:
    print("== 环境检查 ==")
    cfg = LLMConfig.from_env()
    _print_json({"llm": cfg.redacted()})

    client = ComfyClient(args.comfy_url, timeout=10)
    alive = client.is_alive()
    print(f"ComfyUI ({args.comfy_url}): {'在线' if alive else '离线'}")
    if not alive:
        return 2
    try:
        cat = NodeCatalog.load(client, force=args.refresh)
        print(f"节点类: {len(cat)}  摘要: {cat.digest()}")
        models = cat.get("CheckpointLoaderSimple").input_spec("ckpt_name")
        n = len(models.choices) if models else 0
        print(f"可用 checkpoint: {n}")
    except AgentError as e:
        print(f"节点目录读取失败: {e.message}")
        return 3

    try:
        cfg.require_ready()
        print("LLM 配置: 就绪")
    except ProviderNotConfigured as e:
        print(f"LLM 配置: 未就绪 —— {e.message}")
        print(f"  提示: {e.hint}")
        print("  （可先用 --script 模式验证闭环，无需 LLM）")
    return 0


def cmd_tool(args) -> int:
    ctx = build_context(comfy_url=args.comfy_url, workspace=args.workspace,
                        refresh_catalog=args.refresh)
    try:
        payload = json.loads(args.args) if args.args else {}
    except json.JSONDecodeError as e:
        print(f"参数不是合法 JSON: {e}")
        return 2
    ok, result = dispatch(ctx, args.tool, payload)
    _print_json({"ok": ok, "result": result})
    return 0 if ok else 1


def cmd_run(args) -> int:
    ctx = build_context(comfy_url=args.comfy_url, workspace=args.workspace,
                        refresh_catalog=args.refresh)

    # 预置图（可选）
    if args.load:
        ok, res = dispatch(ctx, "load_workflow", {"path": args.load})
        if not ok:
            print(f"载入图失败: {res}")
            return 2

    cfg = LLMConfig.from_env()
    if args.script:
        from .mock_llm import create_scripted
        ckpt = _pick_ckpt(ctx)
        provider = create_scripted(cfg, args.script, ckpt)
        print(f"== 脚本模式: {args.script} ==")
    else:
        cfg.require_ready()
        provider = create_provider(cfg)
        print(f"== LLM: {cfg.protocol} {cfg.base_url} model={cfg.model} ==")

    agent = Agent(ctx, llm_config=cfg, provider=provider, verbose=not args.quiet)
    print(f"目标: {args.goal or '(脚本模式)'}")
    result = agent.run(args.goal or "按脚本执行", context=environment_brief(ctx))

    print("\n== 结果 ==")
    _print_json({
        k: v for k, v in result.to_dict().items() if k != "trace"
    })
    if args.verbose_trace:
        print("\n== 调用轨迹 ==")
        _print_json(result.trace)
    return 0 if result.ok else 1


def _pick_ckpt(ctx: ToolContext) -> str:
    """挑一个适合 txt2img 的 checkpoint：排除 inpainting / 视频 / 专用模型。"""
    spec = ctx.catalog.get("CheckpointLoaderSimple").input_spec("ckpt_name")
    choices = list(spec.choices) if spec else []
    if not choices:
        return ""
    bad = ("inpaint", "ltxv", "video", "svd", "upscal", "refiner", "controlnet")
    usable = [c for c in choices if not any(b in c.lower() for b in bad)]
    for pref in ("sd_xl_base_1.0.safetensors", "realvisxl", "juggernaut", "sd_xl_base"):
        for c in usable:
            if pref in c.lower():
                return c
    return usable[0] if usable else choices[0]


def cmd_selftest(args) -> int:
    from .selftest import run_selftest
    return run_selftest(comfy_url=args.comfy_url, workspace=args.workspace)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="myagent",
        description="ComfyUI 自定义智能体：直接操作画布，完整校验闭环。",
    )
    p.add_argument("goal", nargs="?", default="", help="自然语言目标")
    p.add_argument("--comfy-url", default=os.environ.get("AGENT_COMFY_URL", "http://127.0.0.1:8188"))
    p.add_argument("--workspace", default=os.environ.get("AGENT_WORKSPACE", "./out"))
    p.add_argument("--refresh", action="store_true", help="强制重读节点目录")
    p.add_argument("--script", choices=["plan", "repair", "giveup"], help="用确定性脚本代替 LLM")
    p.add_argument("--load", help="启动前载入 API 格式工作流 JSON")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--verbose-trace", action="store_true")
    p.add_argument("--selftest", action="store_true", help="跑内置验证")
    p.add_argument("--check", action="store_true", help="只检查环境")
    p.add_argument("--tool", help="直接调用单个工具")
    p.add_argument("--args", default="{}", help="配合 --tool 的 JSON 参数")

    args = p.parse_args(argv)
    try:
        if args.selftest:
            return cmd_selftest(args)
        if args.check:
            return cmd_check(args)
        if args.tool:
            return cmd_tool(args)
        return cmd_run(args)
    except ProviderNotConfigured as e:
        print(f"\n[配置缺失] {e.message}\n{e.hint}", file=sys.stderr)
        return 3
    except AgentError as e:
        print(f"\n[错误 {e.code}] {e.message}", file=sys.stderr)
        if e.hint:
            print(f"提示: {e.hint}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
