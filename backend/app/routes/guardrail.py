"""
Guardrail real-time evaluation routes for ControlPlane AI.
"""

from __future__ import annotations

from typing import Optional, Dict, Any, List

from fastapi import APIRouter, HTTPException, Header, Query
from pydantic import BaseModel, Field

from ..connector.guardrail import ControlPlaneGuardrail
from ..models import db

router = APIRouter(prefix="/api/v1/resources", tags=["guardrail"])


class CheckRequest(BaseModel):
    user_prompt: str = Field(..., min_length=1)
    raw_response: Optional[str] = None
    session_id: Optional[str] = None
    tool_call: Optional[Dict[str, Any]] = None
    # Earlier tool calls in this agent session, e.g. [{"name": "read_file"}];
    # needed for compound-chain (read -> exfiltrate) detection.
    tool_history: Optional[List[Dict[str, Any]]] = None
    # Reference documents the response is grounded against.
    context_docs: Optional[List[str]] = None
    source: Optional[str] = None
    device_id: Optional[str] = None
    tenant_id: Optional[str] = None


@router.post("/{resource_id}/check")
def check_guardrail(
    resource_id: str,
    payload: CheckRequest,
    x_tenant_id: Optional[str] = Header(None, alias="X-Tenant-ID"),
    x_source: Optional[str] = Header(None, alias="X-Source"),
    x_device_id: Optional[str] = Header(None, alias="X-Device-ID"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    tenant_id: Optional[str] = Query(None),
):
    active_tenant = tenant_id or x_tenant_id or payload.tenant_id or "ankur-tenant-1"
    active_source = payload.source or x_source or "Browser Extension"
    active_device_id = payload.device_id or x_device_id

    # Record device presence
    if active_device_id:
        tok_key = ""
        if authorization and authorization.startswith("Bearer "):
            tok_key = authorization[7:].strip()
        try:
            db.record_device_heartbeat(
                device_id=active_device_id,
                token_key=tok_key,
                tenant_id=active_tenant,
                source=active_source
            )
        except Exception:
            pass

    resource = db.get_resource(resource_id)
    if not resource and resource_id == "res_demo":
        all_resources = db.list_resources()
        if all_resources:
            resource = all_resources[0]
        else:
            resource = db.create_resource({
                "account_name": "Demo Account",
                "resource_name": "Global AI Guardrail",
                "webhook_id": "demo-webhook-id",
                "use_case_type": "customer_support",
            })
    elif not resource:
        raise HTTPException(status_code=404, detail="Resource not found")

    policy = db.get_policy_for_resource(resource_id)
    guardrail = ControlPlaneGuardrail(policy)
    eval_result = guardrail.evaluate(
        user_prompt=payload.user_prompt,
        raw_response=payload.raw_response,
        tool_call=payload.tool_call,
        context_docs=payload.context_docs,
        session_id=payload.session_id,
        tool_history=payload.tool_history,
    )

    # Log interception to DB
    intercept = db.log_interception(
        resource_id=resource_id,
        user_prompt=payload.user_prompt,
        raw_response=payload.raw_response,
        sanitized_prompt=eval_result["sanitized_prompt"],
        sanitized_response=eval_result["sanitized_response"],
        action=eval_result["action"],
        enforcement_mode=eval_result["enforcement_mode"],
        latency_ms=eval_result["latency_ms"],
        performance_score=eval_result["performance_score"],
        cost_score=eval_result["cost_score"],
        responsibility_score=eval_result["responsibility_score"],
        triggered_rules=eval_result["triggered_rules"],
        risk_findings=eval_result["risk_findings"],
        source=active_source,
        session_id=payload.session_id,
        tenant_id=active_tenant,
    )


    return {
        "interception_id": intercept["id"],
        "resource_id": resource_id,
        "action": eval_result["action"],
        "enforcement_mode": eval_result["enforcement_mode"],
        "action_risk_tier": eval_result.get("action_risk_tier", "LOW"),
        "tool_call": eval_result.get("tool_call"),
        "user_prompt": eval_result["user_prompt"],
        "raw_response": eval_result["raw_response"],
        "sanitized_prompt": eval_result["sanitized_prompt"],
        "sanitized_response": eval_result["sanitized_response"],
        "latency_ms": eval_result["latency_ms"],
        "scores": {
            "performance_p": eval_result["performance_score"],
            "cost_dollars": eval_result["cost_score"],
            "responsibility_r": eval_result["responsibility_score"],
        },
        "triggered_rules": eval_result["triggered_rules"],
        "risk_findings": eval_result["risk_findings"],
        "grounding_details": eval_result.get("grounding_details"),
        "session_telemetry": eval_result.get("session_telemetry"),
        "ai_judge_verdict": eval_result.get("ai_judge_verdict"),
        "policy_applied": eval_result["policy_applied"],
    }

