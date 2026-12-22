"""SENTINEL agent client. A decision never confirms settlement."""

import math
import random
import re
import time
from typing import Annotated, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")]


class Purchase(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", revalidate_instances="always"
    )
    request_id: Identifier
    agent_id: Identifier
    merchant_id: Identifier
    amount_paise: int = Field(gt=0, le=100_000_000_000)
    stated_intent: str = Field(pattern=r"\S", max_length=4000, repr=False)


class Decision(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    request_id: Identifier
    verdict: Literal["APPROVE", "HOLD", "BLOCK"]
    reasons: tuple[str, ...]
    checked_rules: tuple[str, ...]
    decided_by: str = Field(min_length=1)
    policy_id: Identifier
    policy_version: int = Field(gt=0)


class SentinelError(Exception):
    """No usable decision. Preserve the purchase and its request ID."""

    def __init__(self, request_id: str, status_code: int | None = None):
        self.request_id = request_id
        self.status_code = status_code
        super().__init__(f"{type(self).__name__} for {request_id} (HTTP {status_code})")


class APIError(SentinelError):
    """The server returned a non-success response."""


class OutcomeUnknown(SentinelError):
    """Delivery or the returned decision could not be verified."""


def _delay(response: httpx.Response | None, attempt: int) -> float | None:
    jitter = random.uniform(0.05, 0.2) * 2**attempt
    if response is None or "retry-after" not in response.headers:
        return jitter
    value = response.headers["retry-after"]
    # Surface long, date-based or malformed delays rather than retrying early.
    if not re.fullmatch("[0-9]{1,3}", value) or int(value) > 5:
        return None
    return int(value) + jitter


class Client:
    """Reuse one client per agent credential. Close it after use."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str,
        timeout: float = 10.0,
        retries: int = 2,
        transport: httpx.BaseTransport | None = None,
    ):
        url = httpx.URL(base_url)
        if (
            not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or (
                    url.scheme == "http"
                    and url.host in {"127.0.0.1", "::1", "localhost"}
                )
            )
        ):
            raise ValueError("Use an HTTPS API root or local loopback HTTP")
        if not isinstance(api_key, str) or not re.fullmatch(r"[!-~]+", api_key):
            raise ValueError("Invalid API key")
        if type(retries) is not int or not 0 <= retries <= 3:
            raise ValueError("retries must be between 0 and 3")
        if (
            type(timeout) not in (int, float)
            or not 0 < timeout <= 120
            or not math.isfinite(timeout)
        ):
            raise ValueError("timeout must be in (0, 120] seconds")
        self._retries = retries
        self._http = httpx.Client(
            base_url=url,
            headers={"X-API-Key": api_key},
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def evaluate(self, purchase: Purchase) -> Decision:
        purchase = Purchase.model_validate(purchase)
        payload = purchase.model_dump(exclude={"amount_paise"})
        # The server accepts numeric decimal strings and validates exact paise.
        whole, fraction = divmod(purchase.amount_paise, 100)
        payload["amount"] = f"{whole}.{fraction:02d}"
        rid = purchase.request_id
        uncertain = False
        for attempt in range(self._retries + 1):
            try:
                response = self._http.post("transactions/evaluate", json=payload)
            except (httpx.TransportError, httpx.DecodingError):
                response = None
            status = response.status_code if response is not None else None
            if status == 200:
                try:
                    decision = Decision.model_validate_json(response.content)
                except ValidationError:
                    decision = None
                if decision is None or decision.request_id != rid:
                    raise OutcomeUnknown(rid, status)
                return decision
            uncertain |= (
                status is None or status < 300 or status == 408 or status >= 500
            )
            if (
                status not in (None, 408, 429, 502, 503, 504)
                or attempt == self._retries
            ):
                break
            delay = _delay(response, attempt)
            if delay is None:
                break
            time.sleep(delay)
        raise (OutcomeUnknown if uncertain else APIError)(rid, status)
