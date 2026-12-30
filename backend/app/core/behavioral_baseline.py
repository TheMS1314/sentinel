"""
Behavioral Baseline
=====================
A lightweight statistical anomaly layer, separate from the static
policy rules in rule_engine.py. Static rules answer "is this within
the fixed limits a human set?" -- this answers a different question:
"is this normal FOR THIS AGENT, given its own history?"

Why this matters: a transaction can pass every static rule (under the
cap, right category, right hours) and still be a real behavioral
anomaly -- an agent that has spent Rs150-400 per transaction for weeks
suddenly spending Rs1900 (still under a Rs2000 cap) is a genuine
deviation from its own pattern, even though no fixed rule catches it.
This is closer to how real fraud detection works: baseline the normal
range, flag statistical outliers, not just fixed-threshold violations.

Method: simple z-score against the agent's own approved-transaction
history for amount, plus a check for whether the request falls outside
the agent's own typical hour-of-day range. Deliberately NOT a complex
model -- with a modest history size, a heavier model would be both
harder to explain to a human reviewer and more likely to overfit noise.
A z-score is transparent: the exact number that triggered a flag can be
shown to a human, which matters for an auditable trust system.

Scope note: this only uses amount and time-of-day, both already
captured on every transaction. It deliberately does NOT attempt
bank-account/payment-instrument-level profiling -- that would need
data this system doesn't currently capture, and Razorpay's actual
agent-payment APIs may not expose that granularity for agent-initiated
transactions in the first place. Documented as a possible future
extension, not implemented here on unverified assumptions about
available data.
"""

from __future__ import annotations
from dataclasses import dataclass
from statistics import mean, stdev
from math import isfinite
from typing import Optional


def hour_distance(a, b):
    return min(abs(a - b), 24 - abs(a - b))


def circular_hour_distance(hours, hour):
    # Smallest circular arc containing the observations, found by removing
    # the largest gap. This treats 23:00 and 01:00 as neighbors.
    values = sorted(set(hours))
    if len(values) == 1:
        return hour_distance(hour, values[0])
    gaps = [
        (values[(i + 1) % len(values)] - values[i]) % 24 for i in range(len(values))
    ]
    i = max(range(len(gaps)), key=gaps.__getitem__)
    start, length = values[(i + 1) % len(values)], 24 - gaps[i]
    if (hour - start) % 24 <= length:
        return 0
    return min(hour_distance(hour, start), hour_distance(hour, (start + length) % 24))


MIN_HISTORY_FOR_BASELINE = (
    5  # below this, there's not enough signal to baseline meaningfully
)
AMOUNT_ZSCORE_THRESHOLD = 2.0  # ~95th percentile under a normal approximation
HOUR_OUTLIER_MARGIN = (
    3  # hours outside the agent's observed [min-margin, max+margin] range
)


@dataclass
class BehavioralFlag:
    is_anomaly: bool
    reason: str = ""
    amount_zscore: Optional[float] = None
    baseline_mean: Optional[float] = None
    baseline_stdev: Optional[float] = None
    typical_hour_range: Optional[tuple] = None


class BehavioralBaseline:
    """Stateless evaluator -- takes an agent's past APPROVED transactions
    (never blocked/held-then-blocked ones, for the same reason the daily
    cap only counts real spend) and checks whether a new request is a
    statistical outlier against that agent's own pattern."""

    def evaluate(self, history_items: list, request) -> BehavioralFlag:
        approved_amounts = [
            item.request.amount for item in history_items if item.is_approved_behavior
        ]
        approved_hours = [
            item.request.requested_at_hour
            for item in history_items
            if item.is_approved_behavior
        ]

        if len(approved_amounts) < MIN_HISTORY_FOR_BASELINE:
            # Not enough history to baseline meaningfully yet -- a young
            # agent's first few transactions can't be judged as "typical"
            # or "atypical" against a pattern that doesn't exist yet.
            return BehavioralFlag(
                is_anomaly=False,
                reason="Insufficient history for a behavioral baseline.",
            )

        # Recurring payments often have an exactly constant amount. Avoid
        # two rational reductions without approximating near-equal amounts.
        first = approved_amounts[0]
        if (
            type(first) is float
            and isfinite(first)
            and all(
                type(value) is float and value == first for value in approved_amounts
            )
        ):
            baseline_mean, baseline_stdev = first, 0.0
        else:
            baseline_mean = mean(approved_amounts)
            baseline_stdev = stdev(approved_amounts)

        if baseline_stdev > 0:
            zscore = (request.amount - baseline_mean) / baseline_stdev
        else:
            zscore = 0.0 if request.amount == baseline_mean else float("inf")

        typical_hour_range = (min(approved_hours), max(approved_hours))
        hour_is_outlier = (
            circular_hour_distance(approved_hours, request.requested_at_hour)
            > HOUR_OUTLIER_MARGIN
        )

        amount_is_outlier = abs(zscore) > AMOUNT_ZSCORE_THRESHOLD

        if amount_is_outlier or hour_is_outlier:
            reasons = []
            if amount_is_outlier:
                reasons.append(
                    f"amount ₹{request.amount:.2f} is {abs(zscore):.1f} standard deviations from "
                    f"this agent's typical ₹{baseline_mean:.2f} (based on {len(approved_amounts)} past transactions)"
                )
            if hour_is_outlier:
                reasons.append(
                    f"hour {request.requested_at_hour}:00 is well outside this agent's typical "
                    f"{typical_hour_range[0]}:00-{typical_hour_range[1]}:00 activity window"
                )
            return BehavioralFlag(
                is_anomaly=True,
                reason="Behavioral anomaly: " + "; ".join(reasons) + ".",
                amount_zscore=zscore if zscore != float("inf") else None,
                baseline_mean=baseline_mean,
                baseline_stdev=baseline_stdev,
                typical_hour_range=typical_hour_range,
            )

        return BehavioralFlag(
            is_anomaly=False,
            reason="Within this agent's typical behavioral pattern.",
            amount_zscore=zscore if zscore != float("inf") else None,
            baseline_mean=baseline_mean,
            baseline_stdev=baseline_stdev,
            typical_hour_range=typical_hour_range,
        )
