# Simulation agent

The engine of the Marsad simulation and test agent. A person describes something they want to happen,
the local model writes it as a scenario document, a person approves it, and the engine runs it against a
registered test system through that system's public interface.

- Spec: `../reports/marsad-simulation-agent-spec.md`
- Implementation plan: `../reports/marsad-simulation-agent-implementation-plan.md`

## What is built

Everything in the plan except the proof on the second shop (S6), which is the owner's to run. Nothing is sent
without a registered target and an approval by a named person. People use it in Marsad, under Changes, Simulation.
The command line below does the same without Marsad.

| Module | Does |
|---|---|
| `sim_agent/protocol/model.py` | The schema, version 1. Closed lists, strict types, unknown keys refused. |
| `sim_agent/protocol/units.py` | Values with units (`5/s`, `2m`, `1500ms`, `1%`, `512KB`), each in one normal spelling. |
| `sim_agent/protocol/shorthand.py` | One-line assertions (`p95 < 800ms up to 40/s`) into their structured form. |
| `sim_agent/protocol/loader.py` | Reads YAML or JSON strictly: no repeated key, no alias, no date, 64 KB at most. |
| `sim_agent/protocol/validate.py` | Every violation with its place, rule and a message to act on. Rules that span sections. |
| `sim_agent/protocol/canonical.py` | The normal form, its digest, and YAML for people. |
| `sim_agent/protocol/render.py` | The plain-language summary, English and Arabic, by fixed rules. |
| `sim_agent/authoring/brief.py` | What the model is told: the format, and the target's endpoints and ceilings. |
| `sim_agent/authoring/draft.py` | Words to a scenario: at most two corrections, then notes on what the model chose or left out. |
| `sim_agent/authoring/gateway.py` | The only way to the model: the TSS AI Gateway on this machine. |
| `sim_agent/engine/planner.py`, `limits.py` | Whether a scenario may run, and the effective limits. Refuses whole, never in part. |
| `sim_agent/executors/artillery.py` | Compiles to Artillery configuration and data files, refuses any code in them, starts it. |
| `sim_agent/executors/process.py` | The child process. Windows ends it if the engine dies. |
| `sim_agent/connectors/http.py` | The engine's own sender: preconditions, teardown, the large-payload and slow-send patterns. |
| `sim_agent/protocol/say.py` | The Arabic of every refusal, note and reason. |
| `sim_agent/engine/inputs.py` | Wrong and boundary values for named fields, by fixed rules. |
| `sim_agent/authoring/library.py` | The test library: ready tests by category, their forms and limits. Add a test here: one `Kind` and its shape. |
| `sim_agent/authoring/suggest.py` | Lets the local model choose tests of the library for a target. |
| `sim_agent/engine/observer.py` | Reads what the simulation Marsad noticed, and judges the assertions about it. |
| `sim_agent/engine/compare.py` | A run against its baseline. |
| `sim_agent/control/schedule.py` | When a repeated scenario is due. It then waits for a person. |
| `sim_agent/guardrails/vault.py` | Credentials and the simulation Marsad's key, encrypted for this Windows account. |
| `sim_agent/guardrails/registry.py` | What may be registered as a target. The registry is the allowlist. |
| `sim_agent/guardrails/settings.py` | The owner's hard maximums, protected ports, and which runs need a second person (none by default). |
| `sim_agent/control/service.py` | Submit, plan, approve, start, stop: every rule is enforced here. |
| `sim_agent/control/api.py` | The signed interface on 127.0.0.1:5440. |
| `sim_agent/guardrails/scope.py` | Every address is checked against the target's origin. |
| `sim_agent/engine/windows.py`, `assertions.py` | Ten-second windows, and the verdict on each assertion. |
| `sim_agent/engine/runner.py` | One run, from precondition to verdict. |
| `sim_agent/store/db.py` | SQLite store with write-once results and a hash-chained audit. |

## Run a scenario against the counting target

Start the target and the engine, each in its own window:

```powershell
python tests\standin.py --port 5460 --second 5461
```

```powershell
python -m sim_agent serve
```

Then, in a third window, register the target, plan, approve and run. Each command prints the next one:

```powershell
python -m sim_agent target-add targets\standin.json --as YourName
```

```powershell
python -m sim_agent plan tests\fixtures\engine\short-mix.yaml --as YourName
```

Every run needs an approval, and the person who planned it may give it. Ctrl+C during a run stops it. `tests\fixtures\targets\shop-sim.json` was the registration of the second test shop, kept for the checks. Its
ceilings are a proposal until open decision OD-5 is closed.

## Use it from Marsad

Marsad starts it. With this folder beside `marsad_application`, `python tests\serve.py` starts Marsad, and Marsad starts:

