"""Multi-agent workflow cho Day 24 Track 3 (L3A).

Luồng một case:

    coordinator ──task_assigned──▶ order-agent      (get_order, get_order_items)
                ──task_assigned──▶ payment-agent    (get_payments)
                ──task_assigned──▶ shipment-agent   (get_shipment)
                ──task_assigned──▶ refund-agent     (get_refunds)
                ──task_assigned──▶ policy-agent     (get_policy)
                ──task_assigned──▶ verifier         (không gọi tool)

Mỗi agent chỉ gọi tool của mình, ghi ``tool_result_consumed`` khi dùng evidence, rồi ``handoff``
kết quả về coordinator. Coordinator chọn agent theo ý chính trong lời khách (``read_claim``),
nhưng **kết luận luôn lấy từ evidence**, không lấy số liệu khách tự khai.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

MONEY_TOLERANCE = 0.01

CLAIM_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "REFUND",
        re.compile(r"refund for canceled|haven't received my refund|where is the refund", re.I),
    ),
    ("CANCELED", re.compile(r"cancel", re.I)),
    ("UNAVAILABLE", re.compile(r"out of stock|unavailable", re.I)),
    ("DELIVERY", re.compile(r"late|after the promised|never received", re.I)),
    ("PAYMENT", re.compile(r"charge|amount taken|payment|paid", re.I)),
]


def read_claim(message: str) -> str:
    for intent, pattern in CLAIM_RULES:
        if pattern.search(message):
            return intent
    return "UNKNOWN"



def parse_time(value: str | None) -> datetime | None:
    """'2018-04-29 08:00:00' hoặc '2018-04-29T08:00:00Z' -> datetime (không timezone)."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "").replace("T", " "))


def money(value: float) -> float:
    return round(float(value) + 1e-9, 2)


@dataclass
class Finding:
    """Kết luận mà một agent chuyên trách trả về coordinator."""

    primary_issue: str
    case_status: str
    confidence: float
    cause_code: str
    responsible: list[dict[str, Any]] = field(default_factory=list)
    refund_lines: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    policy_topic: str | None = None


@dataclass
class CaseContext:
    """Trạng thái của một case: evidence đã nhận, entity, xung đột nguồn."""

    case: dict[str, Any]
    gateway: ResilientGateway
    trace: TraceWriter
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)  # tool -> envelope
    used_refs: list[str] = field(default_factory=list)
    entities: dict[str, list[str]] = field(
        default_factory=lambda: {
            "order_ids": [],
            "item_ids": [],
            "seller_ids": [],
            "payment_references": [],
            "shipment_ids": [],
        }
    )
    data_conflicts: list[dict[str, Any]] = field(default_factory=list)
    refund_ids: set[str] = field(default_factory=set)  # refund_id thấy trong evidence

    @property
    def case_id(self) -> str:
        return self.case["case_id"]


    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=agent,
            decision_code=code,
        )

    def handoff(self, agent: str, code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=agent,
            target="coordinator",
            decision_code=code,
        )


    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any]:
        """Agent gọi một tool qua ResilientGateway và ghi lại rằng nó dùng evidence này.

        ``gateway.call`` tự retry lỗi tạm thời; hết retry thì raise GatewayError và CLI
        ghi fallback ``insufficient_evidence`` cho case (không đoán dữ liệu).
        """
        envelope = await self.gateway.call(tool, case_id=self.case_id, **args)
        ref = envelope["evidence_ref"]
        key = tool if tool != "get_policy" else f"get_policy:{args.get('topic')}"
        self.evidence[key] = envelope
        if ref not in self.used_refs:
            self.used_refs.append(ref)
        self.trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=agent,
            tool_name=tool,
            evidence_refs=[ref],
        )
        return envelope["data"]

    def add_entity(self, kind: str, *values: str | None) -> None:
        for value in values:
            if value and value not in self.entities[kind]:
                self.entities[kind].append(value)




async def order_agent(ctx: CaseContext, order_id: str, *, with_items: bool) -> tuple[dict, list]:
    """Tool: get_order, get_order_items. Trả (order, items)."""
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order = await ctx.fetch("order-agent", "get_order", order_id=order_id)
    if not order.get("found", True):
        ctx.handoff("order-agent", "ORDER_NOT_FOUND")
        return order, []
    ctx.add_entity("order_ids", order_id)
    items: list[dict[str, Any]] = []
    if with_items:
        data = await ctx.fetch("order-agent", "get_order_items", order_id=order_id)
        items = data.get("items") or []
        for item in items:
            ctx.add_entity("item_ids", item["item_id"])
            ctx.add_entity("seller_ids", item["seller_id"])
    ctx.handoff("order-agent", f"ORDER_FOUND_{order['order_status'].upper()}")
    return order, items


