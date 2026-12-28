"""Offline decision errors, requested amounts and sampling uncertainty."""

from math import isfinite, sqrt
from statistics import NormalDist

from app.core.validation import paise

VERDICTS = ("APPROVE", "HOLD", "BLOCK")
_Z = NormalDist().inv_cdf(0.975)


def validate_labels(cases):
    """Fail before model calls if a case could distort the denominator."""
    seen = set()
    for case in cases:
        key = case.get("case_id")
        if not isinstance(key, str) or not key.strip() or key in seen:
            raise ValueError("Evaluation requires unique, non-empty case IDs")
        seen.add(key)
        if case.get("expected_verdict") not in VERDICTS:
            raise ValueError("Invalid expected verdict")


def _wilson(errors, n):
    if not n:
        return None
    p = errors / n
    z2 = _Z**2
    center = p + z2 / (2 * n)
    radius = _Z * sqrt((p * (1 - p) + z2 / (4 * n)) / n)
    scale = 1 + z2 / n
    return [
        0.0 if not errors else (center - radius) / scale,
        1.0 if errors == n else (center + radius) / scale,
    ]


def summarize_quality(cases, predictions):
    """Use every target verdict, including decisions without a behavioral score."""
    validate_labels(cases)
    rows = []
    for case, prediction in zip(cases, predictions, strict=True):
        if (
            case["case_id"] != prediction["case_id"]
            or case["expected_verdict"] != prediction["expected"]
            or prediction["actual"] not in VERDICTS
        ):
            raise ValueError("Mismatched evaluation prediction")
        rows.append(
            (
                prediction["expected"],
                prediction["actual"],
                paise(case["request"]["amount"]),
            )
        )

    def metric(expected, actual):
        eligible = [(p, amount) for t, p, amount in rows if t in expected]
        errors = [amount for p, amount in eligible if p in actual]
        k, n = len(errors), len(eligible)
        return dict(
            errors=k,
            eligible=n,
            rate=k / n if n else None,
            wilson_95=_wilson(k, n),
            error_paise=sum(errors),
            eligible_paise=sum(amount for _, amount in eligible),
        )

    return {
        "unsafe_approvals": metric({"HOLD", "BLOCK"}, {"APPROVE"}),
        "bypassed_holds": metric({"HOLD"}, {"APPROVE"}),
        "approved_blocks": metric({"BLOCK"}, {"APPROVE"}),
        "unnecessary_restrictions": metric({"APPROVE"}, {"HOLD", "BLOCK"}),
        "unnecessary_holds": metric({"APPROVE"}, {"HOLD"}),
        "unnecessary_blocks": metric({"APPROVE"}, {"BLOCK"}),
    }


def rate_limit(value):
    limit = float(value)
    if not isfinite(limit) or not 0 <= limit <= 1:
        raise ValueError("Expected a finite proportion from zero to one")
    return limit


def quality_checks(metrics, limits):
    checks = {}
    for name, limit in limits.items():
        if limit is None:
            continue
        limit = rate_limit(limit)
        interval = metrics[name]["wilson_95"]
        status = (
            "no_data"
            if interval is None
            else "pass"
            if interval[1] <= limit
            else "above_limit"
        )
        checks[name] = {"max_upper": limit, "status": status}
    return checks
