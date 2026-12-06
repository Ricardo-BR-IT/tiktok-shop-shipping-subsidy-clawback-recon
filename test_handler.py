import pytest
from handler import execute_action, handle_webhook


def test_fetch_shop_order_shipments_primary():
    """Test fetch_shop_order_shipments with specific sample payload and verify numerical invariants."""
    payload = {
        "shop_id": "BR_SHOP_99281734",
        "order_id": "TKS-2025-BR-8839201",
        "billed_weight_grams": 1450,
        "actual_weight_grams": 920,
        "platform_subsidy_amount": 12.5,
        "actual_carrier_charge": 22.9,
        "auto_dispute_flag": True
    }
    tenant_ctx = {"access_token": "mock_token_abc123"}
    
    result = execute_action("fetch_shop_order_shipments", payload, tenant_ctx)
    
    assert result["action"] == "fetch_shop_order_shipments"
    assert result["shop_id"] == "BR_SHOP_99281734"
    assert result["order_id"] == "TKS-2025-BR-8839201"
    assert "audit_timestamp" in result
    
    metrics = result["logistics_metrics"]
    assert metrics["billed_weight_grams"] == 1450.0
    assert metrics["actual_weight_grams"] == 920.0
    assert metrics["weight_variance_grams"] == -530.0
    assert metrics["overcharged_freight_flag"] is True
    assert metrics["recoverable_shipping_subsidy_brl"] >= 0.0


def test_secondary_actions_edge_cases():
    """Test secondary actions and fallback behavior with realistic B2B edge-case values."""
    tenant_ctx = {}

    # Test reconcile_subsidy_discrepancies high priority manual review
    payload_recon = {
        "order_id": "TKS-9999-REV",
        "platform_subsidy_amount": 5.00,
        "actual_carrier_charge": 45.50,
        "auto_dispute_flag": False
    }
    res_recon = execute_action("reconcile_subsidy_discrepancies", payload_recon, tenant_ctx)
    assert res_recon["action"] == "reconcile_subsidy_discrepancies"
    assert res_recon["reconciliation_result"]["dispute_priority"] == "MANUAL_REVIEW_REQUIRED"
    assert res_recon["ledger_status"] == "reconciled_with_variance"

    # Test generate_clawback_dispute_file
    payload_dispute = {
        "shop_id": "BR_SHOP_TEST_01",
        "order_id": "TKS-DISP-01",
        "billed_weight_grams": 2000,
        "actual_weight_grams": 1000,
        "platform_subsidy_amount": 10.0,
        "actual_carrier_charge": 30.0
    }
    res_dispute = execute_action("generate_clawback_dispute_file", payload_dispute, tenant_ctx)
    assert res_dispute["action"] == "generate_clawback_dispute_file"
    assert res_dispute["file_generation_status"] == "success"
    assert len(res_dispute["cryptographic_checksum_sha256"]) == 64

    # Test unknown action fallback to reconcile_subsidy_discrepancies
    res_unknown = execute_action("non_existent_action_xyz", payload_recon, tenant_ctx)
    assert res_unknown["action"] == "reconcile_subsidy_discrepancies"


def test_handle_webhook_routing():
    """Test handle_webhook with various webhook event types verifying handled is True."""
    tenant_ctx = {"access_token": "webhook_token_xyz"}
    payload = {
        "shop_id": "BR_SHOP_WH",
        "order_id": "TKS-WH-001",
        "billed_weight_grams": 1200,
        "actual_weight_grams": 1100
    }

    # Order/Shipment event type
    res_order = handle_webhook("order.created", payload, tenant_ctx)
    assert res_order["handled"] is True
    assert res_order["event_type"] == "order.created"
    assert res_order["normalized_event_classification"] == "order.created"
    assert res_order["execution_summary"]["action"] == "fetch_shop_order_shipments"

    # Invoice/Payment event type
    res_invoice = handle_webhook("invoice.payment_failed", payload, tenant_ctx)
    assert res_invoice["handled"] is True
    assert res_invoice["execution_summary"]["action"] == "reconcile_subsidy_discrepancies"

    # Default fallback event type
    res_default = handle_webhook("random.custom_event", payload, tenant_ctx)
    assert res_default["handled"] is True
    assert res_default["execution_summary"]["action"] == "generate_clawback_dispute_file"


def test_boundary_zero_and_invalid_values():
    """Test boundary, zero, and invalid value resilience for execute_action and its helpers."""
    # Invalid payload or tenant_ctx type raises ValueError
    with pytest.raises(ValueError, match="Payload must be a valid dictionary"):
        execute_action("fetch_shop_order_shipments", "not_a_dict", {})

    with pytest.raises(ValueError, match="Tenant context must be a valid dictionary"):
        execute_action("fetch_shop_order_shipments", {}, "not_a_dict")

    # Zero / negative boundary values in reconciliation
    zero_payload = {
        "order_id": "TKS-ZERO-00",
        "platform_subsidy_amount": 0.0,
        "actual_carrier_charge": 0.0,
        "auto_dispute_flag": True
    }
    res_zero = execute_action("reconcile_subsidy_discrepancies", zero_payload, {})
    recon_res = res_zero["reconciliation_result"]
    assert recon_res["subsidy_shortfall_brl"] == 0.0
    assert recon_res["margin_erosion_percentage"] == 0.0
    assert recon_res["auto_dispute_triggered"] is False
    assert res_zero["ledger_status"] == "fully_balanced"