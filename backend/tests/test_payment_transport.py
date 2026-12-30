"""Exercise the pinned Razorpay SDK over actual loopback HTTP. No provider keys."""

from base64 import b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
from threading import Thread
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.core.orchestrator import SentinelOrchestrator
from app.core.razorpay_gateway import RazorpayGateway, order_receipt, razorpay
from app.models.db import PaymentRecord, DispatchClaim
from test_intelligence import make_policy, request, uid, db as db
from test_finance import line, report, H


@pytest.fixture
def provider(monkeypatch):
    key, secret = "rzp_test_loopback", "synthetic-fixture"
    auth = "Basic " + b64encode(f"{key}:{secret}".encode()).decode()
    state = SimpleNamespace(calls=[], mode="created", order=None, oid="order_" + uid())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, code, data):
            raw = json.dumps(data).encode()
            self.send_response(code)
            if code == 307:
                self.send_header("Location", "/unexpected")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def handle_order(self):
            state.calls.append((self.command, self.path))
            if self.headers.get("Authorization") != auth:
                return self.respond(401, {})
            if self.path == "/unexpected":
                return self.respond(409, {})
            if self.command == "POST" and self.path == "/v1/orders":
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                state.order = dict(body, id=state.oid, status="created")
                if state.mode == "disconnect":
                    self.close_connection = True
                    return
            elif self.path != "/v1/orders/" + state.oid or self.command != "GET":
                return self.respond(404, {})
            if state.mode == "redirect":
                return self.respond(307, {})
            if state.mode == "unavailable":
                return self.respond(
                    503,
                    {"error": {"code": "SERVER_ERROR", "description": "unavailable"}},
                )
            response = dict(state.order)
            if self.command == "GET" and "purpose" in response["notes"]:
                response.update(
                    amount_due=response["amount"], amount_paid=0, attempts=0
                )
                if state.mode == "merchant":
                    response["notes"] = dict(
                        response["notes"], sentinel_merchant_id="wrong"
                    )
                response.update(
                    {
                        "attempt": {"status": "attempted", "attempts": 1},
                        "paid": {"amount_paid": 1},
                        "due": {"amount_due": 99},
                        "bad_type": {"attempts": False},
                    }.get(state.mode, {})
                )
            self.respond(200, response)

        do_POST = do_GET = handle_order

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        address = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setenv("RAZORPAY_KEY_ID", key)
        monkeypatch.setenv("RAZORPAY_KEY_SECRET", secret)
        monkeypatch.setattr(
            razorpay.Client, "_set_base_url", lambda self, **opts: address
        )
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield state
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("mode", ["redirect", "unavailable", "disconnect"])
def test_transport_never_reposts(mode, provider):
    provider.mode = mode
    result = RazorpayGateway().create_order(1, "attempt", {})
    assert result["status"] == "unknown" and result["order_id"] is None
    assert provider.calls == [("POST", "/v1/orders")]


@pytest.mark.parametrize("mode", ["created", "disconnect"])
def test_dispatch_to_reconciliation_capture_and_refund(db, provider, mode, monkeypatch):
    provider.mode = mode
    policy = make_policy(db)
    req = request(policy)
    rid = req.request_id
    worker = SentinelOrchestrator(db)
    assert worker.evaluate_transaction(policy, req).verdict == "APPROVE"
    expected = "unknown" if mode == "disconnect" else "created"
    assert worker.dispatch_payment(rid)["status"] == expected
    assert provider.calls == [("POST", "/v1/orders")]
    assert db.get(DispatchClaim, rid).amount_paise == 2929
    assert provider.order["amount"] == 2929 and provider.order["currency"] == "INR"
    assert provider.order["receipt"] == order_receipt(rid)
    assert provider.order["notes"]["sentinel_request_id"] == rid
    db.rollback()
    provider.mode = "created"
    client = TestClient(app, headers=H)
    path = f"/payments/{rid}/reconcile"
    body = {"order_id": provider.oid}
    provider.order["amount"] = 2930
    assert client.post(path, json=body).status_code == 422
    assert db.get(PaymentRecord, rid).state == expected
    db.rollback()
    provider.order["amount"] = 2929
    assert client.post(path, json=body).json()["status"] == "created"
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "loopback-only")
    entity = dict(amount=2929, order_id=provider.oid, currency="INR")
    raw = json.dumps(
        dict(event="payment.captured", payload=dict(payment=dict(entity=entity)))
    ).encode()
    headers = {
        "X-Razorpay-Signature": hmac.digest(b"loopback-only", raw, "sha256").hex(),
        "X-Razorpay-Event-Id": uid(),
    }
    for outcome in ["recorded", "duplicate"]:
        assert (
            client.post("/payments/webhook", content=raw, headers=headers).json()[
                "status"
            ]
            == outcome
        )
    assert client.post(path, json=body).status_code == 409
    provider.order.update(status="paid", amount_due=0, amount_paid=2929)
    assert client.post(path, json=body).json()["status"] == "captured"
    pay = db.get(PaymentRecord, rid)
    statement = line(pay, refunded_paise=101)
    db.rollback()
    for _ in range(2):
        assert (
            client.post("/finance/statements", json=statement).json()["refund_delta"]
            == 101
        )
    financial = report(client, pay)
    assert financial["balances"]["captured"] == 2828
    assert financial["balances"]["refunded"] == 101
    assert financial["issues"] == []
    assert (
        provider.calls
        == [("POST", "/v1/orders")] + [("GET", "/v1/orders/" + provider.oid)] * 4
    )


@pytest.mark.parametrize("field", ["RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET"])
def test_partial_provider_configuration_never_falls_back_to_mock(monkeypatch, field):
    monkeypatch.setenv(field, "rzp_test_synthetic")
    with pytest.raises(RuntimeError, match="Incomplete"):
        RazorpayGateway()


@pytest.mark.parametrize(
    "mode", ["clean", "attempt", "paid", "due", "merchant", "bad_type", "disconnect"]
)
def test_sandbox_probe_binds_one_pristine_order_on_fetch(provider, mode):
    from app.ops.verify_integrations import probe

    provider.mode = mode
    result = probe("razorpay_test", True)
    assert result["status"] == ("verified" if mode == "clean" else "failed")
    assert provider.calls == [("POST", "/v1/orders")] + (
        [] if mode == "disconnect" else [("GET", "/v1/orders/" + provider.oid)]
    )
    assert provider.oid not in str(result) and "synthetic-fixture" not in str(result)
    assert provider.order["notes"]["sentinel_merchant_id"] not in str(result)
    assert result["phase"] == (
        "complete" if mode == "clean" else "create" if mode == "disconnect" else "fetch"
    )
    assert not result["capture_tested"] and not result["webhook_tested"]
