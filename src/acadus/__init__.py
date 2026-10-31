"""Compatibility shim for the `acadus` package of acadus-provenance. Use `acadus_exp` instead."""
import warnings

warnings.warn(
    "the 'acadus' package is deprecated; import acadus_exp.artifact instead "
    "(for example: from acadus_exp.artifact import run_context, figure, value)",
    DeprecationWarning,
    stacklevel=2,
)

from acadus_exp.artifact import figure, run_context, value  # noqa: E402
from acadus_exp.manifest_emit import emit_manifest  # noqa: E402

__all__ = ["figure", "value", "run_context", "emit_manifest"]
