"""The executor interface. The schema, stored scenarios and the model's instructions know nothing below it.

An executor turns a scenario into its own configuration and data files, runs them, and reports
ten-second windows. Adding another executor means implementing this and nothing else (SIM-FR20).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from ..engine.limits import Limits
from ..engine.windows import Window
from ..guardrails.scope import Origin
from ..protocol.model import Scenario
from ..protocol.validate import Issue


@dataclass(frozen=True)
class Compiled:
    digest: str                       # over the configuration and every data file: the same plan gives the same digest
    folder: Path
    files: dict                       # file name -> its own digest
    request_ids: dict                 # index of the request in the scenario -> the id its measurements carry
    addresses: int                    # how many concrete addresses were computed and checked against the target
    variants: tuple = ()              # the wrong inputs, as dictionaries with the id their measurements carry
    steps: tuple = ()                 # for a search: one compiled plan for each rate


class Handle(Protocol):
    def poll(self) -> int | None: ...
    def stop(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


class Executor(Protocol):
    name: str
    version: str

    def supports(self, scenario: Scenario) -> list[Issue]:
        """What in this scenario the executor cannot run. Empty when it can run all of it."""

    def compile(self, scenario: Scenario, origin: Origin, limits: Limits, seed: int, folder: Path) -> Compiled:
        """Writes configuration and data files. No code, and every address checked against the origin."""

    def start(self, compiled: Compiled, on_line: Callable[[str], None]) -> Handle:
        """Starts the load. on_line receives the executor's console output as it is printed."""

    def windows(self, compiled: Compiled) -> list[Window] | None:
        """The exact windows of a run that ended by itself, or None when it left no report."""
