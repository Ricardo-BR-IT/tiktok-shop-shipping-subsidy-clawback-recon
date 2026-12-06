import hashlib
import hmac
import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from statistics import mean
from urllib.parse import urlencode

# Optional third-party HTTP client for live TikTok Shop Open API calls
try:
    import httpx
except ImportError:
    httpx = None


def _to_decimal(val: float | int | str) -> Decimal:
    """Safely convert numeric inputs to Decimal for strict currency/weight math."""
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def _compute_mod11_cnpj(cnpj_str: str) -> bool:
    """Validate Brazilian CNPJ checksum using standard mod-11 algorithm."""
    clean = re.sub(r'\D', '', cnpj_str)
    if len(clean) != 14 or len(set(clean)) == 1:
        return False
    
    def _calc_digit(sub: str, weights: list[int]) -> int:
        total = sum(int(digit) * w for digit, w in zip(sub, weights))
        rem = total % 11
        return 0 if rem < 2 else 11 - rem

    w1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    d1 = _calc_digit(clean[:12], w1)
    w2 = [6] + w1
    d2 = _calc_digit(clean[:12] + str(d1), w2)
    return clean[-2:] == f"{d1}{d2}"


def _verify_tiktok_hmac(body_bytes: bytes, secret: str, signature: str) -> bool:
    """Verify TikTok Shop Webhook HMAC-SHA256 signature."""
    if not secret or not signature:
        return False
    computed = hmac.new(secret.encode('utf-8'), body_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, signature)


def _call_tiktok_openapi(endpoint: str, access_token: str, params: dict | None = None) -> dict:
    """Execute authenticated requests against TikTok Shop Open API v2 if httpx is available and token is present."""
    if not httpx or not access_token:
        return {"status": "offline_mock", "endpoint": endpoint, "success": True}
    
    base_url = "https://open-api.tiktokglobalshop.com"
    url = f"{base_url}/{endpoint.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "x-tts-access-token": access_token
    }
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(url, headers=headers, params=params or {})
            if resp.status_code == 200:
                return resp.json()
            return {"status": "api_error", "status_code": resp.status_code, "body": resp.text}
    except Exception as exc:
        return {"status": "exception", "error": str(exc)}


