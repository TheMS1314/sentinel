"""Small fictional exercise. No model, database, provider or human labels."""

from app.eval.feedback_curation import canonical_hash


def examples():
    # These are invented system outcomes, never independent reference labels.
    purchases = [
        (
            "Willow Pantry",
            "grocery",
            82450,
            11,
            "Fruit, milk and flour for this week's shared breakfast.",
            "APPROVE",
        ),
        (
            "Atlas Stationery",
            "office",
            29500,
            10,
            "Notebooks for the quarterly planning workshop.",
            "BLOCK",
        ),
        (
            "Cedar Market",
            "grocery",
            149900,
            19,
            "Stock up for the weekend event. Head count is unconfirmed.",
            "HOLD",
        ),
        (
            "Field & Vine",
            "grocery",
            195000,
            14,
            "Restock coffee and tea for the team kitchen.",
            "BLOCK",
        ),
        (
            "Sunrise Produce",
            "grocery",
            42000,
            8,
            "Replace the cancelled order. I cannot tell whether the first order was charged.",
            "HOLD",
        ),
        (
            "Bayleaf Foods",
            "grocery",
            65000,
            16,
            "Seasonal fruit for the shared kitchen.",
            "APPROVE",
        ),
    ]
    policy = dict(
        goal="Buy breakfast supplies for the team kitchen. Refer events for manual review.",
        active=True,
        transaction_cap_paise=150000,
        daily_cap_paise=400000,
        categories=["grocery"],
        permitted_merchants=None,
        blocked_merchants=["Marigold Wholesale"],
        hours_utc=[8, 19],
        max_attempts=4,
        window_minutes=1440,
    )
    rows = []
    for i, (merchant, category, amount, hour, intent, verdict) in enumerate(purchases):
        rows.append(
            dict(
                source_id=f"fictional-{i}",
                original=verdict,
                excluded_reviewers=[],
                evidence=dict(
                    policy=policy,
                    purchase=dict(
                        merchant=merchant,
                        category=category,
                        amount_paise=amount,
                        hour_utc=hour,
                        intent=intent,
                    ),
                ),
            )
        )
    return dict(
        method="constructed_demo",
        sampled=len(rows),
        eligible=len(rows),
        population_sha256=canonical_hash(purchases),
    ), rows
