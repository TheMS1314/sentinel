"""One INR 1 test checkout. Only the webhook listener may be tunneled."""

import base64
import getpass
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import threading
import time
import webbrowser

from app.core.capture_event import signed_capture, InvalidEvent


def require(condition):
    if not condition:
        raise ValueError("Unexpected sandbox response")


def api(key, secret):
    require(re.fullmatch(r"rzp_test_[A-Za-z0-9]+", key) and secret)
    token = base64.b64encode(f"{key}:{secret}".encode()).decode()

    def send(path, data=None):
        conn = http.client.HTTPSConnection("api.razorpay.com", timeout=15)
        try:
            conn.request(
                "GET" if data is None else "POST",
                "/v1/" + path,
                None if data is None else json.dumps(data),
                {"Authorization": "Basic " + token, "Content-Type": "application/json"},
            )
            response = conn.getresponse()
            require(response.status == 200)
            return json.loads(response.read(262144))
        finally:
            conn.close()

    return send


def bound(item, order, payment):
    return (
        item.get("order_id") == order
        and item.get("id") == payment
        and type(item.get("amount")) is int
        and item["amount"] == 100
        and item.get("currency") == "INR"
    )


def check_order(item, order, receipt, paid):
    require(
        item.get("id") == order
        and item.get("receipt") == receipt
        and item.get("notes", {}).get("sentinel_request_id") == receipt
        and item.get("currency") == "INR"
        and item.get("status") == ("paid" if paid else "created")
        and all(
            type(item.get(k)) is int and item[k] == v
            for k, v in {
                "amount": 100,
                "amount_due": 0 if paid else 100,
                "amount_paid": 100 if paid else 0,
            }.items()
        )
    )


def confirm(send, order, receipt):
    items = send(f"orders/{order}/payments")["items"]
    candidates = [p for p in items if p.get("status") in ("authorized", "captured")]
    if not candidates:
        return None
    require(len(candidates) == 1)
    item = candidates[0]
    pid = item["id"]
    require(re.fullmatch(r"pay_[A-Za-z0-9]+", pid) and bound(item, order, pid))
    manual = item["status"] == "authorized"
    if manual:
        require(item.get("captured") is False)
        # Never retry this POST. A timeout or concurrent automatic capture
        # needs reconciliation in the Test dashboard.
        send(f"payments/{pid}/capture", {"amount": 100, "currency": "INR"})
    actual = send(f"payments/{pid}")
    require(
        bound(actual, order, pid)
        and actual.get("captured") is True
        and actual.get("status") == "captured"
    )
    check_order(send(f"orders/{order}"), order, receipt, True)
    return pid, "manual" if manual else "automatic"


def receive(path, order, raw, signature, event_id, secret):
    entity = signed_capture(raw, signature, secret)
    if entity is None or entity.get("order_id") != order:
        return 204
    pid = entity.get("id")
    if not (
        isinstance(pid, str)
        and re.fullmatch(r"pay_[A-Za-z0-9]+", pid)
        and bound(entity, order, pid)
        and entity.get("captured") is True
        and entity.get("status") == "captured"
        and 0 < len(event_id) <= 128
    ):
        return 422
    digest = hashlib.sha256(raw).hexdigest()
    # Reopen on every delivery. Commit before deliberately losing the first ACK.
    with sqlite3.connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        record = db.execute("SELECT event_id, digest, payment FROM receipt").fetchone()
        if record is None:
            db.execute(
                "INSERT INTO receipt VALUES (?, ?, ?, 0)", (event_id, digest, pid)
            )
            return 503
        if record != (event_id, digest, pid):
            return 409
        db.execute("UPDATE receipt SET recovered=1")
        return 200


class Quiet(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, code, content=b""):
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