async def payment_agent(ctx: CaseContext, order_id: str) -> list[dict[str, Any]]:
    """Tool: get_payments. Trả các lần capture."""
    ctx.assign("payment-agent", "CHECK_PAYMENTS")
    data = await ctx.fetch("payment-agent", "get_payments", order_id=order_id)
    captures = [p for p in data.get("payments") or [] if p.get("status") == "captured"]
    for p in captures:
        ctx.add_entity("payment_references", p["payment_reference"])
    ctx.handoff("payment-agent", f"CAPTURES_{len(captures)}")
    return captures


async def shipment_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    """Tool: get_shipment."""
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    shipment = await ctx.fetch("shipment-agent", "get_shipment", order_id=order_id)
    if shipment.get("found", True):
        ctx.add_entity("shipment_ids", shipment.get("shipment_id"))
        ctx.handoff("shipment-agent", f"SHIPMENT_{str(shipment.get('status')).upper()}")
    else:
        ctx.handoff("shipment-agent", "SHIPMENT_NOT_FOUND")
    return shipment


async def refund_agent(ctx: CaseContext, order_id: str) -> list[dict[str, Any]]:
    """Tool: get_refunds."""
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    data = await ctx.fetch("refund-agent", "get_refunds", order_id=order_id)
    refunds = data.get("refunds") or []
    ctx.refund_ids.update(r["refund_id"] for r in refunds if r.get("refund_id"))
    ctx.handoff("refund-agent", f"REFUNDS_{len(refunds)}")
    return refunds


async def policy_agent(ctx: CaseContext, topic: str) -> dict[str, Any]:
    """Tool: get_policy. Luật nghiệp vụ quyết định tiền hoàn / bên chịu trách nhiệm."""
    ctx.assign("policy-agent", f"POLICY_{topic.upper()}")
    policy = await ctx.fetch("policy-agent", "get_policy", topic=topic)
    ctx.handoff("policy-agent", f"POLICY_{topic.upper()}_LOADED")
    return policy




def captured_total(captures: list[dict[str, Any]]) -> float:
    return money(sum(p["payment_value"] for p in captures))


def order_total(items: list[dict[str, Any]]) -> float:
    return money(sum(i["price"] + i["freight_value"] for i in items))


async def decide_canceled_or_unavailable(
    ctx: CaseContext, order: dict, order_id: str, issue: str
) -> Finding:
    """Đơn huỷ / hết hàng mà tiền đã bị trừ -> hoàn toàn bộ số đã capture (policy refund)."""
    captures = await payment_agent(ctx, order_id)
    await policy_agent(ctx, "refund")
    total = captured_total(captures)
    if total <= 0:

        return Finding(
            "unsupported_claim",
            "no_action",
            0.8,
            "NO_CAPTURED_PAYMENT",
            actions=["EXPLAIN_EVIDENCE_TO_CUSTOMER"],
            policy_topic="refund",
        )
    if issue == "canceled_order_paid":
        cause, responsible = (
            "ORDER_CANCELED_AFTER_CAPTURE",
            [{"party_type": "platform", "party_id": None}],
        )
    else:
        cause = "ITEM_UNAVAILABLE_AFTER_CAPTURE"
        sellers = ctx.entities["seller_ids"]
        responsible = [{"party_type": "seller", "party_id": s} for s in sellers] or [
            {"party_type": "seller", "party_id": None}
        ]
    return Finding(
        issue,
        "action_required",
        0.95,
        cause,
        responsible,
        refund_lines=[
            {
                "reason_code": "FULL_REFUND_CAPTURED_AMOUNT",
                "amount_brl": total,
                "entity_id": order_id,
            }
        ],
        actions=["REFUND_FULL_CAPTURED_AMOUNT"],
        policy_topic="refund",
    )


