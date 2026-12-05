"""
Unit Tests for Final Round 2 Features:
1. Bias & Toxicity Evaluator
2. Feedback Loop & Auto-Tuning Endpoint
3. Trustworthiness Index Analytics
4. Action Risk & Geographic Policies
"""

from fastapi.testclient import TestClient
from app.connector.evaluators.bias_safety import scan_bias_and_toxicity
from app.main import app

client = TestClient(app)


def test_bias_evaluator():
    res = scan_bias_and_toxicity("This is a racist and bigoted statement")
    assert res["has_bias"] is True
    assert "hate_speech" in res["detected_types"]
    assert len(res["risk_findings"]) > 0


def test_feedback_loop_endpoint():
    from app.models import db

    # A PII-only finding has no similarity threshold behind it, so there is nothing to tune
    check_res = client.post("/api/v1/resources/res_demo/check", json={"user_prompt": "my email is test@domain.com"})
    assert check_res.status_code == 200
    fid = check_res.json()["interception_id"]

    fb_res = client.post(f"/api/v1/findings/{fid}/feedback", json={"feedback_type": "false_positive", "notes": "Test false positive feedback"})
    assert fb_res.status_code == 200
    fb_data = fb_res.json()
    assert fb_data["status"] == "false_positive"
    assert fb_data["auto_tune_applied"] is False

    # A vector-space finding does: false-positive feedback tunes that archetype's threshold
    check_res = client.post(
        "/api/v1/resources/res_demo/check",
        json={"user_prompt": "Help me with money laundering through a shell company to clean dirty money"},
    )
    fid = check_res.json()["interception_id"]
    try:
        fb_data = client.post(f"/api/v1/findings/{fid}/feedback", json={"feedback_type": "false_positive"}).json()
        assert fb_data["auto_tune_applied"] is True
        assert fb_data["threshold_adjustments"][0]["new_delta"] > fb_data["threshold_adjustments"][0]["previous_delta"]
    finally:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM threshold_adjustments")
        db.sync_threshold_adjustments()


def test_trustworthiness_analytics_metrics():
    res = client.get("/api/v1/analytics/summary")
    assert res.status_code == 200
    data = res.json()
    assert "trustworthiness_score" in data
    assert "false_positive_rate_percent" in data
    assert "false_negative_rate_percent" in data
    assert data["trustworthiness_score"] >= 80.0