- the engine, on 127.0.0.1:5440, which drafts through the AI gateway Marsad runs for all its AI features (see Marsad's README, "The AI gateway").
  A model that starts later or restarts is used from the next draft on;
- the Marsad that watches, `tools\simulation_plane.py`, on 127.0.0.1:5420, which tells the engine where it is.

`Start-Simulation.ps1` is for running the engine without Marsad. Marsad reads the engine's key from `control.key` in the engine's folder, starts either program again when it stops, and ends both when it ends,
also when it is killed. Nothing is typed on a page. Changes, Simulation, Set-up shows how each is doing. Then add a test system there.

The Marsad that watches reads the targets from the files in `targets/`. A target added only on the page is not watched until it has a file there.
An engine started by hand on 5440 keeps Marsad from starting its own; the page says so, and Marsad starts its own once that one is closed.

On another server, set `Simulation:Folder` (this folder) and `Simulation:Watcher` (`tools\simulation_plane.py`) in Marsad's configuration.
`Simulation:Port`, `Simulation:WatcherPort`, `Simulation:Home` and `Simulation:Drafting` change the defaults.

## Describe a scenario in your own words

This needs the local model (vLLM on port 8000). Start the engine together with its gateway, in place of `serve`:

```powershell
.\Start-Simulation.ps1
```

Then describe what should happen. English and Arabic both work:

```powershell
python -m sim_agent draft shop-sim "Friday surge: 10 a second for 2 minutes, then 80 a second with orders for 5 minutes. p95 under 1 second up to 50 a second." --as YourName --save surge.yaml
```

The target must be registered, with its endpoints described. Without them the model knows only the paths you name. The
answer is one of:

- **A plan**, with the summary, what to check before approving, and the approve command. Nothing has been sent.
- **A refusal**, when the scenario breaks a limit. The scenario is shown as asked, never lowered to fit.
- **The model's no**, with its own reason.
- **No valid scenario** after three replies, with the last problems.

**The model has to be scored first.** In Marsad a Governor presses **Score the model** on Set-up. Until it passes, and again after the model or the
instruction changes, drafting is closed. The test library works without it.

Read the summary and the notes before approving: the model can misunderstand. To change a draft, edit the saved file and
plan it with `--from`, as the output shows. Write no password and no personal data in a request: the words are kept with
the scenario. They go to the model on this machine only.

`python -m sim_agent pause --as YourName` stops drafting, `resume` allows it. Everything else works without the model.

## Data and settings

The engine's data is in `%LOCALAPPDATA%\Marsad\simulation` (or `SIM_AGENT_HOME`). `engine.json` there, if the owner writes
one, sets the hard maximums; `sim_agent/guardrails/settings.py` lists the keys. When Marsad runs the engine, the four rules `simulation.*` on its Rules
page lower them further. To have a different person approve the
heavier runs, write `{"second_person_for": ["overload", "stress", "mutation"]}` there. The command line signs with the engine's own key, so the
name after `--as` is taken on trust. In Marsad it comes from the sign-in.

## Use the protocol from code

```python
from sim_agent.protocol import validate_text, digest, summarize

result = validate_text(open("tests/fixtures/valid/shop-order-surge.yaml", encoding="utf-8").read())
if result.ok:
    print(digest(result.scenario))
    print(summarize(result.scenario, "ar").text)
else:
    for issue in result.issues:
        print(issue)          # requests[1].call: The placeholder {id} has no value. ... [call.unbound]
```

## The load tool and its trial

Artillery 2.0.34 is installed in `tools/artillery/` from a lock file, without install scripts (466 packages, 421 MB,
MPL-2.0). It is run with `ARTILLERY_DISABLE_TELEMETRY=true`. To install it again from the local npm cache with no network:
`npm ci --offline --ignore-scripts` in that folder.

`tests/standin.py` is the counting target: a stand-in system on loopback that records every request it receives.
`trials/artillery_trial.py` starts it on ports 5460 and 5461, runs Artillery against it and writes what was measured to
`trials/results/`. The findings are in the implementation plan, release S0. The one to remember: every compiled
configuration must set `http.pool`, because without it the Node process dies at 300 requests a second and above on this
machine.

## Checks

```powershell
python -m pytest
```

354 checks, about sixteen minutes. They start the counting target and Artillery on spare loopback ports and stop both.

28 for drafting, with a scripted model, so they need no vLLM. How well the real model writes is measured apart, by
`python trials/authoring_trial.py`: 30 requests in `tests/fixtures/authoring/requests.yaml`, results in `trials/results/`.

55 for the guardrails: one for each row of the spec's guardrail table, each ending with no request at the target, and
approvals, races, stop, the rate limit, the signed interface and the audit.

32 for what came last, in `tests/test_modes.py`: assertions about Marsad, wrong inputs, limits search, slow sending, credentials,
baselines, schedules and the Arabic texts. Marsad and the engine together: `marsad_application/tests/simulation.py`.

67 for the engine: the same compiled plan for the same seed, no code in a plan, refusals, windows, verdicts, the
write-once store, stop, a dying engine, redirects, and what a run says it sent against what the target received.

172 for the protocol: 10 valid documents, 82 invalid ones (covering 51 rules, in `tests/fixtures/invalid_cases.yaml`),
digests across runs and a YAML and JSON round trip, the same scenario in other spellings, and the summary
in both languages against every rate, duration, call, assertion and limit in the document.

Needs Python 3.11 with `pydantic` 2, `PyYAML`, `httpx`, `starlette`, `uvicorn`, and for the tests `pytest` and `psutil`.

## Writing a scenario

`tests/fixtures/valid/shop-full.yaml` uses every section. The shortest valid document is
`shop-browse-steady.yaml`. The rules worth knowing first:

- A call is a method and a path (`GET /api/products/{id}`), never a full address. The registered target
  supplies the host.
- A `{placeholder}` in a path gets its value under `params`. A value placed in a path is limited to
  letters, digits, dot, hyphen, underscore and tilde.
- A changing value is one whole template: `{{pick(list)}}`, `{{seq(list)}}` or `{{int(low,high)}}`.
  Lists are under `data`.
- Every value with a unit is written with it. `5` is not a rate; `5/s` is.
- The scenario must fit inside its own `limits`.
- `author` and `approved_by` are recorded by the system. Written in a document, they are dropped.
