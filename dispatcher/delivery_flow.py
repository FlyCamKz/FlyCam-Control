"""Delivery accounting rules; never sends vehicle or actuator commands."""

from __future__ import annotations

TRANSITIONS = {
    "received": ("validated", "rejected", "cancelled"),
    "validated": ("scheduled", "cancelled"),
    "scheduled": ("loaded", "cancelled"),
    "loaded": ("in_transit", "returned"),
    "in_transit": ("awaiting_handover", "returning"),
    "awaiting_handover": ("delivered", "returning"),
    "returning": ("returned",),
    "delivered": (),
    "returned": (),
    "rejected": (),
    "cancelled": (),
}


class DeliveryConflict(ValueError):
    """The requested operation conflicts with persisted delivery state."""


def text_field(value: object, name: str, maximum: int = 500) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum:
        raise ValueError(f"{name} must contain 1 to {maximum} characters")
    value = value.strip()
    if any(ord(char) < 32 for char in value):
        raise ValueError(f"{name} must not contain control characters")
    return value


def validate_transition(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("JSON object expected")
    if set(payload) - {"state", "expectedRevision", "requestId", "note", "evidence"}:
        raise ValueError("unsupported transition fields")
    state = payload.get("state")
    if not isinstance(state, str) or state not in TRANSITIONS:
        raise ValueError("unknown delivery state")
    revision = payload.get("expectedRevision")
    if type(revision) is not int or revision < 0:
        raise ValueError("expectedRevision must be a nonnegative integer")
    result = {
        "state": state,
        "expectedRevision": revision,
        "requestId": text_field(payload.get("requestId"), "requestId", 100),
    }
    if "note" in payload:
        result["note"] = text_field(payload["note"], "note", 2000)
    if state in {"rejected", "cancelled", "returning", "returned"} and not result.get("note"):
        raise ValueError("this transition requires a reason in note")
    if state == "delivered":
        evidence = payload.get("evidence")
        if not isinstance(evidence, dict) or set(evidence) != {"method", "reference"}:
            raise ValueError("delivered requires evidence.method and evidence.reference")
        if evidence["method"] != "operator_attestation":
            raise ValueError("only operator_attestation evidence is currently supported")
        result["evidence"] = {
            "method": "operator_attestation",
            "reference": text_field(evidence["reference"], "evidence.reference"),
        }
    elif "evidence" in payload:
        raise ValueError("evidence is only accepted for delivered")
    return result


def scenario_preview(route: dict) -> dict:
    """Deterministic business sequence, not a flight dynamics simulator."""
    warehouse, delivery = route["warehouseSite"], route["deliverySite"]
    scenario = route["scenario"]
    start = route.get("startSite", warehouse)
    finish = route.get("landingSite", start)
    steps = [{"action": "start", "site": start}]
    if scenario == "three_point":
        steps.append({"action": "travel_to_warehouse", "site": warehouse})
    steps.extend(
        [
            {"action": "load", "site": warehouse},
            {"action": "travel_to_delivery", "site": delivery},
            {"action": "verify_handover_area", "site": delivery},
            {"action": "lower_cargo", "site": delivery},
            {"action": "confirm_detachment", "site": delivery},
            {"action": "recover_cable", "site": delivery},
            {"action": "travel_to_finish", "site": finish},
            {"action": "land", "site": finish},
        ]
    )
    return {"mode": "business_preview", "commandsSent": False, "steps": steps}
