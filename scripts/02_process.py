"""
Step 2 - Geoprocessing (QGIS Processing, headless).

Inputs : data/raw/raw_downloads.gpkg  (from 01_download.py)
Outputs: data/output/CS12_Roadway_Enrichment.gpkg  (local "geodatabase")
         data/output/shapefiles/*.shp              (shapefile copies)
         docs/geoprocessing_history.json            (every processing.run call)

Run with:  X:\\QGIS\\bin\\python-qgis.bat 02_process.py
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qgis_env as Q  # noqa: E402

STR, INT, DATE, DT = 10, 2, 14, 16  # QMetaType ids: QString, Int, QDate, QDateTime
TMP = "TEMPORARY_OUTPUT"
SB_FIELDS = ["SUBBLOCKKEY", "SUBBLOCKID", "ROUTENAME", "ROADTYPE"]
SHAPEFILE_LAYERS = (
    "roadway_subblock_enriched",
    "roadway_subblock_permits_and_sr",
    "permits_filtered_snapped",
    "permits_filtered_original",
    "cityworks_sr_filtered",
    "permit_snap_lines",
)


@dataclass(frozen=True, slots=True)
class ProcessConfig:
    """Parameters and QGIS filter expressions (documented in docs/APPROACH.md)."""

    # Tolerances chosen from scripts/diag_snap_distance.py:
    #  - permits: 9,934 / 10,008 are <= 5 m from a street/service/ramp subblock and none
    #    fall between 5 and 15 m, so 10 m is a clean break. Alley/driveway/walkway permits
    #    snap to their nearest subblock of any type instead.
    #  - SRs are address-geocoded (p90 = 21.6 m), so they are assigned within 50 m.
    snap_tol_m: float = 10.0
    sr_tol_m: float = 50.0
    date_cutoff: str = "2025-10-01 00:00:00"

    @property
    def permit_filter(self) -> str:
        return (
            f"\"ExpirationDate\" >= to_datetime('{self.date_cutoff}') "
            "AND \"RenewalDescription\" = 'Renewal' "
            "AND \"StatusDescription\" = 'Issued' "
            "AND (\"IsExcavation\" = 1 OR \"IsPaving\" = 1)"
        )

    @property
    def subblock_filter(self) -> str:
        # ROADTYPE coded-value domain: 1 Street, 2 Service Road, 3 Ramp (4 Alley, 5 Driveway, ...)
        return "\"ROADTYPE\" IN ('1', '2', '3')"

    @property
    def sr_filter(self) -> str:
        # Provided Cityworks definition query, translated to QGIS expression syntax
        return (
            "\"STATUS\" NOT IN ('CLOSED', 'CANCEL', 'COMPLETE') "
            "AND \"DESCRIPTION\" IN ('ROADWAY REPAIR', 'POTHOLES', 'STREET REPAVING', "
            "'STREET REPAIR', 'STREET PAVING SCHEDU') "
            f"AND \"INITIATEDDATE\" >= to_datetime('{self.date_cutoff}')"
        )


def src(layer: str) -> str:
    return f"{Q.RAW_GPKG}|layername={layer}"


def dst(layer: str) -> str:
    return f"ogr:dbname='{Q.OUT_GPKG}' table=\"{layer}\" (geom)"


def dst_tab(layer: str) -> str:
    return f"ogr:dbname='{Q.OUT_GPKG}' table=\"{layer}\""


def aggregate_by_subblock(
    input_layer: Any,
    key: str,
    count_name: str,
    date_field: str,
    date_name: str,
    step: str,
    out_name: str,
) -> Any:
    """Aggregate point features by subblock key and drop geometry to an output table."""
    agg_layer = Q.run(
        step,
        "native:aggregate",
        {
            "INPUT": input_layer,
            "GROUP_BY": f"\"{key}\"",
            "AGGREGATES": [
                {
                    "aggregate": "first_value",
                    "delimiter": ",",
                    "input": f"\"{key}\"",
                    "length": 255,
                    "name": "SUBBLOCKKEY",
                    "precision": 0,
                    "type": STR,
                },
                {
                    "aggregate": "count",
                    "delimiter": ",",
                    "input": "\"OBJECTID\"",
                    "length": 0,
                    "name": count_name,
                    "precision": 0,
                    "type": INT,
                },
                {
                    "aggregate": "maximum",
                    "delimiter": ",",
                    "input": f"\"{date_field}\"",
                    "length": 0,
                    "name": date_name,
                    "precision": 0,
                    "type": DT,
                },
            ],
            "OUTPUT": TMP,
        },
    )["OUTPUT"]
    return Q.run(
        step.split(" ", 1)[0] + "b Drop geometry -> attribute table",
        "native:dropgeometries",
        {"INPUT": agg_layer, "OUTPUT": dst_tab(out_name)},
    )["OUTPUT"]


def build_enriched_field_mapping(layer: Any) -> list[dict[str, Any]]:
    """Build field mapping that coalesces null counts to 0 and adds flag attributes."""
    mapping = [
        {
            "name": field.name(),
            "type": field.type(),
            "sub_type": field.subType(),
            "type_name": field.typeName(),
            "length": field.length(),
            "precision": field.precision(),
            "expression": (
                f"coalesce(\"{field.name()}\", 0)"
                if field.name() in ("PRMT_CNT", "SR_CNT")
                else f"\"{field.name()}\""
            ),
        }
        for field in layer.fields()
    ]
    mapping.extend(
        [
            {
                "name": "HAS_PRMT",
                "type": INT,
                "length": 0,
                "precision": 0,
                "expression": "if(coalesce(\"PRMT_CNT\",0) > 0, 1, 0)",
            },
            {
                "name": "HAS_SR",
                "type": INT,
                "length": 0,
                "precision": 0,
                "expression": "if(coalesce(\"SR_CNT\",0) > 0, 1, 0)",
            },
            {
                "name": "BOTH_FLAG",
                "type": INT,
                "length": 0,
                "precision": 0,
                "expression": "if(coalesce(\"PRMT_CNT\",0) > 0 AND coalesce(\"SR_CNT\",0) > 0, 1, 0)",
            },
            {
                "name": "FLAG_CAT",
                "type": STR,
                "length": 20,
                "precision": 0,
                "expression": (
                    "CASE WHEN coalesce(\"PRMT_CNT\",0) > 0 AND coalesce(\"SR_CNT\",0) > 0 THEN 'Permits + SRs' "
                    "WHEN coalesce(\"PRMT_CNT\",0) > 0 THEN 'Permits only' "
                    "WHEN coalesce(\"SR_CNT\",0) > 0 THEN 'SRs only' ELSE 'Neither' END"
                ),
            },
        ]
    )
    return mapping


def export_shapefile(index: int, name: str) -> None:
    """Export one GeoPackage layer to ESRI Shapefile, converting QDateTime -> QDate."""
    from qgis.core import QgsVectorLayer

    src_lyr = QgsVectorLayer(f"{Q.OUT_GPKG}|layername={name}", name, "ogr")
    # Shapefiles (DBF) have no datetime type; convert QDateTime to true DBF Date fields.
    field_map = [
        (
            {
                "name": field.name(),
                "type": DATE,
                "length": 0,
                "precision": 0,
                "expression": f"to_date(\"{field.name()}\")",
            }
            if field.type() == DT
            else {
                "name": field.name(),
                "type": field.type(),
                "sub_type": field.subType(),
                "type_name": field.typeName(),
                "length": field.length(),
                "precision": field.precision(),
                "expression": f"\"{field.name()}\"",
            }
        )
        for field in src_lyr.fields()
        if field.name().lower() != "fid"
    ]
    shp_in = Q.run(
        f"{27 + index}a Shapefile prep (datetime -> date): {name}",
        "native:refactorfields",
        {"INPUT": src_lyr, "FIELDS_MAPPING": field_map, "OUTPUT": TMP},
    )["OUTPUT"]
    Q.run(
        f"{27 + index}b Export shapefile: {name}",
        "native:savefeatures",
        {
            "INPUT": shp_in,
            "OUTPUT": str(Q.PATHS.shp_dir / f"{name}.shp"),
            "LAYER_NAME": "",
            "DATASOURCE_OPTIONS": "",
            "LAYER_OPTIONS": "ENCODING=UTF-8;RESIZE=YES",
        },
    )


def main() -> None:
    cfg = ProcessConfig()
    if not Q.PATHS.raw_gpkg.exists():
        raise FileNotFoundError(
            f"Missing raw GeoPackage: {Q.PATHS.raw_gpkg}. Run scripts/01_download.py first."
        )
    if Q.PATHS.out_gpkg.exists():
        Q.PATHS.out_gpkg.unlink()
    Q.PATHS.out_gpkg.parent.mkdir(parents=True, exist_ok=True)

    with Q.qgis_session():
        from qgis.core import QgsVectorLayer

        # 1. Filters
        permits_f = Q.run(
            "01 Filter permits",
            "native:extractbyexpression",
            {"INPUT": src("permits_raw"), "EXPRESSION": cfg.permit_filter, "OUTPUT": TMP},
            "Renewal + Issued + Excavation/Paving + ExpirationDate >= 2025-10-01",
        )["OUTPUT"]

        subblock_f = Q.run(
            "02 Filter roadway subblocks",
            "native:extractbyexpression",
            {"INPUT": src("roadway_subblock_raw"), "EXPRESSION": cfg.subblock_filter, "OUTPUT": TMP},
            "ROADTYPE Street(1) / Service Road(2) / Ramp(3)",
        )["OUTPUT"]

        sr_f = Q.run(
            "03 Filter Cityworks service requests",
            "native:extractbyexpression",
            {"INPUT": src("cityworks_sr_raw"), "EXPRESSION": cfg.sr_filter, "OUTPUT": TMP},
            "Provided definition query (open/pending/inspection, roadway descriptions, >= 2025-10-01)",
        )["OUTPUT"]

        Q.run("03b Spatial index on subblocks", "native:createspatialindex", {"INPUT": subblock_f})

        # 2. Snap permits to the nearest filtered subblock centerline.
        # Join-by-nearest returns both the closest point (nearest_x/y) and the subblock key,
        # keeping geometric snapping and block assignment strictly consistent.
        j1 = Q.run(
            "04 Nearest street/service/ramp subblock for each permit",
            "native:joinbynearest",
            {
                "INPUT": permits_f,
                "INPUT_2": subblock_f,
                "FIELDS_TO_COPY": SB_FIELDS,
                "DISCARD_NONMATCHING": True,
                "PREFIX": "SB_",
                "NEIGHBORS": 1,
                "MAX_DISTANCE": cfg.snap_tol_m,
                "OUTPUT": TMP,
                "NON_MATCHING": TMP,
            },
            f"k=1 within {cfg.snap_tol_m} m of the filtered roadway",
        )

        j2 = Q.run(
            "05 Fallback: nearest subblock of ANY road type (alley/driveway/walkway permits)",
            "native:joinbynearest",
            {
                "INPUT": j1["NON_MATCHING"],
                "INPUT_2": src("roadway_subblock_raw"),
                "FIELDS_TO_COPY": SB_FIELDS,
                "DISCARD_NONMATCHING": False,
                "PREFIX": "SB_",
                "NEIGHBORS": 1,
                "MAX_DISTANCE": cfg.snap_tol_m,
                "OUTPUT": TMP,
            },
            "these are snapped but NOT counted on the filtered blocks",
        )

        # Merge primary street/service/ramp matches with alley/driveway fallbacks.
        p_near = Q.run(
            "06 Merge snap results",
            "native:mergevectorlayers",
            {"LAYERS": [j1["OUTPUT"], j2["OUTPUT"]], "CRS": "EPSG:26985", "OUTPUT": TMP},
        )["OUTPUT"]

        # Nearest-join can emit multiple rows on exact distance ties at intersections; keep one per permit.
        p_near = Q.run(
            "07 Drop nearest-join ties (permits)",
            "native:removeduplicatesbyattribute",
            {"INPUT": p_near, "FIELDS": ["OBJECTID"], "OUTPUT": TMP},
        )["OUTPUT"]

        p_near = Q.run(
            "08 Snap distance (permits)",
            "native:fieldcalculator",
            {
                "INPUT": p_near,
                "FIELD_NAME": "SNAP_DIST",
                "FIELD_TYPE": 0,
                "FIELD_LENGTH": 12,
                "FIELD_PRECISION": 3,
                "FORMULA": "round(\"distance\", 3)",
                "OUTPUT": TMP,
            },
        )["OUTPUT"]
        p_near = Q.run(
            "09 Snap status (permits)",
            "native:fieldcalculator",
            {
                "INPUT": p_near,
                "FIELD_NAME": "SNAP_STAT",
                "FIELD_TYPE": 2,
                "FIELD_LENGTH": 60,
                "FIELD_PRECISION": 0,
                "FORMULA": (
                    "CASE WHEN \"nearest_x\" IS NULL THEN 'NOT SNAPPED' "
                    "WHEN \"SB_ROADTYPE\" IN ('1','2','3') THEN 'SNAPPED - street/service lane/ramp' "
                    "ELSE 'SNAPPED - alley/driveway/other (not counted)' END"
                ),
                "OUTPUT": TMP,
            },
        )["OUTPUT"]
        p_near = Q.run(
            "10 COUNTED flag (permit is on a filtered subblock)",
            "native:fieldcalculator",
            {
                "INPUT": p_near,
                "FIELD_NAME": "COUNTED",
                "FIELD_TYPE": 1,
                "FIELD_LENGTH": 1,
                "FIELD_PRECISION": 0,
                "FORMULA": "if(\"SB_ROADTYPE\" IN ('1','2','3'), 1, 0)",
                "OUTPUT": TMP,
            },
        )["OUTPUT"]

        # Build QA displacement lines first (original -> snapped), then move permit points to nearest_x/y.
        Q.run(
            "11 QA lines: original -> snapped location",
            "native:geometrybyexpression",
            {
                "INPUT": p_near,
                "OUTPUT_GEOMETRY": 1,
                "WITH_Z": False,
                "WITH_M": False,
                "EXPRESSION": "if(\"nearest_x\" IS NULL, NULL, make_line($geometry, make_point(\"nearest_x\", \"nearest_y\")))",
                "OUTPUT": dst("permit_snap_lines"),
            },
        )

        permits_snapped = Q.run(
            "12 Move permits onto the roadway (snapped geometry)",
            "native:geometrybyexpression",
            {
                "INPUT": p_near,
                "OUTPUT_GEOMETRY": 2,
                "WITH_Z": False,
                "WITH_M": False,
                "EXPRESSION": "if(\"nearest_x\" IS NULL, $geometry, make_point(\"nearest_x\", \"nearest_y\"))",
                "OUTPUT": TMP,
            },
        )["OUTPUT"]

        permits_snapped = Q.run(
            "13 Tidy helper fields (permits)",
            "native:deletecolumn",
            {
                "INPUT": permits_snapped,
                "COLUMN": ["n", "distance", "feature_x", "feature_y", "nearest_x", "nearest_y", "layer", "path"],
                "OUTPUT": dst("permits_filtered_snapped"),
            },
        )["OUTPUT"]

        Q.run(
            "14 Save filtered permits (original location)",
            "native:savefeatures",
            {
                "INPUT": permits_f,
                "OUTPUT": Q.OUT_GPKG,
                "LAYER_NAME": "permits_filtered_original",
                "ACTION_ON_EXISTING_FILE": 1,
            },
        )

        # 3. Assign each service request to its nearest filtered subblock
        s_near = Q.run(
            "15 Nearest subblock for each service request",
            "native:joinbynearest",
            {
                "INPUT": sr_f,
                "INPUT_2": subblock_f,
                "FIELDS_TO_COPY": SB_FIELDS,
                "DISCARD_NONMATCHING": False,
                "PREFIX": "SB_",
                "NEIGHBORS": 1,
                "MAX_DISTANCE": cfg.sr_tol_m,
                "OUTPUT": TMP,
            },
            f"k=1 within {cfg.sr_tol_m} m",
        )["OUTPUT"]
        s_near = Q.run(
            "16 Drop nearest-join ties (SRs)",
            "native:removeduplicatesbyattribute",
            {"INPUT": s_near, "FIELDS": ["OBJECTID"], "OUTPUT": TMP},
        )["OUTPUT"]
        s_near = Q.run(
            "17 Distance to subblock (SRs)",
            "native:fieldcalculator",
            {
                "INPUT": s_near,
                "FIELD_NAME": "SB_DIST",
                "FIELD_TYPE": 0,
                "FIELD_LENGTH": 12,
                "FIELD_PRECISION": 3,
                "FORMULA": "round(\"distance\", 3)",
                "OUTPUT": TMP,
            },
        )["OUTPUT"]
        Q.run(
            "18 Save filtered SRs with subblock assignment",
            "native:deletecolumn",
            {
                "INPUT": s_near,
                "COLUMN": ["n", "distance", "feature_x", "feature_y", "nearest_x", "nearest_y"],
                "OUTPUT": dst("cityworks_sr_filtered"),
            },
        )

        # 4. Summaries per subblock (counts and latest dates for counted permits and assigned SRs)
        p_ok = Q.run(
            "19 Permits counted on a filtered subblock (COUNTED = 1)",
            "native:extractbyexpression",
            {"INPUT": permits_snapped, "EXPRESSION": "\"COUNTED\" = 1", "OUTPUT": TMP},
        )["OUTPUT"]
        p_sum = aggregate_by_subblock(
            p_ok,
            "SB_SUBBLOCKKEY",
            "PRMT_CNT",
            "ExpirationDate",
            "PRMT_MAXEX",
            "20 Permit count + max ExpirationDate per subblock",
            "summary_permits_by_subblock",
        )

        s_ok = Q.run(
            "21 SRs assigned to a subblock",
            "native:extractbyexpression",
            {"INPUT": f"{Q.OUT_GPKG}|layername=cityworks_sr_filtered", "EXPRESSION": "\"SB_SUBBLOCKKEY\" IS NOT NULL", "OUTPUT": TMP},
        )["OUTPUT"]
        s_sum = aggregate_by_subblock(
            s_ok,
            "SB_SUBBLOCKKEY",
            "SR_CNT",
            "INITIATEDDATE",
            "SR_MAXINIT",
            "22 SR count + max INITIATEDDATE per subblock",
            "summary_sr_by_subblock",
        )

        # 5. Enrich the subblocks: left-join permit and SR summaries, coalesce nulls, and add flag fields.
        e1 = Q.run(
            "23 Join permit summary to subblocks",
            "native:joinattributestable",
            {
                "INPUT": subblock_f,
                "FIELD": "SUBBLOCKKEY",
                "INPUT_2": p_sum,
                "FIELD_2": "SUBBLOCKKEY",
                "FIELDS_TO_COPY": ["PRMT_CNT", "PRMT_MAXEX"],
                "METHOD": 1,
                "DISCARD_NONMATCHING": False,
                "PREFIX": "",
                "OUTPUT": TMP,
            },
        )["OUTPUT"]
        e2 = Q.run(
            "24 Join SR summary to subblocks",
            "native:joinattributestable",
            {
                "INPUT": e1,
                "FIELD": "SUBBLOCKKEY",
                "INPUT_2": s_sum,
                "FIELD_2": "SUBBLOCKKEY",
                "FIELDS_TO_COPY": ["SR_CNT", "SR_MAXINIT"],
                "METHOD": 1,
                "DISCARD_NONMATCHING": False,
                "PREFIX": "",
                "OUTPUT": TMP,
            },
        )["OUTPUT"]

        lyr = e2 if isinstance(e2, QgsVectorLayer) else QgsVectorLayer(e2)
        mapping = build_enriched_field_mapping(lyr)
        Q.run(
            "25 Fill zero counts + flag fields",
            "native:refactorfields",
            {"INPUT": e2, "FIELDS_MAPPING": mapping, "OUTPUT": dst("roadway_subblock_enriched")},
            "PRMT_CNT/SR_CNT nulls -> 0; HAS_PRMT, HAS_SR, BOTH_FLAG (1 = permits AND SRs), FLAG_CAT",
        )

        Q.run(
            "26 Subblocks with BOTH permits and SRs",
            "native:extractbyexpression",
            {
                "INPUT": f"{Q.OUT_GPKG}|layername=roadway_subblock_enriched",
                "EXPRESSION": "\"BOTH_FLAG\" = 1",
                "OUTPUT": dst("roadway_subblock_permits_and_sr"),
            },
        )

        # 6. Shapefile copies (for manual use; field names are cut to 10 characters)
        if Q.PATHS.shp_dir.is_dir():
            shutil.rmtree(Q.PATHS.shp_dir)
        Q.PATHS.shp_dir.mkdir(parents=True, exist_ok=True)
        for index, name in enumerate(SHAPEFILE_LAYERS):
            export_shapefile(index, name)

        Q.save_history()
        print("\nHistory written to", Q.HISTORY_JSON)


if __name__ == "__main__":
    main()
