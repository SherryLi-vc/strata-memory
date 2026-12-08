"""Measurement correctness; reproducing a risk is never a product safety pass."""

import asyncio
import sys

import pytest
from pc10_baseline import fixture_queries, percentile, recovery_experiment, summarize


def test_percentiles_use_linear_interpolation():
    assert percentile([40, 10, 30, 20], 50) == 25
    assert percentile([40, 10, 30, 20], 95) == pytest.approx(38.5)
    assert percentile([], 95) is None


def test_failures_remain_in_quality_and_throughput_denominators():
    rows = [
        dict(ok=True, latency_ms=10, top1=True, hit=True, truncated=True, returned=2),
        dict(ok=False, latency_ms=30, error_type="RuntimeError"),
    ]
    result = summarize(rows, 2)
    assert result["requests"] == 2
    assert result["error_rate"] == 0.5
    assert result["hit_rate_all_requests"] == 0.5
    assert result["truncated_rate_all_requests"] == 0.5
    assert result["successful_requests_per_second"] == 0.5
    assert result["success_latency_ms"]["p95"] == 10


@pytest.mark.parametrize("size", [1000, 10000])
def test_fixture_answers_are_fixed_and_cover_three_positions(size):
    queries = fixture_queries(size)
    assert queries == fixture_queries(size)
    assert len(queries) == 30
    assert len({q["expected_id"] for q in queries}) == 30
    assert {q["position"] for q in queries} == {"early", "middle", "late"}
    assert all(q["query"] == f"pc10marker{q['index']:06d}" for q in queries)


def test_old_snapshots_reproduce_known_risks_without_calling_them_safe(tmp_path):
    result = asyncio.run(recovery_experiment(tmp_path))
    assert result["latest_control"]["old_token_rejected"]
    assert result["latest_control"]["deleted_requests_rejected"]
    assert result["latest_control"]["tombstones"] == 2
    assert all(result["observed_risks"].values())
    assert result["gate_status"] == "blocked"
    assert result["product_recovery_implemented"] is False


def test_fixed_fixture_ids_are_recalled(tmp_path):
    from pc10_baseline import build_fixture, measure_request

    queries = build_fixture(tmp_path, 30)
    for index in (0, 10, 20):
        sample = measure_request(tmp_path, queries[index], index)
        assert sample["ok"] and sample["top1"]


def test_request_error_does_not_export_exception_text(tmp_path, monkeypatch):
    import pc10_baseline as module

    def fail(*args):
        raise RuntimeError("private exception and path")

    monkeypatch.setattr(module, "TruthStore", fail)
    sample = module.measure_request(tmp_path, module.fixture_queries(30)[0], 0)
    assert sample["ok"] is False
    assert sample["error_type"] == "RuntimeError"
    assert "private" not in str(sample)


def test_cli_refuses_to_overwrite_before_running(tmp_path, monkeypatch):
    import pc10_baseline as module

    output = tmp_path / "existing.json"
    output.write_text("keep")
    monkeypatch.setattr(
        sys,
        "argv",
        ["pc10_baseline.py", "--output", str(output)],
    )
    monkeypatch.setattr(module, "run", lambda: pytest.fail("Must reject before measurement"))
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2
    assert output.read_text() == "keep"