def run(directory):
    key = getpass.getpass("Razorpay TEST key ID (hidden): ").strip()
    password = getpass.getpass("TEST key secret (hidden): ").strip()
    send = api(key, password)
    secret = secrets.token_hex(24)
    route = "/webhook/" + secrets.token_hex(16)
    print("Append this path to your temporary HTTPS tunnel URL:", route)
    print("Temporary webhook secret for the Test dashboard only:", secret)
    print("Subscribe only to payment.captured. Never share this terminal.")
    path = directory / "receipt.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE receipt(event_id TEXT PRIMARY KEY, digest TEXT, payment TEXT, recovered INTEGER)"
        )
    order = None

    class Listener(Quiet):
        def do_POST(self):
            if self.path != route:
                return self.reply(404)
            try:
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 < size <= 65536:
                    return self.reply(413)
                raw = self.rfile.read(size)
                code = receive(
                    path,
                    order,
                    raw,
                    self.headers.get("X-Razorpay-Signature", ""),
                    self.headers.get("X-Razorpay-Event-Id", ""),
                    secret,
                )
            except InvalidEvent as exc:
                code = exc.status
            except ValueError:
                code = 400
            self.reply(code)

    checkout = "/" + secrets.token_hex(16)

    class Checkout(Quiet):
        def do_GET(self):
            if self.path != checkout:
                return self.reply(404)
            config = json.dumps(
                dict(
                    key=key,
                    order_id=order,
                    amount=100,
                    currency="INR",
                    name="Sentinel TEST",
                )
            )
            self.reply(
                200,
                (
                    """<!doctype html><meta name="referrer" content="no-referrer">
<title>Sentinel test checkout</title><h2>Sentinel · ₹1 Test Mode</h2>
<p>Use only Razorpay test details. Choose Success. Keep the terminal open.</p>
<button onclick="pay()">Open test checkout</button>
<script src="https://checkout.razorpay.com/v1/checkout.js"></script>
<script>function pay(){const options="""
                    + config
                    + """;
options.handler=()=>document.body.textContent="Return to Terminal for independent capture and webhook verification.";
new Razorpay(options).open()}</script>"""
                ).encode(),
            )

    with (
        HTTPServer(("127.0.0.1", 8766), Listener) as hooks,
        HTTPServer(("127.0.0.1", 0), Checkout) as page,
    ):
        threading.Thread(target=hooks.serve_forever, daemon=True).start()
        input(
            "Once the webhook is enabled press Return to create one INR 1 TEST order. "
        )
        receipt = secrets.token_hex(16)
        item = send(
            "orders",
            dict(
                amount=100,
                currency="INR",
                receipt=receipt,
                notes={"sentinel_request_id": receipt},
            ),
        )
        order = item["id"]
        require(re.fullmatch(r"order_[A-Za-z0-9]+", order))
        check_order(item, order, receipt, False)
        threading.Thread(target=page.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{page.server_port}{checkout}"
        print("Open locally if the browser did not launch:", url)
        webbrowser.open(url)
        input("After Test checkout succeeds press Return to verify or capture. ")
        result = None
        for _ in range(6):
            result = confirm(send, order, receipt)
            if result:
                break
            time.sleep(3)
        require(result)
        pid, method = result
        print(
            "Capture verified. Waiting up to 20 minutes for signed delivery and retry."
        )
        report = dict(
            amount_paise=100,
            currency="INR",
            mode="test",
            capture=method,
            order_hash=hashlib.sha256(order.encode()).hexdigest(),
            payment_verified=True,
            signed_delivery=False,
            retry_verified=False,
        )
        destination = Path("sentinel-test-result-" + receipt[:8] + ".json")
        for _ in range(601):
            with sqlite3.connect(path) as db:
                row = db.execute("SELECT payment, recovered FROM receipt").fetchone()
            if row:
                require(row[0] == pid)
                report.update(signed_delivery=True, retry_verified=bool(row[1]))
            destination.write_text(json.dumps(report, indent=2) + "\n")
            if report["retry_verified"]:
                break
            time.sleep(2)
        print("Redacted result:", destination, report)
        require(report["retry_verified"])


def main():
    try:
        with tempfile.TemporaryDirectory() as root:
            run(Path(root))
    except (Exception, KeyboardInterrupt):
        raise SystemExit(
            "Incomplete. Check Razorpay Test dashboard before starting another order."
        ) from None
    finally:
        print("Remove the temporary Test webhook and stop the tunnel.")


if __name__ == "__main__":
    main()
