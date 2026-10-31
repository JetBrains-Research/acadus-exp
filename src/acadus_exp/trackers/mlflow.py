"""The MLflow tracker: one MLflow run per acadus-exp run, found again by its `acadus.run_id` tag.

Needs the `mlflow` extra (`pip install acadus-exp[mlflow]`, which installs `mlflow-skinny`; a full `mlflow` works too).
Options (from the `trackers.mlflow` block of `compute.yaml`):

| Option | Meaning |
|---|---|
| `tracking_uri` | Where MLflow runs. Default: the environment variable `MLFLOW_TRACKING_URI`. There is no local default |
| `experiment_name` | The MLflow experiment for every run. Default: the acadus-exp experiment id, else the producer id |
| `timeout` | Seconds before one HTTP request gives up (default 10) |
| `retries` | HTTP retries per request (default 1) |

Credentials are read by MLflow from `MLFLOW_TRACKING_USERNAME`, `MLFLOW_TRACKING_PASSWORD`, and `MLFLOW_TRACKING_TOKEN`.
MLflow versions that keep file stores in maintenance mode need `MLFLOW_ALLOW_FILE_STORE=true` for a `file://` location.
"""
from __future__ import annotations

import os
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any, ClassVar

from ..interfaces import API_VERSION, AcadusExpPluginError, ImportedRun, JobState, RunInfo
from . import TrackerUnreachable, public_uri, scrub

RUN_TAG = "acadus.run_id"
_STATUS = {
    JobState.FINISHED: "FINISHED",
    JobState.FAILED: "FAILED",
    JobState.LOST: "FAILED",
    JobState.CANCELLED: "KILLED",
    JobState.QUEUED: "RUNNING",
    JobState.RUNNING: "RUNNING",
}
_CHUNK = 100
_UNREACHABLE_MARKERS = ("API request to", "Max retries exceeded", "Failed to establish a new connection", "Connection refused",
                        "Name or service not known", "nodename nor servname", "timed out", "Read timed out", "RetryError")


