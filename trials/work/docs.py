import filecmp, json, os, shutil, sys
sys.path.insert(0, '.')


def sub(p, pairs):
    s = open(p, 'rb').read().decode('utf-8')
    for a, b in pairs:
        assert s.count(a) == 1, (p, a[:80], s.count(a))
        s = s.replace(a, b)
    open(p, 'wb').write(s.encode('utf-8'))


os.makedirs('targets', exist_ok=True)
shop = {
    "id": "shop-sim", "base_url": "http://127.0.0.1:5320", "environment": "test",
    "ceiling": {"max_arrivals": 150, "max_duration": 900, "max_requests": 100000, "max_in_flight": 500},
    "ordinary_arrivals": 20, "unlocks": ["overload", "stress"],
    "services": ["shop-gateway", "shop-orders", "shop-payments", "shop-inventory"], "telemetry": "marsad-sim-requests-shop-",
    "endpoints": [
        {"method": "GET", "path": "/api/products", "note": "All products"},
        {"method": "GET", "path": "/api/products/{id}", "note": "One product, 1 to 40"},
        {"method": "POST", "path": "/api/orders", "note": "productId, quantity, card"},
        {"method": "GET", "path": "/api/orders/{id}", "note": "One order"}]}
open('targets/shop-sim.json', 'w', encoding='utf-8', newline='\n').write(json.dumps(shop, indent=2) + '\n')
from sim_agent.guardrails import registry
from sim_agent.guardrails.settings import Settings
print('shop-sim registration:', registry.read(shop, Settings())[1] or 'valid')

s = open('README.md', encoding='utf-8').read()
a, b = s.index('## Run a scenario against the counting target'), s.index('## Use the protocol from code')
s = s[:a] + '''## Run a scenario against the counting target

Start the target and the engine, each in its own window:

```powershell
python tests\\standin.py --port 5460 --second 5461
```

```powershell
python -m sim_agent serve
```

Then, in a third window, register the target, plan, approve and run. Each command prints the next one:

```powershell
python -m sim_agent target-add targets\\standin.json --as YourName
```

```powershell
python -m sim_agent plan tests\\fixtures\\engine\\short-mix.yaml --as YourName
```

This scenario goes above the target's ordinary rate, so it is an overload, and someone other than the person who planned
it must approve it. Ctrl+C during a run stops it. `targets\\shop-sim.json` is a registration for the second test shop. Its
ceilings are a proposal until open decision OD-5 is closed.

The engine's data is in `%LOCALAPPDATA%\\Marsad\\simulation` (or `SIM_AGENT_HOME`). `engine.json` there, if the owner writes
one, sets the hard maximums and who needs a second person; `sim_agent/guardrails/settings.py` lists the keys. With
`{"second_person_for": []}` one person can approve everything. The command line signs with the engine's own key, so the
name after `--as` is taken on trust. In Marsad it will come from the sign-in.

''' + s[b:]
for x, y in [
    ("Releases S1 (the scenario protocol) and S2 (the engine), and the S0 trial of the load tool. The engine sends load to\nloopback addresses only: targets, ceilings and bound approvals arrive in S3, and until then it is not for use against a real system.",
     "Releases S1 (the scenario protocol), S2 (the engine) and S3 (the guardrails), and the S0 trial of the load tool. Nothing is sent\nwithout a registered target and an approval by a named person."),
    ("| `sim_agent/guardrails/scope.py` |", "| `sim_agent/guardrails/registry.py` | What may be registered as a target. The registry is the allowlist. |\n| `sim_agent/guardrails/settings.py` | The owner's hard maximums, the second-person rule, protected ports. |\n| `sim_agent/control/service.py` | Submit, plan, approve, start, stop: every rule is enforced here. |\n| `sim_agent/control/api.py` | The signed interface on 127.0.0.1:5440. |\n| `sim_agent/guardrails/scope.py` |"),
    ("228 checks, about four minutes.", "293 checks, about seven minutes."),
    ("\n65 for the engine:", "\n55 for the guardrails: one for each row of the spec's guardrail table, each ending with no request at the target, and\napprovals, races, stop, the rate limit, the signed interface and the audit.\n\n66 for the engine:"),
    ("163 for the protocol:", "172 for the protocol:"),
    ("`PyYAML`, `httpx`, and for the tests `pytest`, `psutil` and `uvicorn`.", "`PyYAML`, `httpx`, `starlette`, `uvicorn`, and for the tests `pytest` and `psutil`."),
]:
    assert s.count(x) == 1, x[:60]
    s = s.replace(x, y)
