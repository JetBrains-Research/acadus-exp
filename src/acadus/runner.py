"""Re-exports `acadus_exp.manifest_emit`; use `acadus-exp emit-manifest` instead."""
import sys

from acadus_exp.manifest_emit import emit_manifest  # noqa: F401

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "emit-manifest":
        root = sys.argv[2] if len(sys.argv) > 2 else "."
        emit_manifest(root)
    else:
        print("Usage: python -m acadus.runner emit-manifest [project_root]")
        sys.exit(1)
