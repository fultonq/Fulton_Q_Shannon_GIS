"""
Step 1 - Download the three DC GIS REST layers to a local GeoPackage (raw copies).

* Paging uses objectIds (returnIdsOnly, then POST in chunks), so the 2,000-record
  maxRecordCount limit never truncates the data.
* Geometry is requested in EPSG:26985 (NAD83 / Maryland State Plane, metres). That is
  the District's standard projected CRS, so snap and join distances are true metres.
* Server-side WHERE clauses only make the download smaller (Cityworks has about 1.5 M
  rows). All business filters are applied later in QGIS Processing, so they appear in
  the geoprocessing history.

Run with QGIS's Python:  X:\\QGIS\\bin\\python-qgis.bat 01_download.py
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import wraps
import json
from pathlib import Path
import sys
import time
from typing import Any, ParamSpec, TypeVar
import urllib.parse
import urllib.request

from osgeo import gdal, ogr

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qgis_env as Q  # noqa: E402

gdal.UseExceptions()
ogr.UseExceptions()

OUT_SR = 26985
CHUNK_SIZE = 1000

P = ParamSpec("P")
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class LayerSource:
    """ArcGIS REST feature layer endpoint and its server-side pre-filter."""

    name: str
    url: str
    where: str = "1=1"

    @property
    def query_url(self) -> str:
        return f"{self.url.rstrip('/')}/query"


SOURCES: dict[str, LayerSource] = {
    "permits_raw": LayerSource(
        name="permits_raw",
        url="https://maps2.dcgis.dc.gov/dcgis/rest/services/DCGIS_APPS/DDOT_TOPS/MapServer/23",
    ),
    "roadway_subblock_raw": LayerSource(
        name="roadway_subblock_raw",
        url="https://maps2.dcgis.dc.gov/dcgis/rest/services/DCGIS_DATA/Transportation_WebMercator/MapServer/162",
    ),
    "cityworks_sr_raw": LayerSource(
        name="cityworks_sr_raw",
        url="https://maps2.dcgis.dc.gov/dcgis/rest/services/DDOT/Cityworks/MapServer/1",
        where="INITIATEDDATE >= timestamp '2025-10-01 00:00:00'",
    ),
}


def retry(tries: int = 5, base_delay_s: float = 3.0) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Decorator factory that retries transient network/API errors with linear backoff."""

    def decorator(fn: Callable[P, T]) -> Callable[P, T]:
        # @wraps preserves the wrapped function's __name__, __doc__, and type metadata.
        @wraps(fn)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            last_exc: Exception | None = None
            for attempt in range(1, tries + 1):
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001 - retry any transient failure
                    last_exc = exc
                    print(f"    retry {attempt}/{tries}: {exc}", flush=True)
                    time.sleep(base_delay_s * attempt)
            raise RuntimeError(f"Operation {fn.__name__} failed after {tries} attempts") from last_exc

        return wrapper

    return decorator


@retry(tries=5, base_delay_s=3.0)
def post_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    """POST form-encoded parameters to an ArcGIS REST endpoint and decode JSON."""
    payload = urllib.parse.urlencode({**params, "f": "json"}).encode()
    with urllib.request.urlopen(url, data=payload, timeout=300) as resp:
        data = json.load(resp)
    if "error" in data:
        raise RuntimeError(data["error"])
    return data


def iter_batches(items: Sequence[int], size: int) -> Iterator[Sequence[int]]:
    """Yield contiguous slices of `items` of at most `size` elements."""
    for start in range(0, len(items), size):
        yield items[start:start + size]


def existing_layers(gpkg_path: Path) -> set[str]:
    """Return the set of layer names currently stored in `gpkg_path`."""
    if not gpkg_path.exists():
        return set()
    with Q.ogr_dataset(gpkg_path) as ds:
        return {ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())}


