"""Two independent offline reviews and fresh adjudication of contested cases.

Only the operator keeps the study key. Packets contain sensitive review evidence.
No payment, database or provider dependency is needed to compare responses.
"""

from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from secrets import SystemRandom
from uuid import uuid4

from app.core.validation import identifier
from app.eval.decision_quality import VERDICTS, summarize_quality
from app.eval.feedback_curation import canonical_hash
from app.ops.provenance import revision

ABSTAIN = "INSUFFICIENT"
CHOICES = (*VERDICTS, ABSTAIN)
FORMAT = "sentinel-blind-review-v1"


class ReviewError(ValueError):
    """An actionable error that contains no packet data, paths or identifiers."""


def _now():
    return datetime.now(timezone.utc)


def _packet(records, indices):
    """Use independent, random aliases and presentation orders for every reader."""
    aliases = {}
    cases = []
    for index in SystemRandom().sample(indices, len(indices)):
        alias = uuid4().hex
        aliases[alias] = index
        cases.append({"case_id": alias, **records[index]["evidence"]})
    packet = {"format": FORMAT, "cases": cases}
    packet["packet_id"] = canonical_hash(packet)
    return packet, {"packet_id": packet["packet_id"], "aliases": aliases}


def prepare(frame, records, source):
    if source not in ("synthetic", "observed"):
        raise ReviewError("Declare the source as observed or synthetic")
    if (
        not records
        or frame["sampled"] != len(records)
        or len({r["source_id"] for r in records}) != len(records)
    ):
        raise ReviewError("Invalid sample or duplicate source IDs")
    packets = []
    keys = []
    for _ in range(2):
        packet, key = _packet(records, range(len(records)))
        packets.append(packet)
        keys.append(key)
    study = {
        "format": FORMAT,
        "source": source,
        "created_at": _now().isoformat(),
        "revision": revision(),
        "frame": frame,
        "records": records,
        "keys": keys,
    }
    return study, packets


def _validate_submission(key, response, excluded, issued):
    if (
        not isinstance(response, dict)
        or set(response) != {"packet_id", "reviewer", "reviewed_at", "answers"}
        or response["packet_id"] != key["packet_id"]
    ):
        raise ReviewError("Response does not match the issued packet")
    try:
        reviewer = identifier(response["reviewer"]).casefold()
    except ValueError:
        raise ReviewError(
            "Use the assigned reviewer ID with valid identifier characters"
        ) from None
    if reviewer in excluded:
        raise ReviewError(
            "Reviewers must be distinct from each other and original participants"
        )
    try:
        reviewed = datetime.fromisoformat(response["reviewed_at"])
    except (TypeError, ValueError):
        raise ReviewError("Supply an ISO 8601 review time with timezone") from None
    if (
        reviewed.tzinfo is None
        or not datetime.fromisoformat(issued) <= reviewed <= _now()
    ):
        raise ReviewError("Review timestamp must fall between issue and collection")
    if not isinstance(response["answers"], list):
        raise ReviewError("Expected a list of answers")
    votes = {}
    for answer in response["answers"]:
        if not isinstance(answer, dict) or set(answer) != {
            "case_id",
            "verdict",
            "rationale",
        }:
            raise ReviewError("Each answer needs a case ID, verdict and rationale")
        alias = answer["case_id"]
        if not isinstance(alias, str) or alias not in key["aliases"]:
            raise ReviewError("Unknown case alias")
        index = key["aliases"][alias]
        if index in votes:
            raise ReviewError("Duplicate response")
        if answer["verdict"] not in CHOICES:
            raise ReviewError("Invalid review verdict")
        reason = answer["rationale"]
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise ReviewError("Supply a rationale of up to 2000 characters")
        votes[index] = answer["verdict"]
    if len(votes) != len(key["aliases"]):
        raise ReviewError("Answer every case, using INSUFFICIENT where necessary")
    excluded.add(reviewer)
    return votes


def _agreement(a, b):
    pairs = [(v, b[i]) for i, v in a.items()]
    comparable = [(x, y) for x, y in pairs if ABSTAIN not in (x, y)]
    n = len(comparable)
    matched = sum(x == y for x, y in comparable)
    left = Counter(x for x, _ in comparable)
    right = Counter(y for _, y in comparable)
    # Cohen's kappa is undefined if chance agreement is one.
    chance_numerator = sum(left[v] * right[v] for v in VERDICTS)
    denominator = n * n - chance_numerator
    return {
        "comparable": n,
        "agreed": matched,
        "disputed": n - matched,
        "either_insufficient": len(pairs) - n,
        "agreement_rate": matched / n if n else None,
        "cohen_kappa": (matched * n - chance_numerator) / denominator
        if denominator
        else None,
    }


