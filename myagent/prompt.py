"""提示词优化：改写 / 补全 / 格式化。

设计要点（为什么单独一个模块）：
  1. **无 LLM 也必须能用**。用户在设置页还没填 API Key 时点「增强提示词」，
     如果直接报错，这个按钮就等于不存在。所以本地规则兜底是必须的，
     不是「有更好」而是「没有就废」。
  2. **输出要能直接复用**。返回的 `prompt` 是拿去就能粘进生成框的成品，
     不是「建议你这样写」的说明文。
  3. **纯函数优先**。`normalize` / `local_improve` / `parse_llm_json`
     都不碰网络，可以脱离 ComfyUI 环境单测（见 selftest T15）。

三种模式：
  rewrite  改写——把含糊的描述改具体（最常用）
  complete 补全——在原意基础上补齐缺失要素（风格/光照/构图/参数）
  format   格式化——几乎不改语义，只做结构化排版，便于复用和 diff
"""
from __future__ import annotations

import json
import re
from typing import Any

# 单个提示词的字符上限。防止用户误粘一整篇文档把上下文撑爆。
MAX_INPUT_CHARS = 4000

MODES = ("rewrite", "complete", "format")

MODE_LABELS = {
    "rewrite": "改写",
    "complete": "补全",
    "format": "格式化",
}


# ============================================================
# 系统提示
# ============================================================

SYSTEM_PROMPT = """你是 ComfyUI 的提示词工程师。用户会给你一段提示词，你需要优化它。

铁律：
1. 只输出 JSON，不要任何解释文字，不要 markdown 代码围栏。
2. 绝对不要臆造用户没提到的具体事实：人物身份、品牌名、具体数值（除非用户给了）。
   缺什么就在 breakdown 里标注「未指定」，不要编一个填进去。
3. prompt 字段必须是**可直接复制使用**的成品，单段纯文本，
   不要在里面写「建议」「可以」这类说明词。
4. 保留用户原文的语言（中文输入给中文输出，英文输入给英文输出）。

输出 JSON 结构（严格遵守）：
{
  "prompt": "优化后的完整提示词，单段或分行均可",
  "breakdown": {
    "主体": "...",
    "风格": "..."
  },
  "changes": ["改了什么，一句话一条"]
}

breakdown 是"维度 → 内容"的对照，键用中文，按重要性排序，可用：
主体 / 风格 / 光照 / 构图 / 画质 / 参数
（不适用就省略该条；用户没指定的写「未指定」，不要编）。

三种模式的侧重：
- rewrite：把含糊、口语化的描述改成模型能理解的具体表达。语义不变，更精确。
- complete：在保留原意的前提下，补齐专业出图需要的要素（光照、镜头、画质词等）。
- format：几乎不改语义，只做结构化排版。把逗号堆砌整理成有层次的短句分组。
"""


def build_user_prompt(text: str, mode: str, extra: str = "") -> str:
    """拼装发给模型的 user 消息。"""
    label = MODE_LABELS.get(mode, mode)
    parts = [f"模式：{label}", f"原始提示词：\n{text}"]
    if extra.strip():
        parts.append(f"额外要求：\n{extra.strip()}")
    return "\n\n".join(parts)


# ============================================================
# 纯函数：清洗与解析（可单测，不碰网络）
# ============================================================

def normalize(text: str) -> str:
    """把用户输入整理成干净的一行/多行文本。

    为什么需要：
      - 从网页/文档复制经常带全角空格、不换行空格（\\xa0）、零宽字符，
        粘进生成框后会被模型当成乱码片段，效果明显变差。
      - 多余空行会让提示词在 ComfyUI 节点里显示成一堆空白。
    """
    if not text:
        return ""
    s = str(text)
    # 零宽字符 + BOM：肉眼不可见但会污染 token
    s = s.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "")
    s = s.replace("\ufeff", "")
    # 不换行空格 → 普通空格；全角空格 → 普通空格
    s = s.replace("\xa0", " ").replace("\u3000", " ")
    # 统一换行符
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    # 行尾空白 / 连续空格
    s = "\n".join(line.rstrip() for line in s.split("\n"))
    s = re.sub(r"[ \t]{2,}", " ", s)
    # 连续空行压成一个
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def truncate(text: str, limit: int = MAX_INPUT_CHARS) -> tuple[str, bool]:
    """超长输入截断。返回 (文本, 是否被截断)。

    截断必须告知用户——静默截断会让用户以为后半段被「优化没了」。
    """
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def looks_like_chinese(text: str) -> bool:
    """粗判语种，用于本地兜底时选提示语。"""
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def split_segments(text: str) -> list[str]:
    """把逗号/顿号/换行堆砌的提示词拆成片段列表。

    支持中英文逗号、顿号、分号、换行。会丢掉空片段。
    """
    if not text:
        return []
    parts = re.split(r"[,，、;；\n]+", text)
    return [p.strip() for p in parts if p.strip()]


