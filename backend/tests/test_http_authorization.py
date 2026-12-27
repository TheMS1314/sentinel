"""The HTTP acceptance report must fail on inconsistent financial evidence."""

import pytest

from app.loadtest.http_authorization import verify


def approval():
    return [
        "a",
        "agent",
        "actor",
        "APPROVE",
        "mock",
        100,
        "mock_order_a",
        100,
        [["pending", "reserved", "available", 100], ["mock", "mock", "reserved", 100]],
    ]


def test_mixed_http_journal():
    blocked = ["b", "agent", "actor", "BLOCK", None, None, None, None, None]
    pending = [
        "c",
        "agent",
        "actor",
        "APPROVE",
        "pending",
        100,
        None,
        None,
        [["pending", "reserved", "available", 100]],
    ]
    rows = [approval(), blocked, pending]
    expected = {r[0]: tuple(r[1:5]) for r in rows}
    verify(rows, expected)
    with pytest.raises(AssertionError):
        verify(rows[:-1], expected)
    with pytest.raises(AssertionError):
        verify([approval(), approval(), pending], expected)
    for row in (blocked, pending):
        row[7] = 100
        with pytest.raises(AssertionError):
            verify(rows, expected)
        row[7] = None


@pytest.mark.parametrize(
    "index,value",
    [
        (0, "wrong"),
        (1, "another"),
        (2, "admin"),
        (3, "BLOCK"),
        (4, "processing"),
        (5, 1),
        (6, "mock_order_b"),
        (7, None),
        (8, approval()[8] * 2),
        (8, approval()[8][::-1]),
        (8, approval()[8][:1]),
    ],
)
def test_mismatched_orders_are_rejected(index, value):
    row = approval()
    row[index] = value
    with pytest.raises(AssertionError):
        verify([row], {"a": ("agent", "actor", "APPROVE", "mock")})
