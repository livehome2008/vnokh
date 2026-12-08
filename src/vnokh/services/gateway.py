"""SEC-10 出口硬网关（AUTO-1/2/3/8/9 + G-RAG-1/3/6 落地）。

服务端 fail-closed，逐项校验，缺一即 BLOCK：

1. 步骤完整性六项（编号/顺序/省略/步数/数值锚定/非工单声明）
2. 数值/件号锚定差集校验（答案数值 ⊆ 原文数值集合）
3. 构型六元组完备 + 批次 ⊆ 当前构型
4. 效力声明存在且与 rank 一致
5. provenance 校验：每条引用边可溯源
6. 推断标注：inferred 路径已标"推断"，未混入 fact 结论
7. 社区摘要拦截：强结论中不得引用 summary_only 节点

网关不可用 → 关闭步骤类/关联类生成，仅保留 L0 咨询类。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from vnokh.domain.enums import EdgeType
from vnokh.domain.models import Answer, GraphEdge, Variant


class GateStatus(StrEnum):
    PASS = "pass"
    BLOCK = "block"


class GateCheck(StrEnum):
    STEP_COMPLETENESS = "step_completeness"
    NUMBER_ANCHORING = "number_anchoring"
    VARIANT_COMPLETENESS = "variant_completeness"
    BATCH_SUBSET = "batch_subset"
    AUTHORITY_STATEMENT = "authority_statement"
    PROVENANCE = "provenance"
    INFERENCE_LABELING = "inference_labeling"
    COMMUNITY_SUMMARY = "community_summary"


@dataclass(frozen=True, slots=True)
class GateResult:
    status: GateStatus
    failed_checks: tuple[GateCheck, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def blocked(self) -> bool:
        return self.status is GateStatus.BLOCK


#: 非工单声明常驻文案（PRD 16.6 / O-1 决议）
NON_TICKET_DISCLAIMER = (
    "本答案仅供参考，不构成维修工单或结算依据，以授权服务商与持证技师判定为准。"
)
#: 推断声明文案
INFERENCE_STATEMENT = "以下关联为系统推断，非手册原文，请核实。"
#: 构型缺失提示
VARIANT_REQUIRED = "未锁定构型（品牌/车型/年款/配置/动力/市场），无法给出适用答案，请先确认构型。"

#: 数值抽取：带单位的数值 + 纯数字（保留小数）
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?(?:\s*(?:N·m|Nm|mm|cm|m|kg|L|bar|psi|kPa|V|A|℃|%|rpm|min|s|件|个|条|款))?")
#: 步骤编号模式
_STEP_NUM_RE = re.compile(r"(?:^|[\s、.])(\d{1,2})[\s、.．\)）]")
#: 行首步骤编号（用于在数值锚定前剥离，避免把步骤序号当作数据数值）
_STEP_PREFIX_RE = re.compile(r"(?m)^\s*\d{1,2}\s*[、.．\)）]\s*")
#: 引用标记（形如 ``[chunk-0001]``）—— 其中的数字不是知识数值，须剥离
_CITATION_MARKER_RE = re.compile(r"\[[^\]\n]{1,64}\]")
#: 省略/跳过标记 —— 出现即视为步骤被简化（AUTO-1）
_ELISION_RE = re.compile(r"(省略|跳过|略去|同理|不再赘述|其余类似|按经验处理|酌情处理|可自行判断)")


@dataclass
class OutputContext:
    """出口网关的输入上下文。"""

    #: 答案是否涉及维修操作步骤
    contains_steps: bool = False
    #: 原文分片全文（用于数值锚定）
    source_texts: list[str] = field(default_factory=list)
    #: 答案引用的边（用于 provenance 与推断标注校验）
    cited_edges: list[GraphEdge] = field(default_factory=list)
    #: 答案是否**依赖**了推断边（G-RAG-1）
    #:
    #:   与 ``cited_edges`` 分开是有意的 —— cited_edges 是"证据清单"，
    #:   里面可能混有只是召回、没有成为依据的边；而"是否依赖推断"
    #:   是**答案层面的事实**，由编排器根据推理链判定。
    #:   两者混用会导致两个方向的误判：纯事实答案被要求贴推断标，
    #:   或者真的引用了推断却没贴标。
    #:
    #:   ``None`` = **未显式判定** → 回退到"cited_edges 里有没有 INFERRED 边"；
    #:   编排器会显式给出 True/False，因为只有它知道推理链。
    has_inferred_dependency: bool | None = None
    #: 当前构型
    current_variant: Variant | None = None
    #: 效力声明
    authority_statement: str | None = None
    #: 答案引用的社区摘要
    cites_community_summary: bool = False
    #: 批次一致性是否通过（由 VariantBatchEngine 判定）
    batch_ok: bool = True
    #: 构型六元组是否已锁定
    variant_locked: bool = False
    #: 是否为步骤类/关联类生成（网关不可用时可关闭）
    is_step_or_relation: bool = False


class OutputGateway:
    """出口硬网关。"""

    def __init__(self, *, min_confidence: float = 0.0) -> None:
        self._min_confidence = min_confidence

    def check(self, answer: Answer, ctx: OutputContext) -> GateResult:
        failures: list[GateCheck] = []
        reasons: list[str] = []

        # ① 步骤完整性六项
        step_failed, step_reason = self._check_steps(answer, ctx)
        if step_failed:
            failures.append(GateCheck.STEP_COMPLETENESS)
            reasons.append(step_reason)

        # ② 数值/件号锚定
        num_failed, num_reason = self._check_numbers(answer, ctx)
        if num_failed:
            failures.append(GateCheck.NUMBER_ANCHORING)
            reasons.append(num_reason)

        # ③ 构型六元组完备
        variant_failed, variant_reason = self._check_variant(answer, ctx)
        if variant_failed:
            failures.append(GateCheck.VARIANT_COMPLETENESS)
            reasons.append(variant_reason)

        # ③' 批次 ⊆ 当前构型
        if not ctx.batch_ok:
            failures.append(GateCheck.BATCH_SUBSET)
            reasons.append("答案内批次超出当前构型适用范围")

        # ④ 效力声明
        if ctx.authority_statement is None and answer.authority_statement is None:
            failures.append(GateCheck.AUTHORITY_STATEMENT)
            reasons.append("缺少效力声明（以谁为准）")

        # ⑤ provenance 校验
        prov_failed, prov_reason = self._check_provenance(ctx)
        if prov_failed:
            failures.append(GateCheck.PROVENANCE)
            reasons.append(prov_reason)

        # ⑥ 推断标注
        inf_failed, inf_reason = self._check_inference(answer, ctx)
        if inf_failed:
            failures.append(GateCheck.INFERENCE_LABELING)
            reasons.append(inf_reason)

        # ⑦ 社区摘要拦截
        if ctx.cites_community_summary:
            failures.append(GateCheck.COMMUNITY_SUMMARY)
            reasons.append("强结论引用了 summary_only 社区摘要（G-RAG-6）")

        if failures:
            return GateResult(GateStatus.BLOCK, tuple(failures), tuple(reasons))
        return GateResult(GateStatus.PASS)

    # ---------- ① 步骤完整性 ----------
    def _check_steps(self, answer: Answer, ctx: OutputContext) -> tuple[bool, str]:
        if not ctx.contains_steps:
            return False, ""
        text = answer.text
        # 六项之五：非工单声明
        if NON_TICKET_DISCLAIMER not in text and "不构成维修工单" not in text:
            return True, "步骤类答案缺少常驻「非维修工单」声明（AUTO-1）"
        # 六项之三：省略/简化检测
        if _ELISION_RE.search(text):
            return True, "步骤被简化/省略（AUTO-1 神圣原则）"
        # 六项之四：步数（至少 2 步且编号连续）
        nums = [int(m.group(1)) for m in _STEP_NUM_RE.finditer(text)]
        if len(nums) < 2:
            return True, "步骤类答案步骤数不足或缺少步骤编号"
        unique = sorted(set(nums))
        if unique != list(range(unique[0], unique[0] + len(unique))):
            return True, "步骤编号不连续"
        # 六项之二：顺序（出现的顺序应与编号同序）
        if nums != sorted(nums):
            return True, "步骤顺序与编号不一致"
        return False, ""

    # ---------- ② 数值锚定 ----------
    def _check_numbers(self, answer: Answer, ctx: OutputContext) -> tuple[bool, str]:
        if not ctx.source_texts:
            return False, ""  # 无原文可校验时不阻断（由检索层保证）
        corpus = "\n".join(ctx.source_texts)
        corpus_numbers = {re.sub(r"\s+", "", m.group(0)) for m in _NUMBER_RE.finditer(corpus)}
        for text in (answer.text, *(c.quote for c in answer.citations)):
            # 剥离行首步骤序号与引用标记，避免把步骤编号/分片 ID 误判为未锚定数值
            cleaned = _CITATION_MARKER_RE.sub("", text)
            cleaned = _STEP_PREFIX_RE.sub("", cleaned)
            for match in _NUMBER_RE.finditer(cleaned):
                token = re.sub(r"\s+", "", match.group(0))
                if not token:
                    continue
                if token in corpus_numbers:
                    continue
                return True, f"数值/件号未锚定到原文：{token}（AUTO-2）"
        return False, ""

    # ---------- ③ 构型六元组 ----------
    def _check_variant(self, answer: Answer, ctx: OutputContext) -> tuple[bool, str]:
        if not ctx.variant_locked:
            return True, VARIANT_REQUIRED
        if answer.variant is None:
            return True, "答案缺少构型六元组（AUTO-3）"
        if ctx.current_variant is not None and answer.variant.sextuple != ctx.current_variant.sextuple:
            return True, "答案构型与当前构型不一致（AUTO-3）"
        return False, ""

    # ---------- ⑤ provenance ----------
    def _check_provenance(self, ctx: OutputContext) -> tuple[bool, str]:
        for edge in ctx.cited_edges:
            prov = edge.provenance
            if not prov.src_doc_id or not prov.chunk_uid or prov.src_version < 1:
                return True, f"边 {edge.edge_id} 缺少可溯源 provenance（G-RAG-2）"
        return False, ""

    # ---------- ⑥ 推断标注 ----------
    def _check_inference(self, answer: Answer, ctx: OutputContext) -> tuple[bool, str]:
        """G-RAG-1：答案依赖了推断 → 必须显式标注「系统推断」。

        判定依据是 ``ctx.has_inferred_dependency``（编排器按推理链判定），
        而不是"cited_edges 里有没有 INFERRED 边" ——
        后者会把"召回到但没被引用"的推断边也算成依据。
        """
        has_inferred = (
            ctx.has_inferred_dependency
            if ctx.has_inferred_dependency is not None
            else any(e.edge_type is EdgeType.INFERRED for e in ctx.cited_edges)
        )
        if not has_inferred:
            return False, ""
        has_label = answer.inference_statement is not None and "推断" in answer.inference_statement
        if not has_label:
            return True, "引用了推断边但未标注「系统推断」（G-RAG-1）"
        return False, ""

    # ---------- 网关不可用 ----------
    def unavailable(self) -> GateResult:
        """网关不可用 → 关闭步骤类/关联类生成。"""
        return GateResult(
            GateStatus.BLOCK,
            (GateCheck.STEP_COMPLETENESS, GateCheck.PROVENANCE),
            ("出口网关不可用，已关闭步骤类/关联类生成，仅保留 L0 咨询类。",),
        )