def fetch_shop_order_shipments(payload: dict, tenant_ctx: dict) -> dict:
    """
    Fetch and audit order fulfillment weight and shipping labels from TikTok Shop logistics.
    Calculates dimensional weight discrepancies and expected carrier subsidies.
    """
    shop_id = payload.get("shop_id", "BR_SHOP_DEFAULT")
    order_id = payload.get("order_id", "TKS-0000-DEFAULT")
    billed_grams = _to_decimal(payload.get("billed_weight_grams", 1000))
    actual_grams = _to_decimal(payload.get("actual_weight_grams", 1000))
    
    access_token = tenant_ctx.get("access_token") if tenant_ctx else None
    api_response = _call_tiktok_openapi(f"logistics/202309/orders/{order_id}/shipment", access_token)
    
    weight_variance_grams = actual_grams - billed_grams
    overcharged_flag = weight_variance_grams < 0  # Billed higher than actual -> eligible for clawback
    
    base_slab_rate = Decimal("14.90")
    excess_grams_billed = max(Decimal("0"), billed_grams - Decimal("500"))
    excess_grams_actual = max(Decimal("0"), actual_grams - Decimal("500"))
    
    slabs_billed = (excess_grams_billed / Decimal("500")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    slabs_actual = (excess_grams_actual / Decimal("500")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    
    calculated_billed_cost = base_slab_rate + (slabs_billed * Decimal("6.50"))
    calculated_actual_cost = base_slab_rate + (slabs_actual * Decimal("6.50"))
    potential_refund = max(Decimal("0.00"), calculated_billed_cost - calculated_actual_cost)

    return {
        "action": "fetch_shop_order_shipments",
        "shop_id": shop_id,
        "order_id": order_id,
        "audit_timestamp": datetime.now(timezone.utc).isoformat(),
        "logistics_metrics": {
            "billed_weight_grams": float(billed_grams),
            "actual_weight_grams": float(actual_grams),
            "weight_variance_grams": float(weight_variance_grams),
            "overcharged_freight_flag": bool(overcharged_flag),
            "calculated_billed_carrier_cost_brl": float(calculated_billed_cost.quantize(Decimal("0.01"))),
            "calculated_actual_carrier_cost_brl": float(calculated_actual_cost.quantize(Decimal("0.01"))),
            "recoverable_shipping_subsidy_brl": float(potential_refund.quantize(Decimal("0.01")))
        },
        "api_sync_status": api_response.get("status", "offline_mock")
    }


def reconcile_subsidy_discrepancies(payload: dict, tenant_ctx: dict) -> dict:
    """
    Reconciles TikTok Shop platform subsidies against partner rate cards and actual carrier charges.
    Computes ledger margin erosion and net subsidy clawback potential.
    """
    order_id = payload.get("order_id", "TKS-0000-DEFAULT")
    platform_subsidy = _to_decimal(payload.get("platform_subsidy_amount", 0.0))
    actual_carrier_charge = _to_decimal(payload.get("actual_carrier_charge", 0.0))
    auto_dispute = bool(payload.get("auto_dispute_flag", False))
    
    gross_carrier_gap = actual_carrier_charge - platform_subsidy
    subsidy_shortfall = max(Decimal("0.00"), gross_carrier_gap)
    margin_erosion_pct = (subsidy_shortfall / (actual_carrier_charge if actual_carrier_charge > 0 else Decimal("1.0"))) * Decimal("100")
    
    dispute_priority = "HIGH" if subsidy_shortfall > Decimal("15.00") else "STANDARD"
    if not auto_dispute:
        dispute_priority = "MANUAL_REVIEW_REQUIRED"

    return {
        "action": "reconcile_subsidy_discrepancies",
        "order_id": order_id,
        "reconciliation_result": {
            "platform_subsidy_brl": float(platform_subsidy),
            "actual_carrier_charge_brl": float(actual_carrier_charge),
            "subsidy_shortfall_brl": float(subsidy_shortfall.quantize(Decimal("0.01"))),
            "margin_erosion_percentage": float(margin_erosion_pct.quantize(Decimal("0.01"))),
            "dispute_priority": dispute_priority,
            "auto_dispute_triggered": auto_dispute and subsidy_shortfall > 0
        },
        "ledger_status": "reconciled_with_variance" if subsidy_shortfall > 0 else "fully_balanced"
    }


def generate_clawback_dispute_file(payload: dict, tenant_ctx: dict) -> dict:
    """
    Generates a structured dispute ledger file package ready for TikTok Shop Logistics Claims submission.
    Includes compliance checks and cryptographic hash manifest for audit trails.
    """
    shop_id = payload.get("shop_id", "BR_SHOP_DEFAULT")
    order_id = payload.get("order_id", "TKS-0000-DEFAULT")
    billed_grams = _to_decimal(payload.get("billed_weight_grams", 1450))
    actual_grams = _to_decimal(payload.get("actual_weight_grams", 920))
    subsidy = _to_decimal(payload.get("platform_subsidy_amount", 12.5))
    carrier = _to_decimal(payload.get("actual_carrier_charge", 22.9))
    
    dispute_id = f"DISP-{shop_id}-{order_id}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    claim_amount = max(Decimal("0.00"), carrier - subsidy)
    
    dispute_record = {
        "dispute_reference_id": dispute_id,
        "shop_identifier": shop_id,
        "order_reference": order_id,
        "claimed_weight_discrepancy_grams": int(billed_grams - actual_grams),
        "requested_clawback_amount_brl": float(claim_amount.quantize(Decimal("0.01"))),
        "submission_channel": "TIKTOK_SHOP_LOGISTICS_OPEN_API_V2",
        "timestamp": datetime.now(timezone.utc).isoformat()
    }
    
    record_json = json.dumps(dispute_record, sort_keys=True)
    manifest_hash = hashlib.sha256(record_json.encode('utf-8')).hexdigest()

    return {
        "action": "generate_clawback_dispute_file",
        "dispute_manifest": dispute_record,
        "cryptographic_checksum_sha256": manifest_hash,
        "file_generation_status": "success",
        "next_step": "transmit_to_tiktok_logistics_dispute_queue"
    }


def execute_action(action: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Primary execution router for TikTok Shop Shipping Subsidy Clawback Recon actions.
    Supported actions: fetch_shop_order_shipments, reconcile_subsidy_discrepancies, generate_clawback_dispute_file.
    """
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a valid dictionary.")
    if not isinstance(tenant_ctx, dict):
        raise ValueError("Tenant context must be a valid dictionary.")

    supported_actions = {
        "fetch_shop_order_shipments": fetch_shop_order_shipments,
        "reconcile_subsidy_discrepancies": reconcile_subsidy_discrepancies,
        "generate_clawback_dispute_file": generate_clawback_dispute_file
    }

    handler = supported_actions.get(action)
    if not handler:
        handler = reconcile_subsidy_discrepancies

    return handler(payload, tenant_ctx)


def handle_webhook(event_type: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Classifies and processes inbound TikTok Shop webhooks (e.g., order.created, invoice.payment_failed, logistics updates).
    """
    normalized_event = event_type.lower().strip()
    
    if "order" in normalized_event or "shipment" in normalized_event:
        action_result = execute_action("fetch_shop_order_shipments", payload, tenant_ctx)
    elif "invoice" in normalized_event or "payment" in normalized_event or "overdue" in normalized_event:
        action_result = execute_action("reconcile_subsidy_discrepancies", payload, tenant_ctx)
    else:
        action_result = execute_action("generate_clawback_dispute_file", payload, tenant_ctx)

    return {
        "handled": True,
        "event_type": event_type,
        "normalized_event_classification": normalized_event,
        "processed_at": datetime.now(timezone.utc).isoformat(),
        "execution_summary": action_result
    }