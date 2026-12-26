"""The planner: decides whether a valid scenario may run, and on what terms. It sends nothing.

A scenario is refused whole, with the rule it broke, when it names another target, uses what the target's
registration does not unlock, or does not fit inside the effective limits. Nothing is ever run in part.

The target is a registration (guardrails/registry.py). What it does not unlock is refused here.
"""

import hashlib
import json
import random
from dataclasses import dataclass, replace
from pathlib import Path

from ..connectors.http import STRESS_IN_FLIGHT
from ..guardrails.registry import Target
from ..guardrails.scope import Origin, ScopeError
from ..protocol import units
from ..protocol.canonical import canonical, digest
from ..protocol.model import Scenario
from ..protocol.validate import Issue, peak_rate, search_steps, total_seconds, validate_data
from . import inputs
from .limits import ENGINE_MAX, Limits, effective

MIN_WITHIN = 90         # seconds. Marsad measures once a minute and reads the logs half a minute late.
FEW = 5                 # below this many of each wrong input, some may not be sent at all


@dataclass(frozen=True)
class Plan:
    scenario: Scenario
    digest: str
    target: Target
    origin: Origin
    limits: Limits
    seed: int
    expected_requests: int        # load and stress
    load_requests: int            # the load executor's part
    seconds: int
    categories: frozenset         # overload, stress, mutation: what the target must unlock
    not_evaluable: tuple          # what will end as "not evaluable", told before approval
    notes: tuple = ()             # what else the person who approves should know
    steps: tuple = ()             # for a search: the ordinary scenario of each rate

    @property
    def step_digests(self) -> list[str]:
        return [digest(s) for s in self.steps]


def search_scenarios(s: Scenario) -> tuple[Scenario, ...]:
    """A search is a series of ordinary scenarios, each of which can be stored and run again by itself (SIM-FR46)."""
    if s.search is None:
        return ()
    base, step, out = s.load.phases[0].start_rate, units.rate_value(s.search.step), []
    for i in range(search_steps(s)):
        rate = units.format_rate(round(base + i * step, 3))
        data = {k: v for k, v in canonical(s).items() if k != "search"}
        data["load"] = {"profile": "steady", "phases": [{**data["load"]["phases"][0], "arrivals": rate}]}
        tail = "-at-" + rate[:-2].replace(".", "-")
        data["scenario"] = s.scenario[:64 - len(tail)].rstrip("-") + tail
        made = validate_data(data)
        assert made.ok, made.issues
        out.append(made.scenario)
    return tuple(out)


def _load(s: Scenario) -> float:
    once = sum((p.start_rate + p.end_rate) / 2 * p.seconds for p in s.load.phases)
    if s.search is None:
        return once
    base, step, seconds = s.load.phases[0].start_rate, units.rate_value(s.search.step), s.load.phases[0].seconds
    return sum((base + i * step) * seconds for i in range(search_steps(s)))


def load_requests(s: Scenario) -> int:
    return round(_load(s))


def expected_requests(s: Scenario) -> int:
    """Arrivals are scheduled, not reactive, so the number of requests a scenario asks for is arithmetic."""
    stress = 0.0
    if s.stress is not None:
        seconds = next((p.seconds for p in s.load.phases if p.name == s.stress.during), None) or sum(p.seconds for p in s.load.phases)
        stress = units.rate_value(s.stress.rate) * seconds * (search_steps(s) if s.search else 1)
    return int(_load(s) + stress + 0.999)


