"""Bounded dashboard adapter. No uploads, reports or hypothetical policies persisted."""

import base64
import json
from pathlib import Path
import subprocess
import sys
import threading
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.core.schemas import ID
from app.core.validation import paise

MAX_BYTES = 360 * 1024
SLOTS = threading.BoundedSemaphore(2)
WORKER = Path(__file__).resolve().parents[1] / "shadow_worker.py"


class ReplayInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    agent_id: ID
    policy_id: ID
    version: int = Field(ge=1)
    dataset: str = Field(min_length=4, max_length=MAX_BYTES * 4 // 3)
    transaction_minor: int = Field(gt=0, le=100_000_000_000)
    daily_minor: int = Field(gt=0, le=100_000_000_000)
    mode: Literal["observed", "sequence"] = "observed"
    minutes: int = Field(ge=1, le=120, default=5)


def compare(body, policy):
    if policy.policy_id != body.policy_id or policy.version != body.version:
        raise HTTPException(409, "Policy changed. Refresh the policy and retry.")
    try:
        raw = base64.b64decode(body.dataset, validate=True)
    except ValueError:
        raise HTTPException(422, "Invalid CSV encoding") from None
    if len(raw.splitlines()) > 2001:
        raise HTTPException(413, "Use the offline worker for more than 2,000 records")
    if not SLOTS.acquire(blocking=False):
        raise HTTPException(
            503, "Replay capacity reached. Retry later.", headers={"Retry-After": "3"}
        )
    try:
        baseline = policy.to_dict()
        candidate = dict(
            baseline,
            max_amount_per_txn=body.transaction_minor / 100,
            max_daily_total=body.daily_minor / 100,
        )
        payload = json.dumps(
            [body.dataset, baseline, candidate, body.mode, body.minutes],
            allow_nan=False,
        ).encode()
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-S", str(WORKER)],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            timeout=6,
            close_fds=True,
        )
        if proc.returncode == 2:
            raise HTTPException(
                422,
                "Check the CSV format, agent, velocity window and record order. "
                + proc.stdout.decode("ascii"),
            )
        if proc.returncode:
            raise HTTPException(503, "Shadow worker unavailable")
        report = json.loads(proc.stdout)
        if (
            report.get("advisory_only") is not True
            or report.get("schema") != "sentinel.shadow.v1"
        ):
            raise HTTPException(503, "Invalid worker response")
        for name, snapshot in (("baseline", baseline), ("candidate", candidate)):
            report[name].update(
                transaction_minor=paise(snapshot["max_amount_per_txn"]),
                daily_minor=paise(snapshot["max_daily_total"]),
            )
        report["candidate"]["hypothetical"] = True
        return report
    except (OSError, subprocess.SubprocessError, ValueError):
        raise HTTPException(503, "Shadow worker unavailable") from None
    finally:
        SLOTS.release()
