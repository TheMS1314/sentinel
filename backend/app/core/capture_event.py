"""Stateless Razorpay verification shared by the API and the Test Mode drill."""

import hmac
import json
import re


class InvalidEvent(ValueError):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status


def signed_capture(raw, signature, secret):
    if len(raw) > 65536:
        raise InvalidEvent(413, "Webhook too large")
    if (
        not secret
        or not re.fullmatch(r"[a-fA-F0-9]{64}", signature)
        or not hmac.compare_digest(
            hmac.digest(secret.encode(), raw, "sha256").hex(), signature
        )
    ):
        raise InvalidEvent(401, "Invalid webhook signature")
    try:
        event = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise InvalidEvent(422, "Invalid webhook JSON") from None
    if not isinstance(event, dict):
        raise InvalidEvent(422, "Invalid webhook event")
    if event.get("event") != "payment.captured":
        return None
    try:
        entity = event["payload"]["payment"]["entity"]
    except (KeyError, TypeError):
        raise InvalidEvent(422, "Invalid capture entity") from None
    if (
        not isinstance(entity, dict)
        or type(entity.get("amount")) is not int
        or entity["amount"] <= 0
        or not isinstance(entity.get("order_id"), str)
        or not entity["order_id"]
        or entity.get("status", "captured") != "captured"
        or entity.get("captured", True) is not True
    ):
        raise InvalidEvent(422, "Invalid capture entity")
    return entity