def _ms(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _text(value: Any) -> str:
    """A parameter value as MLflow stores it: a string of at most 500 characters."""
    import json
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return text if len(text) <= 500 else text[:497] + "..."


def metric_name(name: str) -> str:
    """MLflow allows letters, digits, and `_ - . : /` and spaces in a name."""
    import re
    return re.sub(r"[^A-Za-z0-9_\-.:/ ]", "_", name)


class MlflowTracker:
    kind: ClassVar[str] = "mlflow"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, options: Mapping[str, Any]):
        self.options = dict(options)
        uri = self.options.get("tracking_uri") or os.environ.get("MLFLOW_TRACKING_URI")
        if not uri:
            raise AcadusExpPluginError("MLflow has no location: set `tracking_uri` under `trackers.mlflow` in .acadus/compute.yaml or the environment variable MLFLOW_TRACKING_URI")
        self.tracking_uri = str(uri)
        # MLflow retries a refused connection for minutes by default; a failed mirror must come back quickly.
        os.environ["MLFLOW_HTTP_REQUEST_TIMEOUT"] = str(int(self.options.get("timeout", 10)))
        os.environ["MLFLOW_HTTP_REQUEST_MAX_RETRIES"] = str(int(self.options.get("retries", 1)))
        os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
        try:
            import mlflow
            from mlflow import MlflowClient
        except ImportError as e:
            raise AcadusExpPluginError("the mlflow package is not installed; run `pip install 'acadus-exp[mlflow]'`") from e
        self._mlflow = mlflow
        try:
            self._client = MlflowClient(tracking_uri=self.tracking_uri, registry_uri=self.tracking_uri)
        except Exception as e:  # noqa: BLE001
            raise self._error(e, "cannot open the tracking location") from e
        self._ended: dict[str, int | None] = {}

    # Errors ---------------------------------------------------------------------------------

    def _error(self, e: BaseException, what: str) -> AcadusExpPluginError:
        message = scrub(str(e)).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        text = f"MLflow at {public_uri(self.tracking_uri)}: {what}: {message}"
        if any(m in str(e) for m in _UNREACHABLE_MARKERS) or type(e).__name__ in ("ConnectionError", "Timeout", "RetryError", "ConnectTimeout", "ReadTimeout"):
            return TrackerUnreachable(text)
        return AcadusExpPluginError(text)

    def _wrap(self, what: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except AcadusExpPluginError:
            raise
        except Exception as e:  # noqa: BLE001 - MLflow raises its own and requests' exceptions
            raise self._error(e, what) from e

    def describe(self) -> dict:
        return {"mlflow_version": getattr(self._mlflow, "__version__", None), "tracking_uri": public_uri(self.tracking_uri)}

    # The Tracker operations -----------------------------------------------------------------

    def _experiment_id(self, name: str, *, create: bool = True) -> str | None:
        exp = self._wrap("looking up the experiment", self._client.get_experiment_by_name, name)
        if exp is None:
            if not create:
                return None
            try:
                return self._client.create_experiment(name)
            except Exception as e:  # noqa: BLE001 - another process may have created it
                exp = self._wrap("looking up the experiment", self._client.get_experiment_by_name, name)
                if exp is None:
                    raise self._error(e, f"cannot create the experiment '{name}'") from e
        if getattr(exp, "lifecycle_stage", "active") == "deleted":
            raise AcadusExpPluginError(f"the MLflow experiment '{name}' is deleted; restore it in MLflow or set another `experiment_name`")
        return exp.experiment_id

    def _find(self, experiment_id: str, run_id: str) -> str | None:
        found = self._wrap("searching for the run", self._client.search_runs, [experiment_id], filter_string=f"tags.`{RUN_TAG}` = '{run_id}'", max_results=1)
        return found[0].info.run_id if found else None

    def start(self, run: RunInfo) -> str:
        name = self.options.get("experiment_name") or run.experiment or run.producer
        experiment_id = self._experiment_id(str(name))
        tags = {**dict(run.tags), RUN_TAG: run.run_id}
        existing = self._find(experiment_id, run.run_id)
        if existing is None:
            existing = self._wrap("creating the run", self._client.create_run, experiment_id, start_time=_ms(run.started_at), tags=tags, run_name=run.run_id).info.run_id
        else:
            self._set_tags(existing, tags)
        self._ended[existing] = _ms(run.ended_at)
        return existing

    def _set_tags(self, external_id: str, tags: Mapping[str, str]) -> None:
        from mlflow.entities import RunTag
        items = [RunTag(k, str(v)[:5000]) for k, v in tags.items()]
        for i in range(0, len(items), _CHUNK):
            self._wrap("writing tags", self._client.log_batch, external_id, tags=items[i:i + _CHUNK])

    def log_params(self, external_id: str, params: Mapping[str, Any]) -> None:
        from mlflow.entities import Param
        current = self._wrap("reading the run", self._client.get_run, external_id).data.params
        items = [Param(str(k), _text(v)) for k, v in params.items() if current.get(str(k)) != _text(v)]
        for i in range(0, len(items), _CHUNK):
            self._wrap("writing parameters", self._client.log_batch, external_id, params=items[i:i + _CHUNK])

    def log_metrics(self, external_id: str, metrics: Mapping[str, float], *, step: int | None = None) -> None:
        from mlflow.entities import Metric
        current = self._wrap("reading the run", self._client.get_run, external_id).data.metrics
        now = int(time.time() * 1000)
        items = []
        for key, value in metrics.items():
            name = metric_name(str(key))
            if name in current and current[name] == float(value) and step is None:
                continue  # a second mirror of the same value adds no point to the metric's history
            items.append(Metric(name, float(value), now, step or 0))
        for i in range(0, len(items), _CHUNK * 10):
            self._wrap("writing metrics", self._client.log_batch, external_id, metrics=items[i:i + _CHUNK * 10])

    def log_artifact(self, external_id: str, path: str, *, artifact_path: str | None = None) -> None:
        self._wrap("uploading a file", self._client.log_artifact, external_id, str(path), artifact_path)

    def set_tags(self, external_id: str, tags: Mapping[str, str]) -> None:
        self._set_tags(external_id, tags)

    def finish(self, external_id: str, state: JobState) -> None:
        status = _STATUS.get(JobState(state), "FAILED")
        self._wrap("closing the run", self._client.set_terminated, external_id, status, self._ended.get(external_id))

    def import_run(self, external_id: str) -> ImportedRun:
        try:
            run = self._client.get_run(external_id)
        except Exception as e:  # noqa: BLE001
            raise self._error(e, f"cannot read run {external_id}") from e
        return ImportedRun(external_id, dict(run.data.params), dict(run.data.metrics), run.info.status)

    def list_runs(self, experiment: str, limit: int = 100) -> list[dict]:
        experiment_id = self._experiment_id(experiment, create=False)
        if experiment_id is None:
            raise AcadusExpPluginError(f"MLflow at {public_uri(self.tracking_uri)} has no experiment named '{experiment}'")
        found = self._wrap("listing runs", self._client.search_runs, [experiment_id], max_results=limit, order_by=["attributes.start_time DESC"])
        out = []
        for run in found:
            tags = {k: v for k, v in run.data.tags.items() if not k.startswith("mlflow.") or k == "mlflow.runName"}
            out.append({"external_id": run.info.run_id, "name": run.info.run_name, "state": run.info.status,
                        "start_time": datetime.fromtimestamp(run.info.start_time / 1000).astimezone().isoformat(timespec="seconds") if run.info.start_time else None,
                        "params": dict(run.data.params), "metrics": dict(run.data.metrics), "tags": tags,
                        "acadus_run_id": run.data.tags.get(RUN_TAG)})
        return out
