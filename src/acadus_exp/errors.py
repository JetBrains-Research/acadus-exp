"""The failure type of the command line."""
from __future__ import annotations


class ExpError(Exception):
    """A failure to report as `{"status": "failure", "reason": ...}`, with `extra` keys added.

    `code` (an `extra` key some failures set) is a stable machine-readable name for the cause.
    """

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.extra = extra