# 常见出图要素关键词。仅用于本地兜底的「已覆盖哪些维度」判断，
# 不追求完备——它只是给用户一个提示，不需要精确。
_ASPECT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "主体": (),   # 主体无法关键词判断，总是假定有
    "风格": ("风格", "style", "写实", "photo", "photorealistic", "anime",
             "动漫", "油画", "oil", "水彩", "watercolor", "赛博", "cyber",
             "3d", "render", "插画", "illustration", "国风", "pixel"),
    "光照": ("光", "light", "lighting", "backlight", "逆光", "柔光", "霓虹",
             "neon", "sunlight", "日照", "阴影", "shadow", "影调"),
    "构图": ("构图", "composition", "特写", "close-up", "全景", "wide",
             "俯视", "仰视", "top-down", "低角度", "low angle", "半身",
             "肖像", "portrait", "居中", "对称", "symmetr"),
    "画质": ("8k", "4k", "高清", "high resolution", "hdr", "细节", "detail",
             "sharp", "清晰", "masterpiece", "杰作", "best quality", "超清"),
}


def detect_aspects(text: str) -> dict[str, bool]:
    """判断文本里已经提到了哪些要素维度。供本地兜底给建议用。"""
    low = (text or "").lower()
    out: dict[str, bool] = {}
    for label, kws in _ASPECT_KEYWORDS.items():
        if not kws:
            out[label] = True   # 主体视为始终存在
            continue
        out[label] = any(k.lower() in low for k in kws)
    return out


def _fmt_segments(segs: list[str], per_line: int = 3) -> str:
    """把片段按每行 N 个排版——这是「格式化」模式的核心动作。

    为什么分行：单行 30 个逗号堆在一起没法看，也没法局部改。
    分组后每行聚焦一个语义块，改词、对比、diff 都方便。
    """
    if not segs:
        return ""
    lines = []
    for i in range(0, len(segs), per_line):
        chunk = segs[i:i + per_line]
        lines.append("，".join(chunk) if looks_like_chinese("".join(chunk))
                     else ", ".join(chunk))
    sep = "\n" if looks_like_chinese("".join(segs)) else "\n"
    return sep.join(lines)


def local_improve(text: str, mode: str = "rewrite") -> dict[str, Any]:
    """无 LLM 时的本地兜底。

    能做的事有限，但比「按钮点了没反应」强得多：
      - 清洗（零宽字符、全角空格、多余空白）
      - 去重（重复片段很常见，尤其手工反复追加时）
      - 结构化排版（format 模式几乎等价于完整能力）
      - 维度体检（告诉用户还缺哪些要素）

    做不到的：真正改写语义、补充专业描述。所以返回里 source="local"，
    前端要明确告诉用户「这是本地整理，接上模型效果更好」。
    """
    clean = normalize(text)
    segs = split_segments(clean)

    # 去重但保序：手工编辑提示词时重复片段极常见
    seen: set[str] = set()
    uniq: list[str] = []
    for s in segs:
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        uniq.append(s)

    removed = len(segs) - len(uniq)

    # 去重后的重建结果。原文用逗号堆砌的，重建也用分隔符连起来；
    # 原文是分行结构的，保持分行。
    #
    # ⚠️ 这里踩过一个「说做了其实没做」的坑：
    #   最初 rewrite 分支写的是 `final = clean`，也就是原封不动返回原文。
    #   但 changes 里照样会写「去掉了 N 个重复片段」（因为 removed > 0）。
    #   输入「猫，坐在窗台，阳光，猫」→ prompt 里两个"猫"都还在，
    #   却告诉用户已经去重了。**日志撒谎比不做事更糟**，
    #   用户会以为工具生效了，实际拿到的还是脏数据。
    if removed > 0:
        sep = "，" if looks_like_chinese(clean) else ", "
        deduped = sep.join(uniq)
    else:
        deduped = clean

    if mode == "format":
        final = _fmt_segments(uniq) if uniq else deduped
    elif mode == "complete":
        # 本地补全只能给建议，不能替用户编造内容——那会污染生成结果
        final = _fmt_segments(uniq) if len(uniq) > 3 else deduped
    else:
        # rewrite：只有本地清理和去重能力，不做语义改写。
        # 但「去掉的东西」必须真的从输出里消失。
        final = deduped

    aspects = detect_aspects(clean)
    changes: list[str] = []
    if clean != (text or "").strip():
        changes.append("清理了多余空白与不可见字符")
    if removed > 0:
        changes.append(f"去掉了 {removed} 个重复片段")
    if mode in ("format", "complete") and len(uniq) > 3:
        changes.append(f"把 {len(uniq)} 个片段按语义分行排版")

    missing = [k for k, v in aspects.items() if not v]
    if missing:
        changes.append("尚未提及的维度：" + "、".join(missing))

    if not changes:
        changes.append("原文已比较干净，未做修改")

    breakdown = []
    if uniq:
        # 没有 LLM 时，用前几个片段当「主体」，其余归到「细节」
        breakdown.append({"label": "主体", "value": uniq[0]})
        if len(uniq) > 1:
            breakdown.append({"label": "细节", "value": "，".join(uniq[1:6])})
    for label, covered in aspects.items():
        if label in ("主体",):
            continue
        breakdown.append({
            "label": label,
            "value": "已包含" if covered else "未指定",
        })

    return {
        "ok": True,
        "mode": mode,
        "prompt": final,
        "breakdown": breakdown,
        "changes": changes,
        "source": "local",
    }


