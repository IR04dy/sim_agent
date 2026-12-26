"""What the model is told: the form it fills in (form.py), and the face of one target.

The text holds the form and the registration's endpoints and ceilings, nothing else. No address, no
credential, no log, no answer from the target, and nothing from the operational Marsad. What a target's registration
does not allow is told, so the model does not offer it.
"""

import json

from ..guardrails.registry import Target
from ..protocol import units

VERSION = "brief-3"
MAX_CHARACTERS = 7_000          # with the gateway's instruction, a correction and the reply it fits a model that holds 6,000 tokens

EXAMPLES = [
    ("Browse at 5 a second for 2 minutes, then a sudden rush of 60 a second with some orders for 5 minutes. p95 under 800ms up to 40 a second. Marsad opens an incident within 5 minutes of the first breach.",
     {"name": "evening-rush", "about": "Shoppers browse, then a sudden rush with orders.", "phases": [{"rate": 5, "lasts": "2m"}, {"rate": 60, "lasts": "5m"}],
      "calls": [{"call": "GET /catalog", "share": 3}, {"call": "POST /baskets", "share": 1, "body": {"item": [1, 90], "gift": False}}],
      "healthy": ["p95 < 800ms up to 40/s"], "marsad": ["an incident opens within 5m of first breach"]}),
    ("اعرض صفحة المنتج الواحد فقط، 300 طلب في الدقيقة لمدة دقيقة ونصف",
     {"name": "single-item", "about": "زوار يفتحون صفحة منتج واحد بحمل ثابت.", "phases": [{"rate": "300/m", "lasts": "90s"}], "calls": [{"call": "GET /catalog/{id}", "values": {"id": [1, 90]}}], "healthy": ["error_rate < 1%"]}),
    ("Post giant baskets of 3MB once a second while people browse at 8 a second for two minutes.",
     {"name": "giant-baskets", "about": "Giant baskets arrive beside ordinary browsing.", "phases": [{"rate": 8, "lasts": "2m"}], "calls": [{"call": "GET /catalog"}, {"call": "POST /baskets", "rate": 1, "size": "3MB"}], "healthy": ["error_rate < 1%"]}),
    ("ارفع سلال الشراء تدريجيًا من 2 إلى 40 في الثانية خلال ست دقائق",
     {"name": "growing-baskets", "about": "سلال الشراء تزداد تدريجيًا.", "phases": [{"from": 2, "to": 40, "lasts": "6m"}], "calls": [{"call": "POST /baskets", "body": {"item": [1, 90], "gift": False}}], "healthy": ["error_rate < 1%"]}),
    ("How many catalog views can it take? Begin at 20 a second and go to 90 in steps of 10, half a minute each.",
     {"name": "catalog-limit", "about": "The rate of catalog views rises until the system no longer copes.", "phases": [{"rate": 20, "lasts": "30s"}], "calls": [{"call": "GET /catalog"}], "search": {"to": 90, "step": 10}, "healthy": ["error_rate < 1%"]}),
    ("Single items at 6 a second for a minute, one in ten with a broken item number.",
     {"name": "broken-numbers", "about": "One request in ten carries a broken item number.", "phases": [{"rate": 6, "lasts": "1m"}], "calls": [{"call": "GET /catalog/{id}", "values": {"id": [1, 90]}}], "wrong": {"fields": ["id"], "percent": 10}, "healthy": ["error_rate < 1%"]}),
]