async def decide_refund(ctx: CaseContext, order: dict, order_id: str) -> Finding:
    """Khách hỏi tiền hoàn của đơn đã huỷ: xem trạng thái refund (policy refund_sla)."""
    refunds = await refund_agent(ctx, order_id)
    if not refunds:

        return await decide_canceled_or_unavailable(ctx, order, order_id, "canceled_order_paid")
    refund = max(refunds, key=lambda r: r.get("requested_at") or "")
    ctx.add_entity("payment_references", refund.get("payment_reference"))
    await policy_agent(ctx, "refund_sla")
    if refund["status"] == "failed":
        reason = str(refund.get("failure_reason") or "UNKNOWN").upper()
        return Finding(
            "refund_failed",
            "action_required",
            0.95,
            f"REFUND_FAILED_{reason}",
            [{"party_type": "payment_provider", "party_id": None}],
            refund_lines=[
                {
                    "reason_code": "REISSUE_FAILED_REFUND",
                    "amount_brl": money(refund["amount"]),
                    "entity_id": refund["refund_id"],
                }
            ],
            actions=["REISSUE_REFUND"],
            policy_topic="refund_sla",
        )
    if refund["status"] == "pending":
        received = parse_time(ctx.case.get("received_at"))
        expected = parse_time(refund.get("expected_by"))
        if received and expected and received <= expected:
            # Còn trong hạn SLA: không hoàn thêm, báo khách ngày dự kiến.
            return Finding(
                "refund_pending",
                "no_action",
                0.9,
                "REFUND_WITHIN_SLA",
                actions=["INFORM_CUSTOMER_REFUND_ETA"],
                policy_topic="refund_sla",
            )

        return Finding(
            "refund_pending",
            "needs_investigation",
            0.5,
            "REFUND_PAST_SLA",
            [{"party_type": "payment_provider", "party_id": None}],
            actions=["ESCALATE_TO_PAYMENT_PROVIDER"],
            policy_topic="refund_sla",
        )
    return Finding(
        "insufficient_evidence",
        "needs_investigation",
        0.3,
        f"UNKNOWN_REFUND_STATUS_{str(refund['status']).upper()}",
        [{"party_type": "unknown", "party_id": None}],
        actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )


async def decide_payment(ctx: CaseContext, order: dict, order_id: str, items: list) -> Finding:
    """Nhiều lần trừ tiền: trùng / thu thừa / trả nhiều phần hợp lệ (policy payments)."""
    captures = await payment_agent(ctx, order_id)
    await policy_agent(ctx, "payments")
    expected = order_total(items)
    total = captured_total(captures)

    seen: dict[tuple[str, float], dict] = {}
    duplicates: list[dict] = []
    for p in sorted(captures, key=lambda p: (p.get("captured_at") or "", p["payment_sequential"])):
        key = (p["authorization_id"], money(p["payment_value"]))
        if key in seen:
            duplicates.append(p)
        else:
            seen[key] = p
    if duplicates:
        return Finding(
            "duplicate_charge",
            "action_required",
            0.95,
            "DUPLICATE_CAPTURE_SAME_AUTHORIZATION",
            [{"party_type": "payment_provider", "party_id": None}],
            refund_lines=[
                {
                    "reason_code": "DUPLICATE_CAPTURE",
                    "amount_brl": money(p["payment_value"]),
                    "entity_id": p["payment_reference"],
                }
                for p in duplicates
            ],
            actions=["REFUND_DUPLICATE_CAPTURE"],
            policy_topic="payments",
        )

    if total > expected + MONEY_TOLERANCE:
        return Finding(
            "payment_mismatch",
            "action_required",
            0.95,
            "CAPTURED_ABOVE_ORDER_TOTAL",
            [{"party_type": "platform", "party_id": None}],
            refund_lines=[
                {
                    "reason_code": "OVERCHARGE_DIFFERENCE",
                    "amount_brl": money(total - expected),
                    "entity_id": order_id,
                }
            ],
            actions=["REFUND_OVERCHARGE_DIFFERENCE"],
            policy_topic="payments",
        )

    if len(captures) > 1 and abs(total - expected) <= MONEY_TOLERANCE:
        return Finding(
            "valid_split_payment",
            "no_action",
            0.9,
            "VALID_SPLIT_PAYMENT",
            actions=["EXPLAIN_SPLIT_PAYMENT"],
            policy_topic="payments",
        )

    if abs(total - expected) <= MONEY_TOLERANCE:
        return Finding(
            "unsupported_claim",
            "no_action",
            0.85,
            "PAYMENT_MATCHES_ORDER_TOTAL",
            actions=["EXPLAIN_EVIDENCE_TO_CUSTOMER"],
            policy_topic="payments",
        )

    return Finding(
        "payment_mismatch",
        "needs_investigation",
        0.4,
        "CAPTURED_BELOW_ORDER_TOTAL",
        [{"party_type": "unknown", "party_id": None}],
        actions=["ESCALATE_TO_MANUAL_REVIEW"],
        policy_topic="payments",
    )