def download_layer(source: LayerSource, *, use_cache: bool = False) -> dict[str, Any]:
    """Download one REST layer in objectId batches and write it to raw_downloads.gpkg."""
    # Clear stale cached pages by default so changed objectId lists never mix old and new pages.
    page_dir = Q.PATHS.raw_dir / source.name
    if not use_cache and page_dir.is_dir():
        for old_page in page_dir.glob("*.json"):
            old_page.unlink()
    page_dir.mkdir(parents=True, exist_ok=True)

    # Fetch sorted objectIds first to bypass ArcGIS REST's 2,000-record maxRecordCount limit.
    ids_resp = post_json(source.query_url, {"where": source.where, "returnIdsOnly": "true"})
    oids = sorted(ids_resp.get("objectIds") or [])
    print(f"[{source.name}] {len(oids):,} features match: {source.where}", flush=True)

    timestamp_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if not oids:
        print(f"[{source.name}] WARNING: 0 features matched; skipping GeoPackage write.", flush=True)
        return {
            "layer": source.name,
            "url": source.url,
            "server_where": source.where,
            "expected": 0,
            "written": 0,
            "downloaded_utc": timestamp_utc,
        }

    # Ceiling division computes page count for progress logging.
    total_pages = -(-len(oids) // CHUNK_SIZE)
    pages: list[Path] = []
    for idx, batch in enumerate(iter_batches(oids, CHUNK_SIZE)):
        page_file = page_dir / f"page_{idx:04d}.json"
        if not page_file.exists():
            # POST avoids URL length limits when passing 1,000 comma-separated objectIds.
            data = post_json(
                source.query_url,
                {
                    "objectIds": ",".join(map(str, batch)),
                    "outFields": "*",
                    "outSR": OUT_SR,
                    "returnGeometry": "true",
                },
            )
            page_file.write_text(json.dumps(data), encoding="utf-8")
        pages.append(page_file)
        if idx % 10 == 0:
            print(f"    page {idx + 1}/{total_pages}", flush=True)

    raw_gpkg = Q.PATHS.raw_gpkg
    # Merge pages into one GeoPackage layer (OGR ESRIJSON driver keeps date types).
    for idx, page_file in enumerate(pages):
        access_mode = "append" if idx > 0 else ("update" if raw_gpkg.exists() else None)
        gdal.VectorTranslate(
            str(raw_gpkg),
            str(page_file),
            options=gdal.VectorTranslateOptions(
                format="GPKG",
                layerName=source.name,
                accessMode=access_mode,
                dstSRS=f"EPSG:{OUT_SR}",
                layerCreationOptions=["SPATIAL_INDEX=YES"],
            ),
        )

    with Q.ogr_dataset(raw_gpkg) as ds:
        written = ds.GetLayerByName(source.name).GetFeatureCount()
    print(f"[{source.name}] written {written:,} features to {raw_gpkg}", flush=True)
    return {
        "layer": source.name,
        "url": source.url,
        "server_where": source.where,
        "expected": len(oids),
        "written": written,
        "downloaded_utc": timestamp_utc,
    }


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    use_cache = "--use-cache" in args
    selected = [arg for arg in args if arg != "--use-cache"] or list(SOURCES)

    Q.PATHS.raw_dir.mkdir(parents=True, exist_ok=True)
    log_entries: list[dict[str, Any]] = []
    for name in selected:
        if name not in SOURCES:
            raise ValueError(f"Unknown layer {name!r}; expected one of {list(SOURCES)}")
        if name in existing_layers(Q.PATHS.raw_gpkg):
            with Q.ogr_dataset(Q.PATHS.raw_gpkg, update=True) as ds:
                ds.DeleteLayer(name)
        log_entries.append(download_layer(SOURCES[name], use_cache=use_cache))

    # Upsert download metadata by layer name so partial re-runs don't create duplicate history rows.
    log_path = Q.PATHS.raw_dir / "download_log.json"
    prior: dict[str, dict[str, Any]] = {}
    if log_path.exists():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                prior[row["layer"]] = row
    for row in log_entries:
        prior[row["layer"]] = row
    log_path.write_text(
        "\n".join(json.dumps(row) for row in prior.values()) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