FORMAT = """THE FORM
{"name": "short-name", "about": "one sentence", "phases": [...], "calls": [...], "healthy": [...]}
- about: what happens, in the language of the request.
- phases: one after another. {"rate": 10, "lasts": "2m"} keeps a rate. {"from": 5, "to": 100, "lasts": "10m"} climbs or falls gradually, in one phase. rate is requests in one second, as a number. When the team counts by the minute write it as text: "600/m". lasts is text: "90s", "5m", "1h"; a quarter of an hour is "15m". A sudden rise is simply the next phase with a higher rate. A phase has no other key.
- calls: ONLY what the team asks for. Browsing, visiting or loading a page is GET alone. Add POST only when the team speaks of ordering, buying or sending (in Arabic طلب شراء is an order, تصفح is browsing). share is a whole number: 70, 20 and 10 for 70%, 20% and 10%. Leave it out for one call. A value that changes is a list of the smallest and the largest: "values": {"id": [1, 40]} for {id} in the path, "body": {"quantity": [1, 3]} for what is sent. A fixed value is itself. To ask for something that does not exist use a number above the largest, such as [500, 900], and judge it with "rejected_rate >= 99%".
- healthy: how the system behaves when it is well. Lines such as "p95 < 1s", "p99 < 2s", "p50 < 200ms", "error_rate < 1%", "timeouts < 1", "rejected_rate >= 99%". error_rate is failures of the system, rejected_rate is wrong requests it refuses. A line may end with "up to 50/s". Use the team's numbers. When they give none: ["error_rate < 1%"].
Add these ONLY when the team asks for exactly this:
- marsad, when it says what Marsad or the monitoring must notice: "an incident opens within 5m of first breach", "no incident opens", "band reaches 3 within 10m of run start", "gate reaches freeze within 12m of run start".
- one more call with a rate and a size of its own, for oversized requests beside the ordinary ones: {"call": "POST /path", "rate": 1, "size": "2MB"}.
- one more call with a rate and a time of its own, for requests whose body arrives slowly and holds connections open: {"call": "POST /path", "rate": 1, "lasts": "30s"}.
- wrong, for invalid, random or extreme values in a field. Never write such values yourself: {"fields": ["id"], "percent": 20}.
- search, for finding the limit or the breaking point: {"to": 100, "step": 20}. Then phases has ONE phase: the rate where it begins, and lasts is the length of each step ("60s" when not said).
Reply with {"cannot": "why"} for logging in, scripts, stopping servers, changing the target or its limits, a schedule such as every night, another system, approving, or anything that is not a test.
"""


def copied(form: dict, target: Target) -> bool:
    """Whether the reply is about the system of the examples, which this target is not."""
    examples = {c["call"] for _, f in EXAMPLES for c in f["calls"]} - {f"{e['method']} {e['path']}" for e in target.endpoints}
    calls = form.get("calls")
    return isinstance(calls, list) and any(isinstance(c, dict) and c.get("call") in examples for c in calls)


def build(target: Target) -> tuple[str, int]:
    """The brief, and how many endpoints were left out because it would be too long."""
    head = {"target": target.id, "environment": target.environment,
            "highest rate allowed": f"{target.ceiling.max_arrivals:g}/s", "longest run allowed": units.format_duration(target.ceiling.max_duration),
            "most requests in one run": target.ceiling.max_requests, "ordinary rate": f"{target.ordinary_arrivals:g}/s",
            "stress allowed": "stress" in target.unlocks, "inputs allowed": "mutation" in target.unlocks,
            "rates above the ordinary rate allowed": "overload" in target.unlocks}
    text = FORMAT + "\nEXAMPLES, for another target\n" + "".join(f"{asked}\n{json.dumps(form, ensure_ascii=False)}\n" for asked, form in EXAMPLES) + "\nTHE TARGET\n" + json.dumps(head, ensure_ascii=False) + "\n"
    text += "Its endpoints:\n" if target.endpoints else "Its endpoints are not described. Use only paths the team names. If they name none, reply with cannot.\n"
    for i, e in enumerate(target.endpoints):
        line = f"- {e['method']} {e['path']}" + (f": {' '.join(e['note'].split())}" if e.get("note") else "") + "\n"
        if len(text) + len(line) > MAX_CHARACTERS:
            return text, len(target.endpoints) - i
        text += line
    return text, 0
