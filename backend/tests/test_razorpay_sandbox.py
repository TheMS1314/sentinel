import hmac
import json
import sqlite3

import pytest

from app.core.capture_event import InvalidEvent
from app.ops.razorpay_sandbox import api, confirm, receive

ORDER = "order_sandbox"
PAY = "pay_A1"


def entity():
    return dict(
        id=PAY,
        order_id=ORDER,
        amount=100,
        currency="INR",
        captured=True,
        status="captured",
    )


def test_test_mode_only():
    with pytest.raises(ValueError):
        api("rzp_live_notallowed", "secret")


@pytest.mark.parametrize("manual", [True, False])
def test_one_test_capture_or_observe_automatic(manual):
    writes = []

    def send(path, data=None):
        if path == f"orders/{ORDER}/payments":
            p = entity()
            if manual:
                p.update(status="authorized", captured=False)
            return {"items": [p]}
        if data:
            writes.append((path, data))
        if path == f"orders/{ORDER}":
            return dict(
                id=ORDER,
                receipt="r",
                notes={"sentinel_request_id": "r"},
                currency="INR",
                amount=100,
                amount_paid=100,
                amount_due=0,
                status="paid",
            )
        return entity()

    assert confirm(send, ORDER, "r") == (PAY, "manual" if manual else "automatic")
    assert writes == (
        [(f"payments/{PAY}/capture", {"amount": 100, "currency": "INR"})]
        if manual
        else []
    )


@pytest.mark.parametrize(
    "bad",
    [
        dict(amount=101),
        dict(amount=True),
        dict(order_id="order_wrong"),
        dict(currency="USD"),
        dict(id="../"),
    ],
)
def test_never_capture_unbound_payment(bad):
    def send(path, data=None):
        assert data is None
        return dict(items=[dict(entity(), **bad, status="authorized", captured=False)])

    with pytest.raises(ValueError):
        confirm(send, ORDER, "r")


def test_signed_lost_ack_and_retry(tmp_path):
    path = tmp_path / "db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE receipt(event_id TEXT PRIMARY KEY, digest TEXT, payment TEXT, recovered INTEGER)"
        )

    def post(item, event="ev1", bad=False):
        raw = json.dumps(
            dict(event="payment.captured", payload={"payment": {"entity": item}})
        ).encode()
        signature = hmac.digest(b"secret", raw, "sha256").hex()
        return receive(
            path, ORDER, raw + b" " if bad else raw, signature, event, "secret"
        )

    with pytest.raises(InvalidEvent) as exc:
        post(entity(), bad=True)
    assert exc.value.status == 401
    with pytest.raises(InvalidEvent):
        post(dict(entity(), captured=False))
    assert post(dict(entity(), amount=500)) == 422
    assert post(dict(entity(), order_id="order_unrelated")) == 204
    assert post(entity()) == 503
    assert post(dict(entity(), id="pay_other")) == 409
    assert post(entity(), event="other") == 409
    assert post(entity()) == post(entity()) == 200
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT payment,recovered FROM receipt").fetchall() == [
            (PAY, 1)
        ]


def test_ambiguous_capture_never_posts_twice():
    calls = []

    def send(path, data=None):
        calls.append(path)
        if data:
            raise TimeoutError
        return {"items": [dict(entity(), status="authorized", captured=False)]}

    with pytest.raises(TimeoutError):
        confirm(send, ORDER, "r")
    assert calls == [f"orders/{ORDER}/payments", f"payments/{PAY}/capture"]


def test_captured_payment_still_requires_paid_order():
    def send(path, data=None):
        assert data is None
        if path.endswith("/payments"):
            return {"items": [entity()]}
        if path.startswith("payments/"):
            return entity()
        return dict(
            id=ORDER,
            receipt="r",
            notes={"sentinel_request_id": "r"},
            currency="INR",
            amount=100,
            amount_due=1,
            amount_paid=99,
            status="paid",
        )

    with pytest.raises(ValueError):
        confirm(send, ORDER, "r")