# ============================================================
# 解析模型输出
# ============================================================

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S | re.I)


def parse_llm_json(raw: str) -> dict[str, Any] | None:
    """从模型回复里抠出 JSON。

    为什么不能直接 json.loads：
      模型即使被要求「只输出 JSON」，实践中仍常见三种包裹：
        1. ```json ... ``` 代码围栏
        2. 前面加了「好的，这是优化结果：」
        3. 尾部多一个句号或说明
    所以按「围栏内 → 首个 { 到末个 } → 整体」三级降级尝试。
    全失败返回 None，由调用方决定是否退回本地兜底。
    """
    if not raw or not raw.strip():
        return None
    text = raw.strip()

    candidates: list[str] = []

    m = _FENCE_RE.search(text)
    if m:
        candidates.append(m.group(1).strip())

    i, j = text.find("{"), text.rfind("}")
    if i >= 0 and j > i:
        candidates.append(text[i:j + 1])

    candidates.append(text)

    for c in candidates:
        try:
            d = json.loads(c)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(d, dict):
            return d
    return None


def sanitize_result(d: dict[str, Any], mode: str, fallback_text: str) -> dict[str, Any]:
    """把模型返回的 dict 整形成前端能直接渲染的形状。

    模型经常少字段、类型不对（breakdown 给成字符串、changes 给成一段话），
    这里逐一兜住，保证前端拿到的结构永远一致 —— 否则前端要写一堆 if。
    """
    prompt = d.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        prompt = fallback_text
    prompt = normalize(prompt)

    # breakdown：必须是 [{label, value}] 列表
    breakdown: list[dict[str, str]] = []
    raw_bd = d.get("breakdown")

    # 模型两种写法都会出现，必须都接住：
    #   提示词里示例给的是 [{"label":"主体","value":"猫"}]，
    #   但更常见的是一张"表"：{"主体":"猫","风格":"写实"}。
    # 只处理 list 的版本会把 dict 整段丢掉 —— 模型整理的分项会被全扔，
    # 前端显示"无分项"，用户看不出模型做了什么。
    if isinstance(raw_bd, dict):
        for k, v in raw_bd.items():
            label = str(k).strip()
            value = str(v).strip()
            if label and value:
                breakdown.append({"label": label, "value": value})

    if isinstance(raw_bd, list):
        for item in raw_bd:
            if isinstance(item, dict):
                label = str(item.get("label") or "").strip()
                value = str(item.get("value") or "").strip()
                if label and value:
                    breakdown.append({"label": label, "value": value})
            elif isinstance(item, str) and item.strip():
                # 模型有时给成 ["主体: 猫", "风格: 写实"]
                s = item.strip()
                for sep in (":", "：", "—", "-"):
                    if sep in s:
                        label, _, value = s.partition(sep)
                        if label.strip() and value.strip():
                            breakdown.append({
                                "label": label.strip(),
                                "value": value.strip(),
                            })
                        break
                else:
                    breakdown.append({"label": "要点", "value": s})

    # changes：必须是字符串列表
    changes: list[str] = []
    raw_ch = d.get("changes")
    if isinstance(raw_ch, list):
        changes = [str(x).strip() for x in raw_ch if str(x).strip()]
    elif isinstance(raw_ch, str) and raw_ch.strip():
        changes = [ln.strip("- •·\t ") for ln in raw_ch.split("\n")
                   if ln.strip("- •·\t ")]

    return {
        "ok": True,
        "mode": mode,
        "prompt": prompt,
        "breakdown": breakdown,
        "changes": changes,
        "source": "llm",
    }
