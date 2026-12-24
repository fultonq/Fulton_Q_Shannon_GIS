"""Step 3 - Validate outputs, enforce invariants, and write docs/validation_summary.txt."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
import sys
from typing import Any

from osgeo import ogr

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qgis_env as Q  # noqa: E402

ogr.UseExceptions()

EXPECTED_SHAPEFILES = (
    "roadway_subblock_enriched",
    "roadway_subblock_permits_and_sr",
    "permits_filtered_snapped",
    "permits_filtered_original",
    "cityworks_sr_filtered",
    "permit_snap_lines",
)
ENRICHMENT_FIELDS = {
    "SUBBLOCKKEY",
    "PRMT_CNT",
    "PRMT_MAXEX",
    "SR_CNT",
    "SR_MAXINIT",
    "HAS_PRMT",
    "HAS_SR",
    "BOTH_FLAG",
    "FLAG_CAT",
}


@dataclass(frozen=True, slots=True)
class ValidationCheck:
    """Single automated assertion result."""

    name: str
    passed: bool
    detail: str


@dataclass(slots=True)
class ValidationReport:
    """Collects formatted report lines and pass/fail invariant checks."""

    lines: list[str] = field(default_factory=list)
    checks: list[ValidationCheck] = field(default_factory=list)

    @property
    def failed_checks(self) -> list[ValidationCheck]:
        return [chk for chk in self.checks if not chk.passed]

    @property
    def passed(self) -> bool:
        return not self.failed_checks

    def log(self, *parts: Any) -> None:
        line = " ".join(str(part) for part in parts)
        print(line)
        self.lines.append(line)

    def assert_check(self, name: str, condition: bool, detail: str) -> None:
        self.checks.append(ValidationCheck(name=name, passed=bool(condition), detail=detail))


def make_sql_runner(ds: Any) -> Callable[[str], list[list[Any]]]:
    """Return a closure that executes SQL against `ds` and releases result sets."""

    def run_sql(sql: str) -> list[list[Any]]:
        # OGR ExecuteSQL allocates a result layer that must be explicitly released via ReleaseResultSet.
        res = ds.ExecuteSQL(sql)
        try:
            return [[feat.GetField(i) for i in range(feat.GetFieldCount())] for feat in res]
        finally:
            ds.ReleaseResultSet(res)

    return run_sql


def iter_geometry_defects(ds: Any) -> Iterator[tuple[str, int, int]]:
    """Yield `(layer_name, null_geom_count, invalid_geom_count)` for defective layers."""
    for i in range(ds.GetLayerCount()):
        layer = ds.GetLayer(i)
        # Skip non-spatial attribute/metadata tables (summary_*, layer_styles, geoprocessing_history).
        if layer.GetGeomType() == ogr.wkbNone:
            continue
        layer.ResetReading()
        null_g = 0
        bad_g = 0
        for feat in layer:
            geom = feat.GetGeometryRef()
            if geom is None:
                null_g += 1
            elif not geom.IsValid():
                bad_g += 1
        if null_g or bad_g:
            yield (layer.GetName(), null_g, bad_g)


def validate_shapefile_parity(gpkg_counts: dict[str, int]) -> list[tuple[str, str]]:
    """Check that all expected shapefiles exist and match GeoPackage feature counts."""
    mismatches: list[tuple[str, str]] = []
    for name in EXPECTED_SHAPEFILES:
        shp_path = Q.PATHS.shp_dir / f"{name}.shp"
        if not shp_path.exists():
            mismatches.append((name, "missing"))
            continue
        with Q.ogr_dataset(shp_path) as s_ds:
            shp_cnt = s_ds.GetLayer(0).GetFeatureCount()
        if shp_cnt != gpkg_counts.get(name):
            mismatches.append((name, f"shp={shp_cnt} != gpkg={gpkg_counts.get(name)}"))
    return mismatches


def main() -> None:
    gpkg_path = Q.PATHS.out_gpkg
    if not gpkg_path.exists():
        raise FileNotFoundError(f"Missing output GeoPackage: {gpkg_path}")

    report = ValidationReport()
    # Use a repo-relative POSIX path so docs/validation_summary.txt stays machine-independent.
    rel_gpkg = gpkg_path.relative_to(Q.PATHS.root).as_posix()
    report.log("== Layers in", rel_gpkg)

    with Q.ogr_dataset(gpkg_path) as ds:
        query = make_sql_runner(ds)

        # Inventory all layers and record feature counts for shapefile parity checks.
        gpkg_counts: dict[str, int] = {}
        for i in range(ds.GetLayerCount()):
            layer = ds.GetLayer(i)
            name = layer.GetName()
            cnt = layer.GetFeatureCount()
            gpkg_counts[name] = cnt
            report.log(f"  {name:35s} {cnt:>7,}  {ogr.GeometryTypeToName(layer.GetGeomType())}")

        # Verify no spatial layer contains NULL or topologically invalid geometries.
        geom_defects = list(iter_geometry_defects(ds))
        report.assert_check("geometry_validity", not geom_defects, f"Geometry defects found: {geom_defects}")

        defn = ds.GetLayerByName("roadway_subblock_enriched").GetLayerDefn()
        enrichment_schema = [
            (defn.GetFieldDefn(j).GetName(), defn.GetFieldDefn(j).GetTypeName())
            for j in range(defn.GetFieldCount())
            if defn.GetFieldDefn(j).GetName() in ENRICHMENT_FIELDS
        ]
        report.log("== Enrichment fields:", enrichment_schema)
        report.log("== Subblocks by ROADTYPE:", query("SELECT ROADTYPE, count(*) FROM roadway_subblock_enriched GROUP BY 1"))
        report.log("== FLAG_CAT:", query("SELECT FLAG_CAT, count(*), sum(PRMT_CNT), sum(SR_CNT) FROM roadway_subblock_enriched GROUP BY 1 ORDER BY 2"))
        report.log(
            "== Totals (blocks w/ permits, permits counted, blocks w/ SR, SRs counted, both):",
            query("SELECT sum(HAS_PRMT), sum(PRMT_CNT), sum(HAS_SR), sum(SR_CNT), sum(BOTH_FLAG) FROM roadway_subblock_enriched"),
        )
        report.log(
            "== Max dates overall:",
            query("SELECT max(PRMT_MAXEX), min(PRMT_MAXEX), max(SR_MAXINIT), min(SR_MAXINIT) FROM roadway_subblock_enriched"),
        )
        report.log(
            "== Permit snap status:",
            query("SELECT SNAP_STAT, COUNTED, count(*), round(avg(SNAP_DIST),3), round(max(SNAP_DIST),3) FROM permits_filtered_snapped GROUP BY 1,2"),
        )

        # Reconcile sum of block-level permit/SR counts against counted point features.
        prmt_chk = query(
            "SELECT (SELECT sum(PRMT_CNT) FROM roadway_subblock_enriched), "
            "(SELECT count(*) FROM permits_filtered_snapped WHERE COUNTED=1)"
        )
        report.log("== Permit counted check (sum PRMT_CNT == COUNTED permits):", prmt_chk)
        report.assert_check("permit_reconciliation", prmt_chk[0][0] == prmt_chk[0][1], f"Permit count mismatch: {prmt_chk}")

        report.log(
            "== SR status:",
            query("SELECT STATUS, DESCRIPTION, count(*), sum(SB_SUBBLOCKKEY IS NULL) AS unassigned FROM cityworks_sr_filtered GROUP BY 1,2"),
        )
        sr_chk = query(
            "SELECT (SELECT sum(SR_CNT) FROM roadway_subblock_enriched), "
            "(SELECT count(*) FROM cityworks_sr_filtered WHERE SB_SUBBLOCKKEY IS NOT NULL)"
        )
        report.log("== SR counted check:", sr_chk)
        report.assert_check("sr_reconciliation", sr_chk[0][0] == sr_chk[0][1], f"SR count mismatch: {sr_chk}")

        # Ensure tie-breaking in nearest-join did not leave duplicate permits.
        dups = query("SELECT count(*) - count(DISTINCT OBJECTID) FROM permits_filtered_snapped")
        report.log("== Duplicate permits in snapped layer:", dups)
        report.assert_check("no_duplicate_permits", dups[0][0] == 0, f"Duplicate permits found: {dups[0][0]}")

        # Spatial check: every counted permit must sit within 1 cm of its assigned subblock centerline.
        snapped_chk = query(
            "SELECT count(*), coalesce(sum(ST_Distance(p.geom, s.geom) < 0.01), 0) "
            "FROM permits_filtered_snapped p JOIN roadway_subblock_enriched s ON s.SUBBLOCKKEY = p.SB_SUBBLOCKKEY "
            "WHERE p.COUNTED = 1"
        )
        report.log("== Snapped permits lying on their street/svc/ramp subblock (n, within 1 cm):", snapped_chk)
        report.assert_check(
            "snapped_geometry_alignment",
            snapped_chk[0][0] == prmt_chk[0][1] and snapped_chk[0][0] == snapped_chk[0][1],
            f"Snapped geometry check failed: {snapped_chk}",
        )

        shp_mismatches = validate_shapefile_parity(gpkg_counts)
        report.log("== Shapefile parity check:", "OK (all 6 match GPKG)" if not shp_mismatches else shp_mismatches)
        report.assert_check("shapefile_parity", not shp_mismatches, f"Shapefile parity failed: {shp_mismatches}")

        report.log("== Top 10 blocks with permits AND SRs:")
        for row in query(
            "SELECT SUBBLOCKKEY, ROUTENAME, FROMSTREET, TOSTREET, PRMT_CNT, PRMT_MAXEX, SR_CNT, SR_MAXINIT "
            "FROM roadway_subblock_enriched WHERE BOTH_FLAG=1 ORDER BY PRMT_CNT + SR_CNT DESC LIMIT 10"
        ):
            report.log("   ", row)

    (Q.PATHS.docs_dir / "validation_summary.txt").write_text("\n".join(report.lines) + "\n", encoding="utf-8")

    if not report.passed:
        print("\nVALIDATION FAILED:", file=sys.stderr)
        for chk in report.failed_checks:
            print(f"  - [{chk.name}] {chk.detail}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