def plan(s: Scenario, target: Target, executor, engine: Limits = ENGINE_MAX, seed: int | None = None, watched: bool = False) -> tuple[Plan | None, list[Issue]]:
    """watched: a simulation Marsad is connected, so what Marsad shows can be judged."""
    issues: list[Issue] = []
    origin = None
    try:
        origin = Origin(target.base_url)
    except ScopeError as e:
        issues.append(Issue("target", "target.address", str(e)))
    if s.target != target.id:
        issues.append(Issue("target", "target.mismatch", f"The scenario names the target '{s.target}', not '{target.id}'."))
    if s.environment != target.environment:
        issues.append(Issue("environment", "target.environment", f"The scenario says {s.environment}. The target is {target.environment}."))

    categories = frozenset(name for name, present in (
        ("overload", peak_rate(s) > target.ordinary_arrivals), ("stress", s.stress is not None), ("mutation", s.inputs is not None)) if present)
    for name in sorted(categories - target.unlocks):
        what = f"It asks for up to {units.format_rate(peak_rate(s))}, above the target's ordinary {units.format_rate(target.ordinary_arrivals)}." if name == "overload" else ""
        issues.append(Issue({"overload": "load", "mutation": "inputs"}.get(name, name), f"locked.{name}", f"The registration of '{target.id}' does not unlock {name}. {what}".strip(), (units.format_rate(peak_rate(s)),)))

    if s.credential is not None and s.credential not in target.credentials:
        issues.append(Issue("credential", "credential.unknown", f"No credential '{s.credential}' is stored for '{target.id}'."))
    if s.search is not None and any(units.rate_value(r) != int(units.rate_value(r)) for r in (s.search.step,)):
        issues.append(Issue("search.step", "unsupported.rate", "The load executor sends whole numbers of requests a second. Use a whole step."))
    if s.stress is not None and s.stress.hold is not None and (open_at_once := units.rate_value(s.stress.rate) * units.duration_seconds(s.stress.hold)) > STRESS_IN_FLIGHT:
        issues.append(Issue("stress.hold", "stress.in_flight", f"This keeps about {open_at_once:g} slow requests open at once. The most is {STRESS_IN_FLIGHT}: lower the rate or the hold.", (f"{open_at_once:g}",)))
    wrong = inputs.variants(s)
    if len(wrong) > inputs.MAX_VARIANTS:
        issues.append(Issue("inputs.mutate", "inputs.too_many", f"These fields give {len(wrong)} wrong inputs. The most in one scenario is {inputs.MAX_VARIANTS}: name fewer fields.", (len(wrong),)))
    for i, a in enumerate(s.assert_.marsad):
        if a.service is not None and a.service not in target.services:
            issues.append(Issue(f"assert.marsad[{i}].service", "service.unknown", f"'{a.service}' is not a service of '{target.id}'. They are: {', '.join(target.services)}."))
        if a.expects_event and units.duration_seconds(a.within) < MIN_WITHIN:
            issues.append(Issue(f"assert.marsad[{i}].within", "assertion.too_soon", f"Marsad needs up to {MIN_WITHIN} seconds to see anything. Give it at least that.", (MIN_WITHIN,)))
    issues += executor.supports(s)

    limits = effective(s, target.ceiling, engine)
    peak, seconds, requests = peak_rate(s), total_seconds(s), expected_requests(s)
    if peak > limits.max_arrivals:
        issues.append(Issue("limits.max_arrivals", "limits.arrivals", f"The scenario asks for up to {units.format_rate(peak)}. The effective limit is {units.format_rate(limits.max_arrivals)}.", (units.format_rate(peak),)))
    if seconds > limits.max_duration:
        issues.append(Issue("limits.max_duration", "limits.duration", f"The scenario sends load for {units.format_duration(seconds)}. The effective limit is {units.format_duration(limits.max_duration)}.", (units.format_duration(seconds),)))
    if requests > limits.max_requests:
        issues.append(Issue("limits.max_requests", "limits.requests", f"The scenario sends about {requests} requests. The effective limit is {limits.max_requests}.", (requests,)))
    least = getattr(executor, "min_in_flight", 1) + (STRESS_IN_FLIGHT if s.stress else 0)
    if limits.max_in_flight < least:
        issues.append(Issue("limits.max_in_flight", "limits.in_flight", f"The cap on requests in flight must be at least {least} on this machine, or the load executor loses arrivals without counting them.", (least,)))
    if issues:
        return None, issues

    undecided = () if watched else tuple(
        Issue(f"assert.marsad[{i}]", "not_evaluable.marsad", "No simulation Marsad is connected, so this cannot be decided.") for i, _ in enumerate(s.assert_.marsad))
    notes = []
    if wrong:
        each = load_requests(s) * units.percent_value(s.inputs.share) / 100 / len(wrong)
        if each < FEW:
            notes.append(Issue("inputs", "inputs.few", f"Each of the {len(wrong)} wrong inputs is sent about {each:.1f} times, chosen at random. Some may not be sent. Use a larger share or more time.", (f"{each:.1f}",)))
    if seed is None:
        seed = s.seed if s.seed is not None else random.SystemRandom().randrange(2**31)
    return Plan(s, digest(s), target, origin, limits, seed, requests, load_requests(s), seconds, categories, undecided, tuple(notes), search_scenarios(s)), []


def compile_plan(executor, p: Plan, folder: Path):
    """What will run: one compiled plan, or for a search one for each rate, under one digest."""
    header = p.target.credentials.get(p.scenario.credential) if p.scenario.credential else None
    if not p.steps:
        return executor.compile(p.scenario, p.origin, p.limits, p.seed, folder, header)
    steps = tuple(executor.compile(s, p.origin, p.limits, p.seed, Path(folder) / f"step-{i + 1:02}", header) for i, s in enumerate(p.steps))
    files = {f"step-{i + 1:02}/{name}": d for i, c in enumerate(steps) for name, d in c.files.items()}
    whole = hashlib.sha256(json.dumps([c.digest for c in steps]).encode("utf-8")).hexdigest()
    return replace(steps[0], digest=whole, folder=Path(folder), files=files, addresses=sum(c.addresses for c in steps), steps=steps)