def reconcile(study, first, second):
    """Recompute agreement without issuing any new aliases."""
    records = study["records"]
    excluded = {v.casefold() for row in records for v in row["excluded_reviewers"]}
    left, right = study["keys"]
    # File order is immaterial, but each packet must be returned exactly once.
    if isinstance(first, dict) and first.get("packet_id") == right["packet_id"]:
        first, second = second, first
    a = _validate_submission(left, first, excluded, study["created_at"])
    b = _validate_submission(right, second, excluded, study["created_at"])
    consensus = [
        a[i] if a[i] == b[i] and a[i] != ABSTAIN else None for i in range(len(records))
    ]
    pending = [i for i, v in enumerate(consensus) if v is None]
    context = {
        "study_sha256": canonical_hash(study),
        "response_hashes": [canonical_hash(first), canonical_hash(second)],
        "agreement": _agreement(a, b),
        "consensus": consensus,
        "excluded": sorted(excluded),
    }
    return context, pending


def compare(study, first, second):
    context, pending = reconcile(study, first, second)
    if pending:
        packet, key = _packet(study["records"], pending)
        context["adjudication"] = key
        context["issued_at"] = _now().isoformat()
        return context, packet
    return context, None


def _possible_rates(metric, possible_errors, possible_correct):
    """Extrema over all assignments of the unresolved labels.

    For unsafe approvals, an unresolved recorded approval can only add an
    error or stay out of the denominator. An unresolved restriction can only
    add a correct decision or stay out. The roles reverse for unnecessary
    restrictions. A zero eligible count has no defined rate.
    """
    errors = metric["errors"] if metric else 0
    eligible = metric["eligible"] if metric else 0
    endpoints = []
    if eligible + possible_correct:
        endpoints.append(errors / (eligible + possible_correct))
    if eligible + possible_errors:
        endpoints.append((errors + possible_errors) / (eligible + possible_errors))
    return {
        "eligible_min": eligible,
        "eligible_max": eligible + possible_errors + possible_correct,
        "errors_min": errors,
        "errors_max": errors + possible_errors,
        "rate_if_defined": [min(endpoints), max(endpoints)] if endpoints else None,
    }


def score(study, context, adjudication=None):
    if context["study_sha256"] != canonical_hash(study):
        raise ReviewError("Different study used for adjudication")
    labels = list(context["consensus"])
    hashes = list(context["response_hashes"])
    if "adjudication" in context:
        votes = _validate_submission(
            context["adjudication"],
            adjudication,
            set(context["excluded"]),
            context["issued_at"],
        )
        for i, v in votes.items():
            if labels[i] is not None:
                raise ReviewError("Cannot adjudicate an agreed label")
            labels[i] = v
        hashes.append(canonical_hash(adjudication))
    elif adjudication is not None:
        raise ReviewError("Unexpected adjudication")

    cases, predictions = [], []
    counts = {v: {"sampled": 0, "insufficient": 0} for v in VERDICTS}
    matrix = {label: dict.fromkeys(VERDICTS, 0) for label in VERDICTS}
    for row, label in zip(study["records"], labels, strict=True):
        recorded = row["original"]
        counts[recorded]["sampled"] += 1
        if label == ABSTAIN:
            counts[recorded]["insufficient"] += 1
            continue
        if label not in VERDICTS:
            raise ReviewError("Missing independent label")
        matrix[label][recorded] += 1
        amount = Decimal(row["evidence"]["purchase"]["amount_paise"]) / 100
        cases.append(
            dict(
                case_id=row["source_id"],
                expected_verdict=label,
                request={"amount": amount},
            )
        )
        predictions.append(
            dict(case_id=row["source_id"], expected=label, actual=recorded)
        )
    missing = len(labels) - len(cases)
    quality = summarize_quality(cases, predictions) if cases else None
    unresolved_approvals = counts["APPROVE"]["insufficient"]
    unresolved_restrictions = missing - unresolved_approvals
    sensitivity = {
        "unsafe_approvals": _possible_rates(
            quality and quality["unsafe_approvals"],
            unresolved_approvals,
            unresolved_restrictions,
        ),
        "unnecessary_restrictions": _possible_rates(
            quality and quality["unnecessary_restrictions"],
            unresolved_restrictions,
            unresolved_approvals,
        ),
    }
    return {
        "format": FORMAT,
        "generated_at": _now().isoformat(),
        "source": study["source"],
        "source_revision": study["revision"],
        "scoring_revision": revision(),
        "study_sha256": context["study_sha256"],
        "response_hashes": hashes,
        "frame": study["frame"],
        "status": "incomplete" if missing else "complete",
        "agreement_before_adjudication": context["agreement"],
        "adjudicated": len(context.get("adjudication", {}).get("aliases", {})),
        "insufficient": missing,
        "scored": len(cases),
        "coverage": len(cases) / len(labels),
        "by_original_verdict": counts,
        "independent_by_recorded": matrix,
        "decision_quality": quality,
        "unresolved_sensitivity": sensitivity,
        "auto_applied": False,
    }
