"""Experiment trackers that acadus-exp mirrors runs to. The adapters implement `interfaces.Tracker`.

The built-in one is `mlflow` (optional extra `acadus-exp[mlflow]`). This module holds what adapters share:
the error for an unreachable server and the scrubbing of locations and messages, so that no secret reaches a
tag, a note, or a warning.
"""
from __future__ import annotations

import os
import re

from ..interfaces import AcadusExpPluginError

_USERINFO = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]*@")
_QUERY = re.compile(r"\?[^\s'\"]*")
_SECRET_NAME = re.compile(r"(PASSWORD|TOKEN|SECRET|API_?KEY|CREDENTIAL|ACCESS_KEY)", re.I)


class TrackerUnreachable(AcadusExpPluginError):
    """The tracker's server did not answer. The mirror stops trying it for the rest of the process."""


def public_uri(uri: str | None) -> str | None:
    """`uri` without user information and without a query string."""
    if not uri:
        return uri
    return _QUERY.sub("", _USERINFO.sub(r"\g<scheme>", uri))


def scrub(text: str) -> str:
    """`text` with user information and queries of URLs removed, and the value of every environment variable that
    looks like a secret replaced by `***`."""
    text = _QUERY.sub("", _USERINFO.sub(r"\g<scheme>", str(text)))
    for name, value in os.environ.items():
        if value and len(value) >= 4 and _SECRET_NAME.search(name):
            text = text.replace(value, "***")
    return text
