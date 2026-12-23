"""Shared bootstrap: start headless QGIS + Processing and log every processing.run call."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import datetime as _dt
import json
import os
from pathlib import Path
import sys
from typing import Any

from qgis.core import QgsApplication, QgsVectorLayer


@dataclass(frozen=True, slots=True)
class PipelinePaths:
    """Canonical project paths derived from the repository root."""

    root: Path

    @property
    def raw_dir(self) -> Path:
        return self.root / "data" / "raw"

    @property
    def raw_gpkg(self) -> Path:
        return self.raw_dir / "raw_downloads.gpkg"

    @property
    def out_gpkg(self) -> Path:
        return self.root / "data" / "output" / "CS12_Roadway_Enrichment.gpkg"

    @property
    def shp_dir(self) -> Path:
        return self.root / "data" / "output" / "shapefiles"

    @property
    def docs_dir(self) -> Path:
        return self.root / "docs"

    @property
    def history_json(self) -> Path:
        return self.docs_dir / "geoprocessing_history.json"

    @property
    def project_file(self) -> Path:
        return self.root / "CS12_Roadway_Enrichment.qgz"


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """Structured record of a single QGIS Processing execution."""

    step: str
    algorithm: str
    note: str
    started: str
    seconds: float
    parameters: dict[str, Any]
    results: dict[str, Any]

    @property
    def python_command(self) -> str:
        return f"processing.run({self.algorithm!r}, {json.dumps(self.parameters)})"

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["python_command"] = self.python_command
        return payload


PATHS = PipelinePaths(root=Path(__file__).resolve().parent.parent)

# Module-level string aliases preserved for existing scripts
ROOT = str(PATHS.root)
RAW_GPKG = str(PATHS.raw_gpkg)
OUT_GPKG = str(PATHS.out_gpkg)
SHP_DIR = str(PATHS.shp_dir)
DOCS = str(PATHS.docs_dir)
HISTORY_JSON = str(PATHS.history_json)

_qgs: QgsApplication | None = None
HISTORY: list[dict[str, Any]] = []


def start() -> QgsApplication:
    """Initialize headless QGIS and its Processing framework once."""
    global _qgs
    # Reuse the existing QgsApplication singleton if already initialized in-process.
    if _qgs is not None:
        return _qgs
    prefix = os.environ.get("QGIS_PREFIX_PATH", r"X:/QGIS/apps/qgis")
    QgsApplication.setPrefixPath(prefix, True)
    # Second argument False disables GUI initialization for headless CLI execution.
    _qgs = QgsApplication([], False)
    _qgs.initQgis()
    # Processing lives under the QGIS plugins directory rather than standard site-packages.
    sys.path.append(os.path.join(prefix, "python", "plugins"))
    from processing.core.Processing import Processing  # noqa: E402
    from qgis.analysis import QgsNativeAlgorithms  # noqa: E402

    Processing.initialize()
    reg = QgsApplication.processingRegistry()
    if not reg.providerById("native"):
        reg.addProvider(QgsNativeAlgorithms())
    return _qgs


@contextmanager
def qgis_session() -> Iterator[QgsApplication]:
    """Context manager that guarantees QGIS is initialized for a script run."""
    yield start()


@contextmanager
def ogr_dataset(path: Path | str, *, update: bool = False) -> Iterator[Any]:
    """Open an OGR dataset and ensure the handle is released on exit."""
    from osgeo import ogr

    ogr.UseExceptions()
    ds = ogr.Open(str(path), update=1 if update else 0)
    if ds is None:
        raise RuntimeError(f"Failed to open OGR dataset: {path}")
    try:
        yield ds
    finally:
        # GDAL/OGR flushes SQLite/GeoPackage changes and releases file locks when the reference is dropped.
        ds = None


def _jsonable(value: Any) -> Any:
    """Recursively coerce QGIS/Path objects into JSON-serializable primitives."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, QgsVectorLayer):
        # Store the layer URI/source string rather than an unserializable C++ object repr.
        return value.source()
    return str(value)


def run(step: str, alg: str, params: dict[str, Any], note: str = "") -> dict[str, Any]:
    """Execute a QGIS Processing algorithm and append an entry to HISTORY."""
    import processing

    t0 = _dt.datetime.now()
    print(f"\n>> [{step}] {alg}  {note}", flush=True)
    res = processing.run(alg, params)
    t1 = _dt.datetime.now()
    # Capture both inputs and outputs as a structured HistoryEntry for auditability.
    entry = HistoryEntry(
        step=step,
        algorithm=alg,
        note=note,
        started=t0.isoformat(timespec="seconds"),
        seconds=round((t1 - t0).total_seconds(), 1),
        parameters=_jsonable(params),
        results=_jsonable(res),
    )
    record = entry.to_dict()
    HISTORY.append(record)
    print(f"   done in {entry.seconds} s -> {entry.results}", flush=True)
    return res


def save_history() -> None:
    """Persist recorded Processing steps to docs/geoprocessing_history.json."""
    PATHS.docs_dir.mkdir(parents=True, exist_ok=True)
    PATHS.history_json.write_text(json.dumps(HISTORY, indent=2), encoding="utf-8")
