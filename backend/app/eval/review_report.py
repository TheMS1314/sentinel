"""Static aggregate view of a blind study. No key, text evidence or script."""

from html import escape
from pathlib import Path
from string import Template

from app.eval.decision_quality import VERDICTS

ERROR_LABELS = {
    "unsafe_approvals": "Unsafe approvals",
    "unnecessary_restrictions": "Unnecessary restrictions",
    "bypassed_holds": "Approval instead of hold",
    "approved_blocks": "Approval instead of block",
    "unnecessary_holds": "Hold instead of approval",
    "unnecessary_blocks": "Block instead of approval",
}


def _percent(value):
    return "—" if value is None else f"{value:.1%}"


def _interval(pair):
    return "—" if pair is None else " – ".join(map(_percent, pair))


def _row(name, values, headings=None):
    labels = headings or ("",) * len(values)
    cells = "".join(
        f'<td data-heading="{escape(label)}">{escape(str(value))}</td>'
        for value, label in zip(values, labels, strict=True)
    )
    return f'<tr><th scope="row">{escape(name)}</th>{cells}</tr>'


def _quality_rows(metrics):
    for name, label in ERROR_LABELS.items():
        metric = metrics[name] if metrics else None
        fields = (
            (
                f"{metric['errors']} / {metric['eligible']}",
                _percent(metric["rate"]),
                _interval(metric["wilson_95"]),
                f"₹{metric['error_paise'] / 100:,.2f}" if metric["eligible"] else "—",
            )
            if metric
            else ("0 / 0", "—", "—", "—")
        )
        yield _row(
            label,
            fields,
            (
                "Errors / eligible",
                "Rate",
                "95% Wilson interval",
                "Requested in error cases",
            ),
        )


def _sensitivity_rows(bounds):
    for name, label in ERROR_LABELS.items():
        if name not in bounds:
            continue
        item = bounds[name]
        yield _row(
            label,
            (
                f"{item['errors_min']} – {item['errors_max']}",
                f"{item['eligible_min']} – {item['eligible_max']}",
                _interval(item["rate_if_defined"]),
            ),
            ("Errors", "Eligible", "Rate when defined"),
        )


def render_report(report):
    template = Template(
        Path(__file__).with_name("review_report.html").read_text(encoding="utf-8")
    )
    matrix = report["independent_by_recorded"]
    counts = report["by_original_verdict"]
    rows = [_row(v.title(), [matrix[v][r] for r in VERDICTS]) for v in VERDICTS]
    for key, label in [("insufficient", "Unresolved"), ("sampled", "Sampled")]:
        rows.append(_row(label, [counts[r][key] for r in VERDICTS]))
    frame = report["frame"]
    agreement = report["agreement_before_adjudication"]
    kappa = agreement["cohen_kappa"]
    synthetic = report["source"] == "synthetic"
    values = {
        "source": "Synthetic exercise" if synthetic else "Recorded decisions",
        "warning": (
            "Synthetic cases can verify this workflow only. They cannot establish real-world performance."
            if synthetic
            else "Verify independent reviewer identities and sampling before interpreting these results."
        ),
        "mix": (
            f"The sample covers {frame['sample_agents']} distinct agent IDs and "
            f"{frame['sample_merchant_names']} normalized merchant names."
            if "sample_agents" in frame
            else ""
        ),
        "status": "Incomplete" if report["insufficient"] else "All cases scored",
        "study": report["study_sha256"][:12],
        "time": report["generated_at"][:16].replace("T", " "),
        "sample": frame["sampled"],
        "population": frame["eligible"],
        "scored": report["scored"],
        "coverage": _percent(report["coverage"]),
        "missing": report["insufficient"],
        "agreement": _percent(agreement["agreement_rate"]),
        "matched": agreement["agreed"],
        "comparable": agreement["comparable"],
        "disputed": agreement["disputed"],
        "abstentions": agreement["either_insufficient"],
        "adjudicated": report["adjudicated"],
        "kappa": f"{kappa:.3f}" if kappa is not None else "—",
    }
    return template.substitute(
        **{k: escape(str(v)) for k, v in values.items()},
        matrix="".join(rows),
        metrics="".join(_quality_rows(report["decision_quality"])),
        sensitivity="".join(_sensitivity_rows(report["unresolved_sensitivity"])),
    ).encode()
