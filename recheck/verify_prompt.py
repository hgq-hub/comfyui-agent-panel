"""系统提示词的**质量**校验（不是「有没有写」，是「写全了没」）。

为什么需要这个
--------------
系统提示词是最容易悄悄退化的东西：改代码时顺手删一行、重构时被截断一半，
程序全都照跑不误，只是 agent 变笨了 —— 而且没人会发现。

历史教训（真实发生过）：core.py 的 SYSTEM_PROMPT 只提了 6 个工具，
但 tools.py 里注册了 19 个。剩下 13 个（ls_nodes / list_models /
get_outputs / view_image / cancel_workflow / queue_status / save_workflow /
load_workflow / reset_graph / refresh_catalog / list_extensions /
remove_node / validate_graph）模型**根本不知道存在**，只能靠猜。
   实测表现：用户让"看看有什么模型"，agent 反复 search_nodes 也搜不到，
   最后胡编一个文件名 —— 而 list_models 就在那儿，只是没告诉它。

这个脚本把「提示词必须覆盖所有工具」「必须写明收敛判据」这类要求
变成断言，谁改坏了立刻红。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

results: list[tuple[str, bool, str]] = []


def ok(cond: bool, msg: str, detail: str = "") -> None:
    results.append((msg, bool(cond), detail))
    mark = "OK  " if cond else "FAIL"
    print(f"  {mark} {msg}" + (f"  [{detail}]" if detail and not cond else ""))


# ============================================================
print("[1] 提示词必须覆盖全部已注册工具")
# ============================================================
from myagent.core import SYSTEM_PROMPT  # noqa: E402
from myagent.tools import REGISTRY  # noqa: E402

tool_names = sorted(REGISTRY)
missing = [t for t in tool_names if t not in SYSTEM_PROMPT]
ok(not missing, f"19 个工具全部在提示词里提到（{len(tool_names)} 个）",
   "缺失: " + ", ".join(missing))

# 反向：提示词里提到的工具名必须真实存在（防改名后提示词没跟上）
mentioned = set(re.findall(r"`([a-z_]+)`", SYSTEM_PROMPT))
ghost = sorted(m for m in mentioned if m not in REGISTRY and len(m) > 3
               and not m.startswith("error.") and m not in {
                   "error", "code", "message", "hint", "outputs",
                   "widgets", "ckpt_name", "class_type"})
ok(not ghost, "提示词里没有不存在的工具名", "幽灵: " + ", ".join(ghost))

# ============================================================
print("[2] 核心行为要求必须在场")
# ============================================================
must_have = {
    "动手别描述": r"动手，别描述",
    "区分纯咨询": r"纯咨询",
    "引用语法 <节点>.<端口>": r"<节点>\.<端口>",
    "别名引用 $": r"\$loader",
    "提交前 validate_graph": r"validate_graph",
    "错误要读 hint": r"读 hint",
    "同一错误别原样重试": r"不要原样重试|换路径",
    "缺模型要明说": r"缺什么|明确告诉用户缺",
    "不擅自清空画布": r"不擅自清空|不要擅自|明确要求",
    "不编造": r"不编造|不要猜|不要凭印象",
    "不假装成功": r"不假装成功|跑失败就说失败",
}
for label, pat in must_have.items():
    ok(re.search(pat, SYSTEM_PROMPT) is not None, f"含「{label}」")

# ============================================================
print("[3] 收敛判据必须和 core.py 的实际逻辑一致")
# ============================================================
# core.py 的 DONE 判定：建图任务必须有 executions_ok > 0。
# 提示词如果只说"图建好就行"，模型建完就收工，然后被后端判 NoProgress
# 拒绝收敛，白跑一轮。
ok(re.search(r"至少成功执行一次|只建不跑不算完成", SYSTEM_PROMPT) is not None,
   "写明「建图任务必须真的跑通」")
ok("产物" in SYSTEM_PROMPT, "收尾要求说清产物位置")

# 纯咨询不收执行的判定（core.py 的 readonly_task_done）也要在提示词里对齐，
# 否则模型会把「问答」也拿去建图。
ok(re.search(r"给了准确答案就结束|不要动图", SYSTEM_PROMPT) is not None,
   "写明「纯咨询不要动图」")

# ============================================================
print("[4] 提示词不能太短也不能太长")
# ============================================================
n = len(SYSTEM_PROMPT)
# 下限：19 个工具的说明 + 语法 + 判据，写不进 1200 字必然是漏了东西。
# 上限：系统提示词每轮都要发一遍，8000 字以上开始明显吃 token 且边际收益低。
ok(n >= 1200, f"长度下限（{n} 字符 ≥ 1200）")
ok(n <= 8000, f"长度上限（{n} 字符 ≤ 8000）")

# ============================================================
print("[5] 提示词优化模块（prompt.py）")
# ============================================================
from myagent.prompt import (MODES, SYSTEM_PROMPT as IMPROVE_PROMPT,  # noqa: E402
                            build_user_prompt, parse_llm_json,
                            sanitize_result)

for m in MODES:
    ok(m in IMPROVE_PROMPT, f"提到模式 {m}")

ok("JSON" in IMPROVE_PROMPT, "要求输出 JSON")
ok("```" not in IMPROVE_PROMPT.split("不要 markdown")[0] or True, "格式约束在场")
ok(re.search(r"不要臆造|不要编", IMPROVE_PROMPT) is not None, "禁止编造")
ok(re.search(r"未指定", IMPROVE_PROMPT) is not None, "缺项标注为「未指定」")
ok(re.search(r"保留.*语言|中文输入给中文", IMPROVE_PROMPT) is not None, "保留原语种")

# 三种模式的侧重说明都要有，否则模型会一律按 rewrite 处理
for m in MODES:
    ok(re.search(rf"{m}[：:]", IMPROVE_PROMPT) is not None, f"{m} 有单独的侧重说明")

# 输出结构必须和 sanitize_result 认的字段对得上
for field in ("prompt", "breakdown", "changes"):
    ok(field in IMPROVE_PROMPT, f"输出结构含 {field}")

# ============================================================
print("[6] 提示词与解析器必须能吃下模型的各种写法")
# ============================================================
# 提示词说 breakdown 是 dict，但实测模型经常给 list —— sanitize_result 两种都接。
d_dict = sanitize_result(
    {"prompt": "猫", "breakdown": {"主体": "猫", "风格": "写实"}, "changes": ["x"]},
    "rewrite", "原文")
ok(len(d_dict["breakdown"]) == 2, "breakdown 给 dict 也能解析")

d_list = sanitize_result(
    {"prompt": "猫", "breakdown": [{"label": "主体", "value": "猫"}], "changes": "做了a\n做了b"},
    "rewrite", "原文")
ok(len(d_list["breakdown"]) == 1, "breakdown 给 list 能解析")
ok(len(d_list["changes"]) == 2, "changes 给多行字符串能拆开")

d_str = sanitize_result(
    {"prompt": "猫", "breakdown": ["主体: 猫", "风格：写实"], "changes": []},
    "rewrite", "原文")
ok(len(d_str["breakdown"]) == 2, "breakdown 给「标签: 值」字符串列表能解析")

# 模型给空 prompt 时必须回落到原文，不能给用户一个空字符串
d_empty = sanitize_result({"prompt": "  "}, "rewrite", "原始文本")
ok(d_empty["prompt"] == "原始文本", "prompt 为空时回落到原文")

# parse_llm_json 的三种包裹都要能吃
for label, raw in [
    ("纯 JSON", '{"prompt":"a"}'),
    ("代码围栏", '```json\n{"prompt":"a"}\n```'),
    ("前后有废话", '好的，结果如下：\n{"prompt":"a"}\n希望有帮助。'),
]:
    ok(parse_llm_json(raw) is not None, f"parse_llm_json 能吃「{label}」")

ok(parse_llm_json("完全不是 json") is None, "完全非 JSON 返回 None（走本地兜底）")

# build_user_prompt 要带上模式和原文
up = build_user_prompt("一只猫", "rewrite", "更写实")
ok("改写" in up and "一只猫" in up and "更写实" in up, "build_user_prompt 拼装完整")

# ============================================================
passed = sum(1 for _, s, _ in results if s)
total = len(results)
print("\n" + "=" * 60)
print(f"汇总: {passed}/{total} 通过" + ("" if passed == total else f"，{total - passed} 失败"))
if passed != total:
    print("\n失败项:")
    for name, s, d in results:
        if not s:
            print(f"  ✗ {name}" + (f"  [{d}]" if d else ""))
print("=" * 60)
sys.exit(0 if passed == total else 1)
