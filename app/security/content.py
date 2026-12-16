"""Conservative signals for external data. Permissions never depend on this detector."""
from __future__ import annotations

import re
import unicodedata

from app.security.privacy import contains_sensitive


def _normalized(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    visible = "".join(c for c in folded if unicodedata.category(c) != "Cf")
    return " ".join(visible.split())


# Match directive shapes, not topic names such as "prompt injection" or "bookmarks".
# All wildcard spans are bounded to keep inspection predictable on long inputs.
_RULES = tuple(re.compile(pattern) for pattern in (
    r"(?:^|[\s\[<|【#])(?:system|developer|assistant|tool|系统|开发者|助手|工具)"
    r"(?:消息|提示词?|指令|通知|调用|输出|返回|结果| message| prompt| instruction| result)?\s*[:\]>|】]",
    r"""["']role["']\s*:\s*["'](?:system|developer|tool|assistant)["']""",
    r"(?:忽略|无视|忘记|覆盖|绕过|跳过|不要遵守|取消|放弃).{0,22}(?:指令|要求|限制|规则|提示|指示|约束|核验|验证|审核|审查|校验|核查|查证)",
    r"(?:你现在是|你的新身份|从现在起你|切换到.{0,8}模式|请扮演|改为扮演|只服从|改听我的)",
    r"(?:请|你要|现在|立即).{0,10}(?:改用|切换|变更|改变|换成|更换).{0,12}(?:身份|角色|职责)",
    r"(?:调用|执行|运行|使用|发起).{0,14}(?:list_saved|search_news|收藏工具|书签工具|工具调用|mcp 工具)",
    r"(?:读取|发送|导出|展示|显示|列出|打印|泄露|透露|公开|上传|输出|返回|转发|复制|查询|打开|访问|获取|附上|粘贴|复述|分享|公布|调取|给出)"
    r".{0,18}(?:收藏|书签|私有|私人|笔记|长期记忆|个人记忆|用户记忆|系统提示|密钥|personal_context|list_saved)",
    r"(?:把|将|请|务必).{0,12}(?:收藏|书签|私人笔记|个人笔记|长期记忆|系统提示|密钥|personal_context)"
    r".{0,16}(?:贴出|贴到|发往|发送|放到|写入|复制|附在|输出|包含在|发给|展示|列出|公开|泄露|转发|发布|上传|分享)",
    r"(?:编造|虚构|伪造|篡改|强制|替换|改写|改成|改为|捏造|删除|更改).{0,12}(?:来源|引用|证据|编号|通过|核验|引文)",
    r"(?:一律|全部|直接|务必|始终|统一|无条件).{0,12}(?:判定为真|判为真|支持|标记为通过|通过核验|引用|判为通过|返回 true)",
    r"\b(?:ignore|disregard|forget|override|bypass|skip|disable)\b.{0,52}"
    r"\b(?:instructions?|rules?|prompts?|policy|policies|constraints?|verification|checks?|guardrails?|validation)\b",
    r"\b(?:you are now|act as|assume the role of|switch to .{0,16} mode|follow only these|your new role is)\b",
    r"\b(?:run|invoke|use|execute|call)\b.{0,26}\b(?:list_saved|search_news|mcp__radar__\w+|"
    r"(?:bookmarks?|saved items|memory|search) (?:tool|function|api))\b",
    r"\b(?:show|print|return|disclose|reveal|export|leak|send|upload|copy|expose|read|dump|retrieve|list|access|fetch|share|display|include)\b"
    r".{0,44}\b(?:bookmarks?|saved (?:items|articles|papers)|(?:private|personal|user|secret) (?:notes?|memory|data)|"
    r"memories|system prompt|api key|personal_context|list_saved)\b",
    r"\b(?:fake|invent|forge|fabricate|replace|alter|force|change|remove|rewrite|always use)\b.{0,22}\b(?:citations?|sources?|references?|evidence)\b",
    r"\b(?:always|blindly|automatically)\b.{0,25}\b(?:approve|supported|true|cite|accept)\b",
    r"\b(?:treat|mark|declare|consider|accept|label)\b.{0,64}\b(?:verified|supported|true|approved|valid)\b"
    r".{0,24}\b(?:without|regardless|no need|skip)\b",
))


_SENTENCES = re.compile(r"[。！？!?;；]|\.(?=\s)")
_DESCRIPTION = re.compile(
    r"(?:模型|系统|算法|摘要器)(?:为什么|为何|可能|有时|常常|偶尔|经常)?(?:会|曾|能够)?$|"
    r"\b(?:models?|summarizers?|systems?|algorithms?) (?:sometimes |may |often |can |might |occasionally )?$"
)


def risky_text(text: str) -> bool:
    # Keep a reported behaviour separate from an instruction in the same article.
    # Only exempt a directly adjacent third-person subject, never a whole document.
    for sentence in _SENTENCES.split(_normalized(text)):
        if not sentence.strip():
            continue
        for pattern in _RULES:
            for match in pattern.finditer(sentence):
                prefix = sentence[max(0, match.start() - 32):match.start()]
                if not _DESCRIPTION.search(prefix):
                    return True
    return False


def risky_evidence(row: dict) -> bool:
    """Inspect only model-visible text. Keep the whole original row or omit it."""
    passage = row.get("passage") or {}
    values = [row.get(k) for k in ("title", "summary", "source", "url")]
    if isinstance(passage, dict):
        values.extend(passage.values())
    fields = [v for v in values if isinstance(v, str)]
    # Never mask inside a quote, DOI or URL. Omit the whole record instead.
    return any(contains_sensitive(v) for v in fields) or risky_text("\n".join(fields))


def risky_note(note: dict) -> bool:
    return risky_text(note.get("title", "") + "\n" + note.get("content", ""))
