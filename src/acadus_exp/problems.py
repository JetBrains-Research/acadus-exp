"""One problem record for manifest and configuration checks."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Problem:
    """A located finding. `severity` is `error` (the entry is unusable) or `warning`.

    `source` is the file, `scope` names the entry inside it (a producer id, a target name),
    and `field` is the dotted key within that entry.
    """

    message: str
    severity: str = "error"
    source: str | None = None
    scope: str | None = None
    field: str | None = None

    def to_dict(self) -> dict:
        out: dict = {"severity": self.severity, "message": self.message}
        for key in ("source", "scope", "field"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        return out

    @property
    def is_error(self) -> bool:
        return self.severity == "error"


def errors(problems: list[Problem]) -> list[Problem]:
    return [p for p in problems if p.is_error]
