"""SEC-3 输出侧防线：脱敏 + 水印 + 复制尾注。

PRD SEC-3 原文：

> 脱敏（VIN/车牌/手机号/身份证）+ 二次校验；引用权限复检；数值/件号事实自检
> （差集比对）；空检索固定"未找到"模板；不代替维修/安全/合规决策；
> **L2/L3 叠加水印（用户 ID+时间）**。

PRD 第 12 章：

> **水印与导出**：L2/L3 答案导出叠加不可见水印 + 审批；
> 复制答案强制带走构型/效力/免责尾注。

**三件事的分工**：

| 能力 | 解决什么 | 落点 |
|---|---|---|
| **脱敏** | 答案里混进了个体标识符（VIN / 车牌 / 手机号 / 身份证） | :class:`OutputRedactor` |
| **水印** | 答案被截图外发（VA-18）后无法追溯来源 | :class:`WatermarkStamper` |
| **复制尾注** | 答案被复制出去时丢失构型 / 效力 / 免责 —— 脱离语境就变成"通用结论" | :func:`build_copy_footer` |

**为什么脱敏放在出口而不是入口**：
入口脱敏（过滤用户提问）会把"我的车 VIN 是 XXX，帮我查召回"这类**正常诉求**
变成查不了召回 —— 而 PRD 2.5 已经给了正解：**个体数据一律 deep link**，
知识中枢只答规则级内容。出口脱敏保证的是"个体标识符不进最终答案"，
既不破坏功能，又防止答案被复制后成为个体数据载体。

**水印为什么只对 L2/L3**：
L0 公开内容本身没有敏感性，叠水印只会让所有公开答案都带追踪串，
反而降低信噪比。L2/L3 才是真正需要"截图可追溯"的内容。

**水印用不可见字符**：用零宽字符把追踪信息编码进答案文本。
肉眼看不见，但复制出去、截图 OCR 后仍在 —— 这才是"不可见水印"的意义。
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from vnokh.domain.enums import SecLevel

# ============================ 脱敏（SEC-3 / SEC-4） ============================

#: 标识符类型 → 检测正则。
#:
#: **车联网特有项**：VIN（17 位，ISO 3779）、车牌（含省份简称的普通车牌 +
#: 新能源 8 位牌）、行程轨迹不作为标识符处理（PRD 2.5 说不索引）。
_IDENTIFIER_PATTERNS: dict[str, re.Pattern[str]] = {
    # VIN —— ISO 3779 标准 17 位，不含 I / O / Q
    # 用显式字符类而不是 [L-HJ-NPR-Z] —— 后者的 "J-N" 区间写法有歧义，
    # 写错就是静默的漏匹配。这里逐个列出允许的字母。
    "vin": re.compile(r"\b[ABCDEFGHJKLMNPRSTUVWXYZ0-9]{17}\b"),
    # 车牌 —— 普通车牌（省份简称 + 字母 + 5 位）与新能源（省份简称 + 字母 + 6 位）
    "plate": re.compile(
        r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
        r"[A-Z][A-Z0-9]{5,6}"
    ),
    # 手机号 —— 中国大陆 11 位
    "phone": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    # 身份证 —— 18 位（含校验位 X）
    "id_card": re.compile(r"(?<![0-9A-Za-z])\d{17}[\dXx](?![0-9A-Za-z])"),
    # 银行卡 —— 16~19 位（带空格/短横分隔）
    "bank_card": re.compile(r"(?<!\d)(?:\d{4}[ -]?){3}\d{1,4}(?!\d)"),
}

#: 各类标识符的遮蔽占位符。
_MASK_PLACEHOLDERS: dict[str, str] = {
    "vin": "[VIN已脱敏]",
    "plate": "[车牌已脱敏]",
    "phone": "[手机号已脱敏]",
    "id_card": "[身份证已脱敏]",
    "bank_card": "[卡号已脱敏]",
}

#: 单条答案里同类标识符最多保留几个**原文**。
#:
#: 取 0 = **全部遮蔽**，不保留任何原文。
#:
#: 为什么不做"首次出现保留原文"这种折中：
#: 出口脱敏的职责是"个体标识符不进最终答案"，而不是"让用户确认系统认对了车"。
#: 保留一个原文就等于**放行一个原文** —— 答案一旦被复制、截图外发（VA-18），
#: 这个原文就跟着出去了，脱敏形同虚设。
#:
#: 用户要看自己的 VIN 是哪台车，路径是 **deep link**（PRD 2.5），
#: 不是在答案正文里回显 —— 这正是 PRD 对个体数据的既定处置方式。
MAX_PLAINTEXT_PER_KIND = 0

#: 脱敏处理的顺序 —— **必须先长后短**。
#:
#: 身份证（18 位）必须先于银行卡（16~19 位）处理，否则身份证会被银行卡
#: 正则先吃掉（银行卡正则允许 16~19 位连续数字）。
_REDACTION_ORDER: tuple[str, ...] = (
    "id_card",
    "bank_card",
    "vin",
    "plate",
    "phone",
)


@dataclass(frozen=True, slots=True)
class RedactionResult:
    """一次脱敏的结果。"""

    #: 脱敏后的文本
    text: str
    #: 本次遮蔽的标识符类型（去重、按处理顺序）
    kinds: tuple[str, ...] = ()
    #: 命中的标识符总数
    count: int = 0
    #: 审计用的明细（类型 → 命中次数）
    detail: dict[str, int] = field(default_factory=dict)

    @property
    def redacted(self) -> bool:
        return self.count > 0


class OutputRedactor:
    """出口脱敏器（SEC-3 / SEC-4）。

    **只作用于出口** —— 生成后的答案正文与引用原文片段。
    不动用户提问（入口不在本类职责内）。

    **幂等**：对同一段文本跑两次，第二次不应该再产生新的遮蔽
    —— 因为占位符本身不匹配任何标识符正则。
    """

    def redact(self, text: str) -> RedactionResult:
        """遮蔽文本中的个体标识符。"""
        if not text:
            return RedactionResult(text=text)

        detail: dict[str, int] = {}
        total = 0

        for kind in _REDACTION_ORDER:
            pattern = _IDENTIFIER_PATTERNS[kind]
            placeholder = _MASK_PLACEHOLDERS[kind]
            hits: list[str] = []

            def _replace(
                match: re.Match[str],
                *,
                _placeholder: str = placeholder,
                _hits: list[str] = hits,
            ) -> str:
                # 用默认参数绑定循环变量 —— 闭包晚绑定会拿到最后一次迭代的 kind，
                # 导致所有类型都被替换成同一个占位符。
                _hits.append(match.group(0))
                return _placeholder if len(_hits) > MAX_PLAINTEXT_PER_KIND else match.group(0)

            text = pattern.sub(_replace, text)
            total += len(hits)

            if hits:
                detail[kind] = len(hits)

        kinds = tuple(k for k in _REDACTION_ORDER if k in detail)
        return RedactionResult(
            text=text,
            kinds=kinds,
            count=total,
            detail=detail,
        )

    def redact_answer(
        self, answer_text: str, quotes: list[str]
    ) -> tuple[str, list[str], RedactionResult]:
        """对答案正文与每条引用原文分别脱敏。

        返回 ``(答案正文, 引用原文列表, 合并后的脱敏结果)``。
        """
        main = self.redact(answer_text)
        out_quotes: list[str] = []
        merged = dict(main.detail)
        total = main.count
        for q in quotes:
            r = self.redact(q)
            out_quotes.append(r.text)
            total += r.count
            for k, v in r.detail.items():
                merged[k] = merged.get(k, 0) + v
        kinds = tuple(k for k in _REDACTION_ORDER if k in merged)
        return main.text, out_quotes, RedactionResult(
            text=main.text, kinds=kinds, count=total, detail=merged
        )


# ============================ 水印（SEC-3 / VA-18） ============================

#: 两个零宽字符 —— 分别代表 bit 0 / bit 1。
#:
#: 选用 U+200B（零宽空格）与 U+200C（零宽非连接符）：
#: 它们在绝大多数字体与渲染器里不占位、不显示，但会被复制/OCR 保留。
#:
#: 用 ``chr()`` 而不是字面量 —— 字面量在源码里不可见，
#: 肉眼无法核对，写错一个字符就是静默的编码错位。
_ZERO_WIDTH_BIT_CHARS: tuple[str, str] = (chr(0x200B), chr(0x200C))

#: 载荷最长字节数（16 bit 长度前缀的上限）。
_WATERMARK_MAX_BYTES = 0xFFFF


def _emit_bits(value: int, width: int) -> list[str]:
    return [
        _ZERO_WIDTH_BIT_CHARS[(value >> shift) & 1]
        for shift in range(width - 1, -1, -1)
    ]


def _encode_watermark(payload: str) -> str:
    """把追踪串编码成零宽字符序列。

    帧格式：16 bit 字节长度 + UTF-8 载荷（每字节 8 bit）。

    用长度前缀而不是“再编一段结束哨兵”：哨兵本身也是零宽字符，
    和解码器分不开，多出来的 bit 会被当成载荷尾巴
    （``trace-9`` 解成 ``trace-94`` 就是这么来的）。
    直接编 UTF-8，分隔符 ``|`` 不用再借一层字母表。
    """
    data = payload.encode("utf-8")[:_WATERMARK_MAX_BYTES]
    chars = _emit_bits(len(data), 16)
    for byte in data:
        chars.extend(_emit_bits(byte, 8))
    return "".join(chars)


def _leading_bits(text: str) -> list[int]:
    """只取开头连续的零宽 bit，遇到正文即停。"""
    bits: list[int] = []
    for ch in text:
        if ch == _ZERO_WIDTH_BIT_CHARS[0]:
            bits.append(0)
        elif ch == _ZERO_WIDTH_BIT_CHARS[1]:
            bits.append(1)
        else:
            break
    return bits


def _bits_to_int(bits: list[int]) -> int:
    value = 0
    for bit in bits:
        value = (value << 1) | bit
    return value


def _decode_watermark(text: str) -> str:
    """从文本开头解回追踪串。长度不够或截断时返回空串。"""
    bits = _leading_bits(text)
    if len(bits) < 16:
        return ""
    nbytes = _bits_to_int(bits[:16])
    need = 16 + nbytes * 8
    if nbytes == 0 or len(bits) < need:
        return ""
    raw = bytearray()
    for i in range(nbytes):
        start = 16 + i * 8
        raw.append(_bits_to_int(bits[start : start + 8]))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


@dataclass(frozen=True, slots=True)
class WatermarkInfo:
    """水印载荷。"""

    user_id: str
    timestamp: dt.datetime
    trace_id: str = ""

    def payload(self) -> str:
        """追踪串 —— 含用户 ID、时间与 trace（追溯到具体那一次问答）。"""
        stamp = self.timestamp.strftime("%Y%m%d%H%M%S")
        base = f"{self.user_id}|{stamp}"
        return f"{base}|{self.trace_id}" if self.trace_id else base


class WatermarkStamper:
    """L2/L3 答案的不可见水印（SEC-3 末句 / VA-18）。

    **只对 L2/L3 生效** —— L0 公开内容叠水印没有意义，
    只会让公开答案都带追踪串，把信噪比拉低。
    """

    def needs_watermark(self, sec_level: int) -> bool:
        """是否需要加水印（L2 / L3）。"""
        return sec_level >= int(SecLevel.L2_RESTRICTED)

    def stamp(self, text: str, info: WatermarkInfo) -> str:
        """在文本开头埋入不可见水印。

        结构：``<长度前缀 + 零宽载荷> 正文``。
        零宽字符不占位，复制出去后仍能解回用户 ID 与时间。
        """
        if not text:
            return text
        return f"{_encode_watermark(info.payload())}{text}"

    @staticmethod
    def extract(text: str) -> str:
        """从文本开头解出水印载荷（追溯用）。"""
        if not text:
            return ""
        return _decode_watermark(text)


# ============================ 复制尾注（第 12 章） ============================

def build_copy_footer(
    *,
    variant_text: str | None = None,
    authority_statement: str | None = None,
    disclaimer: str | None = None,
) -> str:
    """构造复制答案时必须带上的尾注。

    PRD 第 12 章：**"复制答案强制带走构型/效力/免责尾注"**。

    为什么强制：
    答案一旦被复制出去，就脱离了"当前构型 + 当前效力 + 当前免责"这个语境。
    一句"紧固扭矩 120 N·m"脱离构型就是**危险的通用结论** ——
    2021 款和 2023 款的扭矩不一样。尾注把语境一起带走，
    复制出去的答案才不会变成"放之四海皆准的错答案"。

    三项都缺时不返回空串（避免生成只有一个空行的尾注）。
    """
    parts: list[str] = []
    if variant_text:
        parts.append(f"适用构型：{variant_text}")
    if authority_statement:
        parts.append(f"依据效力：{authority_statement}")
    if disclaimer:
        parts.append(f"声明：{disclaimer}")
    if not parts:
        return ""
    return "\n— " + " ｜ ".join(parts)
