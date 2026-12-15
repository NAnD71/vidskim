import time

from optogram.service.usage import (
    estimate_depth_cost,
    estimate_tokens,
    evidence_usage,
    stable_envelope,
)


def test_usage_distinguishes_measured_estimated_and_unknown_costs():
    started = time.time() - 0.02
    usage = evidence_usage({"text": "一键总结 video"}, started_at=started)
    assert usage["engine_model"]["status"] == "not_called"
    assert usage["host_model"]["status"] == "not_reported_by_harness"
    assert usage["host_model"]["input_tokens"] is None
    assert usage["evidence_output"]["estimated_tokens"] == estimate_tokens({"text": "一键总结 video"})
    assert usage["wall_ms"] >= 0


def test_stable_envelope_and_depth_cost_are_explicit():
    envelope = stable_envelope("partial", complete=False, started_at=time.time(), evidence={"x": 1})
    assert envelope["status"] == "partial"
    assert envelope["token_usage"]["evidence_output"]["status"] == "estimate_not_billing"
    assert "typical_new_work" in estimate_depth_cost("transcript")
    assert "estimated_evidence_tokens" in estimate_depth_cost("visual")
