"""Render a self-contained offline HTML packet with no answer key or remote assets."""

from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path

from app.eval.blind_review import FORMAT
from app.eval.feedback_curation import canonical_hash


def render(packet, source):
    if set(packet) != {"format", "cases", "packet_id"} or packet["format"] != FORMAT:
        raise ValueError("Not a review packet")
    if packet["packet_id"] != canonical_hash(
        {"format": FORMAT, "cases": packet["cases"]}
    ):
        raise ValueError("Review packet changed")
    template = Path(__file__).with_name("reviewer.html").read_text(encoding="utf-8")
    logic = Path(__file__).with_name("reviewer.js").read_text(encoding="utf-8")
    digest = b64encode(sha256(("\n" + logic + "\n").encode()).digest()).decode()
    # Insert untrusted content last. Even an HTML end tag must remain JSON data.
    data = (
        json.dumps(packet, ensure_ascii=True, allow_nan=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    label = {"observed": "Recorded decisions", "synthetic": "Synthetic exercise"}[
        source
    ]
    return (
        template.replace("__SCRIPT_HASH__", digest)
        .replace("__LOGIC__", logic)
        .replace("__SOURCE__", label)
        .replace("__PACKET__", data)
    ).encode()
