"""Offline decision quality must retain all labels and honest denominators."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.eval.decision_quality import (
    VERDICTS,
    quality_checks,
    rate_limit,
    summarize_quality,
    validate_labels,
)


def inputs(pairs):
    cases = []
    predictions = []
    for i, (expected, actual) in enumerate(pairs):
        key = f"case-{i}"
        cases.append(
            dict(case_id=key, expected_verdict=expected, request={"amount": f"1.0{i}"})
        )
        predictions.append(
            dict(case_id=key, expected=expected, actual=actual, risk_score=None)
        )
    return cases, predictions


def test_all_nine_outcomes_and_exact_paise():
    metrics = summarize_quality(*inputs([(e, a) for e in VERDICTS for a in VERDICTS]))
    unsafe = metrics["unsafe_approvals"]
    assert unsafe["eligible"] == 6 and unsafe["errors"] == 2
    assert unsafe["eligible_paise"] == sum(range(103, 109))
    assert unsafe["error_paise"] == 103 + 106
    assert metrics["bypassed_holds"]["error_paise"] == 103
    assert metrics["approved_blocks"]["error_paise"] == 106
    assert metrics["unnecessary_restrictions"]["rate"] == pytest.approx(2 / 3)
    assert metrics["unnecessary_restrictions"]["eligible_paise"] == 303
    assert metrics["unnecessary_holds"]["error_paise"] == 101
    assert metrics["unnecessary_blocks"]["error_paise"] == 102


def test_missing_class_and_zero_errors_cannot_hide_uncertainty():
    metrics = summarize_quality(*inputs([("BLOCK", "BLOCK")] * 10))
    assert metrics["unsafe_approvals"]["wilson_95"] == pytest.approx([0, 0.2775328])
    assert metrics["unnecessary_restrictions"]["rate"] is None
    assert metrics["unnecessary_restrictions"]["wilson_95"] is None
    checks = quality_checks(
        metrics, {"unsafe_approvals": 0.05, "unnecessary_restrictions": 1}
    )
    assert checks["unsafe_approvals"]["status"] == "above_limit"
    assert checks["unnecessary_restrictions"]["status"] == "no_data"
    assert quality_checks(metrics, {"unsafe_approvals": None}) == {}
    upper = metrics["unsafe_approvals"]["wilson_95"][1]
    assert (
        quality_checks(metrics, {"unsafe_approvals": upper})["unsafe_approvals"][
            "status"
        ]
        == "pass"
    )
    all_errors = summarize_quality(*inputs([("APPROVE", "HOLD")] * 10))
    assert all_errors["unnecessary_restrictions"]["wilson_95"] == pytest.approx(
        [0.7224672, 1]
    )


@pytest.mark.parametrize("value", ["NaN", "-inf", "inf", "-0.01", "1.1"])
def test_invalid_limits(value):
    with pytest.raises(ValueError):
        rate_limit(value)


def test_invalid_cases_and_mismatched_predictions_are_rejected():
    cases, predictions = inputs([("HOLD", "BLOCK"), ("BLOCK", "HOLD")])
    with pytest.raises(ValueError):
        validate_labels(cases + cases)
    with pytest.raises(ValueError):
        validate_labels([dict(cases[0], expected_verdict="UNKNOWN")])
    for invalid in [
        predictions[::-1],
        predictions[:1],
        [dict(predictions[0], actual="UNKNOWN"), predictions[1]],
    ]:
        with pytest.raises(ValueError):
            summarize_quality(cases, invalid)


def test_cli_keeps_private_evidence_on_unmet_limit(tmp_path):
    backend = Path(__file__).resolve().parents[1]
    target = tmp_path / "quality.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.eval.eval_harness",
            str(backend / "data/hard_dataset.json"),
            "--output",
            str(target),
            "--max-unsafe-upper",
            "0.05",
            "--max-friction-upper",
            "1",
        ],
        env=dict(
            os.environ,
            PYTHONPATH=str(backend),
            OPENROUTER_API_KEY="",
            ANTHROPIC_API_KEY="",
            SENTINEL_EVAL_REQUIRE_LIVE="0",
        ),
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 2, result.stderr
    assert target.stat().st_mode & 0o077 == 0
    report = json.loads(target.read_text())
    assert report["quality_checks"]["unsafe_approvals"]["status"] == "above_limit"
    assert report["quality_checks"]["unnecessary_restrictions"]["status"] == "pass"
    assert report["runtime"]["llm_mode"] == "mock"