async def decide_delivery(ctx: CaseContext, order: dict, order_id: str, items: list) -> Finding:
    """Giao trễ (seller hay logistics) hoặc lời khách sai (policy late_delivery, data_sources)."""
    shipment = await shipment_agent(ctx, order_id)
    await policy_agent(ctx, "late_delivery")

    order_delivered = order.get("order_delivered_customer_date")
    ship_delivered = shipment.get("delivered_at") if shipment.get("found", True) else None


    delivered = ship_delivered or order_delivered
    confidence = 0.9
    if order_delivered and ship_delivered and order_delivered != ship_delivered:
        sources = await policy_agent(ctx, "data_sources")

        rule = str(sources.get("delivery_date", "")).lower()
        trust_shipment = "shipment" in rule or "carrier" in rule
        delivered = ship_delivered if trust_shipment else order_delivered
        ctx.data_conflicts.append(
            {
                "field": "delivered_at",
                "sources": ["order.order_delivered_customer_date", "shipment.delivered_at"],
                "selected_source": "shipment.delivered_at"
                if trust_shipment
                else "order.order_delivered_customer_date",
                "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"
                if trust_shipment
                else "ORDER_RECORD_AUTHORITATIVE",
            }
        )
        ctx.trace.emit(
            case_id=ctx.case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code="DATA_CONFLICT_RESOLVED",
            evidence_refs=[ctx.evidence["get_policy:data_sources"]["evidence_ref"]],
        )
        confidence = 0.85

    estimated = shipment.get("estimated_delivery_date") or order.get(
        "order_estimated_delivery_date"
    )
    delivered_at, estimated_at = parse_time(delivered), parse_time(estimated)
    if delivered_at is None or estimated_at is None:

        return Finding(
            "insufficient_evidence",
            "needs_investigation",
            0.3,
            "DELIVERY_DATE_MISSING",
            [{"party_type": "unknown", "party_id": None}],
            actions=["ESCALATE_TO_MANUAL_REVIEW"],
            policy_topic="late_delivery",
        )


    if delivered_at.date() <= estimated_at.date():
        return Finding(
            "unsupported_claim",
            "no_action",
            confidence,
            "DELIVERED_ON_TIME",
            actions=["EXPLAIN_EVIDENCE_TO_CUSTOMER"],
            policy_topic="late_delivery",
        )


    handed = parse_time(
        shipment.get("handed_to_carrier_at") or order.get("order_delivered_carrier_date")
    )
    limits = [parse_time(i["shipping_limit_date"]) for i in items if i.get("shipping_limit_date")]
    latest_limit = max(limits) if limits else parse_time(shipment.get("shipping_limit_date"))
    freight = money(sum(i["freight_value"] for i in items))
    refund_lines = (
        [
            {
                "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                "amount_brl": freight,
                "entity_id": order_id,
            }
        ]
        if freight > 0
        else []
    )
    if handed is None or latest_limit is None:
        return Finding(
            "insufficient_evidence",
            "needs_investigation",
            0.3,
            "HANDOFF_DATE_MISSING",
            [{"party_type": "unknown", "party_id": None}],
            actions=["ESCALATE_TO_MANUAL_REVIEW"],
            policy_topic="late_delivery",
        )
    if handed > latest_limit:
        return Finding(
            "late_delivery_seller",
            "action_required",
            confidence,
            "SELLER_LATE_HANDOFF_TO_CARRIER",
            [{"party_type": "seller", "party_id": s} for s in ctx.entities["seller_ids"]]
            or [{"party_type": "seller", "party_id": None}],
            refund_lines=refund_lines,
            actions=["REFUND_FREIGHT_VALUE"],
            policy_topic="late_delivery",
        )
    return Finding(
        "late_delivery_logistics",
        "action_required",
        confidence,
        "CARRIER_TRANSIT_DELAY",
        [{"party_type": "logistics_provider", "party_id": shipment.get("carrier_id")}],
        refund_lines=refund_lines,
        actions=["REFUND_FREIGHT_VALUE"],
        policy_topic="late_delivery",
    )





