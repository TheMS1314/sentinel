"""Prepare blind packets, reconcile independent answers and report offline quality."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys

from app.core.private_artifacts import write_private_bytes
from app.eval.review_page import render
from app.eval.review_report import render_report
from app.eval.blind_review import ReviewError, compare, prepare, reconcile, score
from app.eval.feedback_curation import canonical_hash


MAX_BYTES = 64 * 1024**2


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ReviewError("Duplicate JSON field")
    return data


def _bytes(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ReviewError("Review file exceeds 64 MiB")
    return raw


def _read(path):
    try:
        return json.loads(_bytes(path), object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError):
        raise ReviewError(
            "Invalid JSON. Use the downloaded answers or private key file"
        ) from None


def _seal(data):
    return {"sha256": canonical_hash(data), "private": data}


def _open_key(path):
    key = _read(path)
    if key["sha256"] != canonical_hash(key["private"]):
        raise ReviewError("Private review key changed")
    return key["private"]


def _save(directory, files, source=None):
    # Never merge a new study with responses from a previous run.
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, value in files.items():
        raw = (json.dumps(value, indent=2, allow_nan=False) + "\n").encode()
        if len(raw) > MAX_BYTES:
            raise ReviewError("Review file exceeds 64 MiB. Use a smaller sample")
        write_private_bytes(directory / name, raw)
        if name.startswith("review-"):
            write_private_bytes(
                (directory / name).with_suffix(".html"), render(value, source)
            )


def _sample(args):
    if not os.environ.get("SENTINEL_DATABASE_URL"):
        raise ReviewError("Provide an explicit read-only review database")
    from app.core.auth import Principal
    from app.eval.review_sample import sample
    from app.models.db import SessionLocal

    reader = Principal("offline-review", "owner", owner_id=args.owner)
    with SessionLocal(info={"reader": reader}) as db:
        return sample(
            db, owner=args.owner, start=args.start, end=args.end, size=args.size
        )


def _verify_packet(directory, role, study, key, expected):
    # Preserve the issued order from the packet, even after JSON key sorting.
    file = directory / f"review-{role}.json"
    packet = _read(file)
    aliases = key["aliases"]
    cases = packet["cases"]
    if (
        packet["packet_id"] != key["packet_id"]
        or sorted(aliases.values()) != list(expected)
        or sorted(c["case_id"] for c in cases) != sorted(aliases)
    ):
        raise ReviewError("Issued cases do not match the private mapping")
    for case in cases:
        record = study["records"][aliases[case["case_id"]]]
        if canonical_hash(case) != canonical_hash(
            {"case_id": case["case_id"], **record["evidence"]}
        ):
            raise ReviewError("Issued evidence does not match the private study")
    if render(packet, study["source"]) != _bytes(file.with_suffix(".html")):
        raise ReviewError("Issued HTML differs from the reference rendering")


def _verify(args, study):
    if args.expected_study is not None and canonical_hash(study) != args.expected_study:
        raise ReviewError("Study does not match the retained fingerprint")
    for role, key in zip("ab", study["keys"], strict=True):
        _verify_packet(
            args.study.parent, role, study, key, range(len(study["records"]))
        )
    context, pending = reconcile(study, _read(args.first), _read(args.second))
    third = None
    if pending:
        if not args.round or not args.third:
            raise ReviewError("Include both the adjudication key and third response")
        saved = _open_key(args.round)
        context.update(adjudication=saved["adjudication"], issued_at=saved["issued_at"])
        if canonical_hash(context) != canonical_hash(saved):
            raise ReviewError("First round cannot be reproduced")
        _verify_packet(args.round.parent, "c", study, context["adjudication"], pending)
        third = _read(args.third)
    elif args.round or args.third:
        raise ReviewError("Unexpected adjudication files")
    computed = score(study, context, third)
    report = _read(args.report)
    # The verifier can reproduce the measurements, not the original process metadata.
    for field in ("generated_at", "scoring_revision"):
        computed[field] = report[field]
    if canonical_hash(computed) != canonical_hash(report):
        raise ReviewError("Report measurements cannot be reproduced")
    if _bytes(args.report.with_suffix(".html")) != render_report(computed):
        raise ReviewError("Report HTML differs from the reference rendering")
    print(
        f"Packets and measurements reproduced. Coverage status is {computed['status']}."
    )
    return 0


def _run(args):
    if args.command in ("demo", "prepare"):
        if args.command == "demo":
            from app.eval.review_demo import examples

            frame, records = examples()
        else:
            frame, records = _sample(args)
        study, packets = prepare(frame, records, args.source)
        _save(
            args.out,
            {
                "study.private.json": _seal(study),
                "review-a.json": packets[0],
                "review-b.json": packets[1],
            },
            study["source"],
        )
        print(f"Prepared {len(records)} cases. Keep the study key private.")
        print(f"Study SHA-256 {canonical_hash(study)}")
        if frame.get("possible_identifier_mentions"):
            print(
                f"Privacy warning. {frame['possible_identifier_mentions']} cases may contain "
                "identifiers in visible text. Inspect before distribution.",
                file=sys.stderr,
            )
        return 0
    study = _open_key(args.study)
    if args.command == "verify":
        return _verify(args, study)
    if args.command == "compare":
        context, packet = compare(study, _read(args.first), _read(args.second))
        if packet is not None:
            _save(
                args.out,
                {
                    "round.private.json": _seal(context),
                    "review-c.json": packet,
                },
                study["source"],
            )
            print(f"Independent adjudication needed for {len(packet['cases'])} cases.")
            return 2
        report = score(study, context)
    else:
        report = score(study, _open_key(args.round), _read(args.third))
    _save(args.out, {"report.json": report})
    write_private_bytes(args.out / "report.html", render_report(report))
    print(
        f"Review {report['status']}. Scored {report['scored']} of {report['frame']['sampled']}."
    )
    return 0 if report["status"] == "complete" else 2


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    demo = commands.add_parser(
        "demo", help="Create six fictional cases without a database"
    )
    demo.set_defaults(source="synthetic")
    issue = commands.add_parser(
        "prepare",
        help="Select recorded decisions from one owner and completed time window",
    )
    issue.add_argument("--owner", required=True)
    issue.add_argument("--start", type=datetime.fromisoformat, required=True)
    issue.add_argument("--end", type=datetime.fromisoformat, required=True)
    issue.add_argument("--size", type=int, required=True)
    issue.add_argument("--source", choices=("synthetic", "observed"), required=True)
    pair = commands.add_parser(
        "compare", help="Compare two complete packets of independent answers"
    )
    final = commands.add_parser(
        "finalize", help="Incorporate a third review of unresolved cases"
    )
    verify = commands.add_parser(
        "verify",
        help="Reproduce saved packets and measurements from retained artifacts",
    )
    verify.add_argument("--report", type=Path, required=True)
    verify.add_argument("--expected-study", help="SHA-256 retained at preparation")
    for parser in (demo, issue, pair, final):
        parser.add_argument(
            "--out", type=Path, required=True, help="New private output directory"
        )
    for parser in (pair, final, verify):
        parser.add_argument("--study", type=Path, required=True)
    for parser in (pair, verify):
        parser.add_argument("--first", type=Path, required=True)
        parser.add_argument("--second", type=Path, required=True)
    for parser in (final, verify):
        parser.add_argument("--round", type=Path, required=parser is final)
        parser.add_argument("--third", type=Path, required=parser is final)
    args = cli.parse_args(argv)
    try:
        return _run(args)
    except ReviewError as error:
        print(f"Review failed. {error}.", file=sys.stderr)
    except FileNotFoundError:
        print(
            "Review failed. Check the input files and output directory.",
            file=sys.stderr,
        )
    except FileExistsError:
        print("Refusing to replace existing review output.", file=sys.stderr)
    except Exception:
        # Database exceptions, parser errors and paths may contain private input.
        print(
            "Review failed. Check the database, packet format and study inputs.",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