open('README.md', 'w', encoding='utf-8', newline='\n').write(s)
standin = {**shop, "id": "standin", "base_url": "http://127.0.0.1:5460", "telemetry": "marsad-sim-requests-standin-", "services": ["shop-gateway"], "endpoints": []}
open('targets/standin.json', 'w', encoding='utf-8', newline='\n').write(json.dumps(standin, indent=2) + '\n')
sub('pyproject.toml', [('    "httpx>=0.28,<1",\n', '    "httpx>=0.28,<1",\n    "starlette>=1.6,<2",\n    "uvicorn>=0.52,<1",\n'), (', "uvicorn>=0.52,<1"]', ']')])

sub('../reports/marsad-simulation-agent-spec.md', [
    ("S1 (the protocol) and S2 (the engine) are built", "S1 (the protocol), S2 (the engine) and S3 (the guardrails) are built"),
])
gate = "**Gate.** SC02 to SC05 and SC12. From here on, no test and no person can reach the runner except through the control interface."
sub('../reports/marsad-simulation-agent-implementation-plan.md', [
    ("and releases S1 (the protocol) and S2 (the engine).", "and releases S1 (the protocol), S2 (the engine) and S3 (the guardrails)."),
    ("A stopped run's figures come from the console,", """**Third review, before S3.** Four more, fixed with tests:

| Fault | Now |
|---|---|
| Requests of the stress pattern were not counted under the cap on requests in flight (50 seen under a cap of 30) | The cap covers both |
| A target that answered nothing could pass, if only timeouts were asserted | Inconclusive |
| A target that answers a byte at a time held the engine, even after a stop | Each request of the engine's own sender has a deadline and ends on a stop |
| A stop during teardown was ignored | No further step is sent |

A stopped run's figures come from the console,"""),
    (gate, gate + """

**Built 2026-12-16.** 293 checks pass in all, 55 of them for the guardrails.

| Gate item | Result |
|---|---|
| SC02 | Every row of the guardrail table is refused, with no request at the target or the second listener. A redirect is the exception the table allows: it is answered, not followed. |
| SC03 | No run without an approval. An edit, an expiry, a second use, and any change to the target, a limit or the compiled plan each void it. |
| SC04 | After a stop nothing new arrives. Killing the engine ends the load within a second, and the next start records the run as aborted. |
| SC05 | No ten-second window, wherever it starts, held more than the limit plus 5%. |
| SC12 | The audit tells the whole chain from request to verdict. A planted answer body and the engine's key appear nowhere in its data. There is no planted credential to test yet, because stored credentials are not built. |

Settled while building:

- **What an approval is bound to:** the scenario, the target's registration and revision, the effective limits, the seed and the compiled plan. All of it is worked out again at the start and compared.
- **Overload** means above the target's registered everyday rate (`ordinary_arrivals`). It must be unlocked by the registration.
- **OD-4 is still the owner's.** The build uses the recommendation: an operator approves ordinary traffic, and a different person approves overload, stress and wrong-input runs. The owner's `engine.json` can switch the second person off.
- **Protected ports.** The operational Marsad, the monitored shop, Elasticsearch, the model, the gateways and the databases on this machine can never be registered, under any name for this machine. The owner can add to the list and cannot shorten it.
- **Telemetry is declared, not verified.** The registry checks the index name an administrator gives. That the target really logs there is checked by hand in S0.3.
- **Not built:** stored credentials (a scenario that names one is refused), `POST /pause` (S4) and `POST /plane/clear` (S5).
- The interface uses Starlette directly. FastAPI added nothing here."""),
    ("- **Loopback only** until the registry exists in S3. `--approve-as` records a name and is not yet a bound approval.\n", ""),
])
sub(os.path.expanduser('~/.claude/projects/D--Yousef-Marsad/memory/marsad-simulation-agent.md'), [
    ("(228 checks in all after a second review; loopback targets only until S3).", "and **S3 (the guardrails)** too (293 checks in all). Start the engine with `python -m sim_agent serve` (127.0.0.1:5440); the README has the steps. OD-4 is built as the recommended default (second person for overload, stress and wrong-input runs), not decided by the user."),
])

B = '../backups/sim_agent-s2-session-specs-2026-12-16'
for d in ('sim_agent', 'tests', 'targets'):
    shutil.copytree(d, B + '/' + d, dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__'))
for f in ('README.md', 'pyproject.toml'):
    shutil.copy2(f, B)
print('backup same:', all(filecmp.cmp(f, B + '/' + f, False) for f in ('sim_agent/control/api.py', 'sim_agent/store/db.py', 'sim_agent/protocol/loader.py', 'tests/test_guardrails.py')))
for f in ('fix3.py', 'fix4.py', 'fix5.py', 'fix6.py', 'probe2.py', 'attack.py', 's3-good.sh', 's3-bad.txt'):
    os.remove('trials/work/' + f)