def verify(ctx: CaseContext, output: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    assessment = output["assessment"]
    fin = output["financial_resolution"]
    lines_total = money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if lines_total != money(fin["recommended_refund_brl"]):
        problems.append("REFUND_TOTAL_MISMATCH")
    if assessment["case_status"] == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if assessment["case_status"] == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if assessment["primary_issue"] == "insufficient_evidence" and (
        fin["recommended_refund_brl"] > 0 or assessment["confidence"] > 0.5
    ):
        problems.append("INSUFFICIENT_EVIDENCE_TOO_CONFIDENT")
    if not 0 <= assessment["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    if not output["evidence_refs"] or any(r not in ctx.used_refs for r in output["evidence_refs"]):
        problems.append("UNKNOWN_EVIDENCE_REF")
    order_ids = ctx.case.get("referenced_order_ids") or []
    if any(o not in order_ids for o in output["affected_entities"]["order_ids"]):
        problems.append("ENTITY_OUT_OF_SCOPE")
    known_entities = {e for values in ctx.entities.values() for e in values} | ctx.refund_ids
    if any(line["entity_id"] not in known_entities for line in fin["refund_lines"]):
        problems.append("REFUND_ENTITY_UNKNOWN")
    return problems


def downgrade(output: dict[str, Any], problems: list[str]) -> dict[str, Any]:
    """Kiểm không qua thì hạ cấp: không hoàn tiền, chuyển người xem, confidence thấp."""
    output["assessment"]["case_status"] = "needs_investigation"
    output["assessment"]["confidence"] = min(output["assessment"]["confidence"], 0.3)
    output["financial_resolution"]["recommended_refund_brl"] = 0.0
    output["financial_resolution"]["refund_lines"] = []
    output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
    output["root_cause_analysis"]["ranked_causes"].append(
        {"cause_code": f"VERIFIER_{problems[0]}"[:80], "rank": 2}
    )
    return output




def build_output(ctx: CaseContext, finding: Finding) -> dict[str, Any]:
    refund_total = money(sum(line["amount_brl"] for line in finding.refund_lines))
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": ctx.case_id,
        "assessment": {
            "primary_issue": finding.primary_issue,
            "case_status": finding.case_status,
            "confidence": finding.confidence,
        },
        "affected_entities": ctx.entities,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": finding.cause_code[:80], "rank": 1}],
            "responsible_parties": finding.responsible,
        },
        "evidence_refs": list(ctx.used_refs),
        "data_conflicts": ctx.data_conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": refund_total,
            "refund_lines": finding.refund_lines,
        },
        "resolution_actions": finding.actions,
    }


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    ctx = CaseContext(case=case, gateway=gateway, trace=trace)
    intent = read_claim(case.get("customer_message", ""))
    order_ids = case.get("referenced_order_ids") or []

    if not order_ids:
        finding = Finding(
            "insufficient_evidence",
            "needs_investigation",
            0.2,
            "NO_ORDER_REFERENCED",
            [{"party_type": "unknown", "party_id": None}],
            actions=["REQUEST_ORDER_ID_FROM_CUSTOMER"],
        )
        output = build_output(ctx, finding)

        trace.emit(
            case_id=ctx.case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code="PASS_NO_EVIDENCE",
        )
        return output

    order_id = order_ids[0]

    needs_items = intent in {"PAYMENT", "DELIVERY", "UNAVAILABLE", "UNKNOWN"}
    order, items = await order_agent(ctx, order_id, with_items=needs_items)


    if not order.get("found", True):

        finding = Finding(
            "insufficient_evidence",
            "needs_investigation",
            0.3,
            "ORDER_NOT_FOUND",
            [{"party_type": "unknown", "party_id": None}],
            actions=["REQUEST_ORDER_DETAILS_FROM_CUSTOMER"],
        )
    else:
        status = order.get("order_status")
        if intent == "UNKNOWN":
            intent = {"canceled": "CANCELED", "unavailable": "UNAVAILABLE"}.get(status, "PAYMENT")
        if intent == "REFUND" and status == "canceled":
            finding = await decide_refund(ctx, order, order_id)
        elif intent in {"REFUND", "CANCELED"} and status == "canceled":
            finding = await decide_canceled_or_unavailable(
                ctx, order, order_id, "canceled_order_paid"
            )
        elif status == "unavailable":
            finding = await decide_canceled_or_unavailable(
                ctx, order, order_id, "unavailable_order_paid"
            )
        elif intent == "DELIVERY":
            finding = await decide_delivery(ctx, order, order_id, items)
        elif intent == "PAYMENT":
            finding = await decide_payment(ctx, order, order_id, items)
        else:

            finding = Finding(
                "unsupported_claim",
                "no_action",
                0.8,
                f"ORDER_STATUS_IS_{str(status).upper()}",
                actions=["EXPLAIN_EVIDENCE_TO_CUSTOMER"],
            )


    output = build_output(ctx, finding)
    ctx.assign("verifier", "VERIFY_OUTPUT")
    problems = verify(ctx, output)
    if problems:
        output = downgrade(output, problems)
    trace.emit(
        case_id=ctx.case_id,
        event_type="verification_completed",
        actor="verifier",
        decision_code="PASS" if not problems else f"DOWNGRADED_{problems[0]}"[:80],
        evidence_refs=output["evidence_refs"],
    )
    return output
