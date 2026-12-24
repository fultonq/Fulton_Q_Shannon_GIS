"""Interactive Streamlit dashboard explaining and exploring the DDOT Roadway Enrichment GIS project."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import math
from pathlib import Path
import sqlite3
import struct
from typing import Any

import pandas as pd
import pydeck as pdk
import streamlit as st

ROOT = Path(__file__).resolve().parent
GPKG_PATH = ROOT / "data" / "output" / "CS12_Roadway_Enrichment.gpkg"
DOCS_DIR = ROOT / "docs"

# EPSG:26985 (NAD83 / Maryland State Plane, metres) Transverse Mercator parameters
_A = 6378137.0
_F = 1.0 / 298.257222101
_E2 = 2.0 * _F - _F * _F
_EP2 = _E2 / (1.0 - _E2)
_K0 = 0.9999
_LON0 = math.radians(-77.0)
_LAT0 = math.radians(37.0 + 40.0 / 60.0)
_FE = 400000.0
_FN = 0.0


def _meridional_arc(lat: float) -> float:
    e4 = _E2 * _E2
    e6 = e4 * _E2
    return _A * (
        (1.0 - _E2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0) * lat
        - (3.0 * _E2 / 8.0 + 3.0 * e4 / 32.0 + 45.0 * e6 / 1024.0) * math.sin(2.0 * lat)
        + (15.0 * e4 / 256.0 + 45.0 * e6 / 1024.0) * math.sin(4.0 * lat)
        - (35.0 * e6 / 3072.0) * math.sin(6.0 * lat)
    )


_M0 = _meridional_arc(_LAT0)
_E1 = (1.0 - math.sqrt(1.0 - _E2)) / (1.0 + math.sqrt(1.0 - _E2))


def epsg26985_to_wgs84(x: float, y: float) -> list[float]:
    """Convert EPSG:26985 (x, y metres) to [lon, lat] in WGS84 degrees."""
    m = _M0 + (y - _FN) / _K0
    mu = m / (_A * (1.0 - _E2 / 4.0 - 3.0 * _E2 * _E2 / 64.0 - 5.0 * (_E2 ** 3) / 256.0))
    phi1 = (
        mu
        + (3.0 * _E1 / 2.0 - 27.0 * (_E1 ** 3) / 32.0) * math.sin(2.0 * mu)
        + (21.0 * (_E1 ** 2) / 16.0 - 55.0 * (_E1 ** 4) / 32.0) * math.sin(4.0 * mu)
        + (151.0 * (_E1 ** 3) / 96.0) * math.sin(6.0 * mu)
    )
    sin_p = math.sin(phi1)
    cos_p = math.cos(phi1)
    tan_p = math.tan(phi1)
    n1 = _A / math.sqrt(1.0 - _E2 * sin_p * sin_p)
    t1 = tan_p * tan_p
    c1 = _EP2 * cos_p * cos_p
    r1 = _A * (1.0 - _E2) / ((1.0 - _E2 * sin_p * sin_p) ** 1.5)
    d = (x - _FE) / (n1 * _K0)
    d2, d3, d4, d5, d6 = d * d, d ** 3, d ** 4, d ** 5, d ** 6

    lat = phi1 - (n1 * tan_p / r1) * (
        d2 / 2.0
        - (5.0 + 3.0 * t1 + 10.0 * c1 - 4.0 * c1 * c1 - 9.0 * _EP2) * d4 / 24.0
        + (61.0 + 90.0 * t1 + 298.0 * c1 + 45.0 * t1 * t1 - 252.0 * _EP2 - 3.0 * c1 * c1) * d6 / 720.0
    )
    lon = _LON0 + (
        d
        - (1.0 + 2.0 * t1 + c1) * d3 / 6.0
        + (5.0 - 2.0 * c1 + 28.0 * t1 - 3.0 * c1 * c1 + 8.0 * _EP2 + 24.0 * t1 * t1) * d5 / 120.0
    ) / cos_p
    return [math.degrees(lon), math.degrees(lat)]


def _read_wkb_linestrings(wkb: bytes, offset: int) -> Iterator[list[list[float]]]:
    """Decode WKB LineString or MultiLineString starting at `offset` into WGS84 paths."""
    endian = "<" if wkb[offset] == 1 else ">"
    geom_type = struct.unpack_from(f"{endian}I", wkb, offset + 1)[0]
    base_type = geom_type & 0xFF
    pos = offset + 5

    if base_type == 2:  # LineString
        n_pts = struct.unpack_from(f"{endian}I", wkb, pos)[0]
        pos += 4
        pts = struct.unpack_from(f"{endian}{2 * n_pts}d", wkb, pos)
        yield [epsg26985_to_wgs84(pts[i], pts[i + 1]) for i in range(0, 2 * n_pts, 2)]
    elif base_type == 5:  # MultiLineString
        n_parts = struct.unpack_from(f"{endian}I", wkb, pos)[0]
        pos += 4
        for _ in range(n_parts):
            p_endian = "<" if wkb[pos] == 1 else ">"
            pos += 5
            n_pts = struct.unpack_from(f"{p_endian}I", wkb, pos)[0]
            pos += 4
            pts = struct.unpack_from(f"{p_endian}{2 * n_pts}d", wkb, pos)
            pos += 16 * n_pts
            yield [epsg26985_to_wgs84(pts[i], pts[i + 1]) for i in range(0, 2 * n_pts, 2)]


def decode_gpkg_paths(blob: bytes | None) -> list[list[list[float]]]:
    """Strip the GeoPackage GPB header and decode line paths to WGS84."""
    if not blob or len(blob) < 8 or blob[:2] != b"GP":
        return []
    flags = blob[3]
    env_ind = (flags >> 1) & 0x07
    env_sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    wkb_offset = 8 + env_sizes.get(env_ind, 0)
    return list(_read_wkb_linestrings(blob, wkb_offset))


@dataclass(frozen=True, slots=True)
class CategoryStyle:
    """Visual styling metadata for FLAG_CAT categories."""

    label: str
    rgba: tuple[int, int, int, int]
    width: int


CATEGORY_STYLES: dict[str, CategoryStyle] = {
    "Permits + SRs": CategoryStyle("Permits + SRs", (215, 25, 28, 235), 6),
    "Permits only": CategoryStyle("Permits only", (44, 123, 182, 190), 3),
    "SRs only": CategoryStyle("SRs only", (253, 174, 97, 210), 4),
    "Neither": CategoryStyle("Neither", (180, 180, 180, 90), 1),
}


@st.cache_data(show_spinner="Loading GeoPackage layers...")
def load_gpkg_data() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Load enriched subblocks, snapped permits, SRs, and geoprocessing history."""
    with sqlite3.connect(GPKG_PATH) as con:
        subblocks_raw = pd.read_sql_query(
            """
            SELECT SUBBLOCKKEY, ROUTENAME, FROMSTREET, TOSTREET, ROADTYPE,
                   WARD_ID, QUADRANT, PRMT_CNT, PRMT_MAXEX, SR_CNT, SR_MAXINIT,
                   HAS_PRMT, HAS_SR, BOTH_FLAG, FLAG_CAT, geom
            FROM roadway_subblock_enriched
            """,
            con,
        )
        permits = pd.read_sql_query(
            """
            SELECT OBJECTID, PermitNumber, PermitTypeDescription, StatusDescription,
                   IsExcavation, IsPaving, ExpirationDate, SNAP_DIST, SNAP_STAT,
                   COUNTED, SB_SUBBLOCKKEY, SB_ROUTENAME, Longitude, Latitude,
                   nearest_x, nearest_y
            FROM permits_filtered_snapped
            """,
            con,
        )
        srs = pd.read_sql_query(
            """
            SELECT OBJECTID, CSRNUMBER, DESCRIPTION, STATUS, INITIATEDDATE,
                   WARD, QUADRANT, SB_SUBBLOCKKEY, SB_ROUTENAME, SB_DIST,
                   LONGITUDE, LATITUDE
            FROM cityworks_sr_filtered
            """,
            con,
        )
        history = pd.read_sql_query(
            "SELECT seq, step, algorithm, note, started, seconds, python_command FROM geoprocessing_history ORDER BY seq",
            con,
        )

    # Decode GeoPackage line geometries into WGS84 paths for pydeck PathLayer.
    paths: list[list[list[float]]] = []
    for blob in subblocks_raw["geom"]:
        decoded = decode_gpkg_paths(blob)
        paths.append(decoded[0] if decoded else [])
    subblocks = subblocks_raw.drop(columns=["geom"]).copy()
    subblocks["path"] = paths
    subblocks["color"] = subblocks["FLAG_CAT"].map(lambda c: list(CATEGORY_STYLES[c].rgba))
    subblocks["width"] = subblocks["FLAG_CAT"].map(lambda c: CATEGORY_STYLES[c].width)

    # Use snapped coordinates (nearest_x/y -> WGS84) when available, falling back to original lon/lat.
    snapped_coords = [
        epsg26985_to_wgs84(nx, ny) if pd.notna(nx) and pd.notna(ny) else [lon, lat]
        for nx, ny, lon, lat in zip(
            permits["nearest_x"], permits["nearest_y"], permits["Longitude"], permits["Latitude"]
        )
    ]
    permits["lon"] = [pt[0] for pt in snapped_coords]
    permits["lat"] = [pt[1] for pt in snapped_coords]
    return subblocks, permits, srs, history


def render_overview_tab(
    subblocks: pd.DataFrame,
    permits: pd.DataFrame,
    srs: pd.DataFrame,
    total_counts: tuple[int, int, int],
    filters_active: bool,
) -> None:
    """Render KPI metrics, methodology walkthrough, category charts, and static map previews."""
    total_sb, total_prmt, total_sr = total_counts
    counted_permits = int((permits["COUNTED"] == 1).sum())
    assigned_srs = int(srs["SB_SUBBLOCKKEY"].notna().sum())
    both_blocks = int((subblocks["BOTH_FLAG"] == 1).sum())

    c1, c2, c3, c4 = st.columns(4)
    c1.metric(
        "Street / Svc / Ramp Subblocks",
        f"{len(subblocks):,}",
        f"of {total_sb:,} total" if filters_active else "ROADTYPE 1, 2, 3",
    )
    c2.metric(
        "Filtered Permits (Counted)",
        f"{counted_permits:,}",
        f"filtered from {total_prmt:,} total" if filters_active else f"of {len(permits):,} total (74 alley/driveway)",
    )
    c3.metric(
        "Open Roadway SRs (Assigned)",
        f"{assigned_srs:,}",
        f"filtered from {total_sr:,} total" if filters_active else f"of {len(srs):,} within 50 m",
    )
    c4.metric(
        "Overlap Blocks (BOTH_FLAG = 1)",
        f"{both_blocks:,}",
        f"{int(subblocks['HAS_PRMT'].sum()):,} w/ permits · {int(subblocks['HAS_SR'].sum()):,} w/ SRs",
    )

    st.divider()
    left, right = st.columns([1.15, 1])
    with left:
        st.subheader("How the GIS Enrichment Pipeline Works")
        st.markdown(
            """
            1. **Paged REST Ingestion (`01_download.py`)** — Pulls Construction Permits (`55,345`), Roadway SubBlocks (`34,964`), and Cityworks SRs (`79,313` since `2025-10-01`) in **EPSG:26985** (metres) using `objectIds` chunking to bypass the 2,000-record server limit.
            2. **Business Filters (`02_process.py`)** — Extracts issued excavation/paving permit renewals (`ExpirationDate >= 2025-10-01`), street/service-lane/ramp subblocks (`ROADTYPE IN ('1','2','3')`), and open/pending/inspection-complete roadway SRs.
            3. **Roadway Snapping (`10 m` tolerance)** — Joins each permit to its nearest filtered subblock (`nearest_x/y`) and moves the point geometry onto the centerline. Alley/driveway permits (`74`) fall back to non-street subblocks with `COUNTED = 0`.
            4. **SR Assignment (`50 m` tolerance)** — Address-geocoded SRs are tagged with their nearest subblock (`SB_SUBBLOCKKEY`) without moving their geometry.
            5. **Aggregate & Enrich** — Computes `PRMT_CNT`, `PRMT_MAXEX`, `SR_CNT`, `SR_MAXINIT`, and `BOTH_FLAG` / `FLAG_CAT` on all `23,104` subblocks.
            """
        )
    with right:
        st.subheader("Subblock Breakdown by Category")
        cat_summary = (
            subblocks.groupby("FLAG_CAT", as_index=False)
            .agg(Subblocks=("SUBBLOCKKEY", "count"), Permits=("PRMT_CNT", "sum"), SRs=("SR_CNT", "sum"))
            .sort_values("Subblocks", ascending=False)
        )
        st.dataframe(cat_summary, hide_index=True, use_container_width=True)
        st.bar_chart(cat_summary.set_index("FLAG_CAT")[["Permits", "SRs"]])

    st.divider()
    st.subheader("QGIS Rendered Previews")
    p1, p2 = st.columns(2)
    district_img = DOCS_DIR / "map_preview_district.png"
    block_img = DOCS_DIR / "map_preview_block.png"
    if district_img.exists():
        p1.image(str(district_img), caption="District-wide overview (Permits + SRs in red)", use_container_width=True)
    if block_img.exists():
        p2.image(str(block_img), caption="Detail: 13th St NE (70 permits + 1 SR)", use_container_width=True)


def render_map_tab(
    filtered_sb: pd.DataFrame,
    filtered_permits: pd.DataFrame,
    filtered_srs: pd.DataFrame,
    show_permits: bool,
    show_srs: bool,
) -> None:
    """Render an interactive pydeck map using the shared sidebar filters."""
    st.caption(
        f"Showing **{len(filtered_sb):,}** subblocks · "
        f"**{len(filtered_permits):,}** permits · **{len(filtered_srs):,}** SRs"
    )

    layers: list[pdk.Layer] = [
        pdk.Layer(
            "PathLayer",
            data=filtered_sb[
                ["path", "color", "width", "ROUTENAME", "FROMSTREET", "TOSTREET", "PRMT_CNT", "PRMT_MAXEX", "SR_CNT", "SR_MAXINIT", "FLAG_CAT"]
            ],
            get_path="path",
            get_color="color",
            get_width="width",
            width_min_pixels=1.5,
            pickable=True,
        )
    ]

    if show_permits:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=filtered_permits[["lon", "lat", "PermitNumber", "PermitTypeDescription", "ExpirationDate", "SNAP_DIST"]],
                get_position="[lon, lat]",
                get_fill_color=[44, 123, 182, 170],
                get_radius=12,
                radius_min_pixels=2,
                radius_max_pixels=6,
                pickable=True,
            )
        )

    if show_srs:
        layers.append(
            pdk.Layer(
                "ScatterplotLayer",
                data=filtered_srs[["LONGITUDE", "LATITUDE", "CSRNUMBER", "DESCRIPTION", "STATUS", "SB_DIST"]],
                get_position="[LONGITUDE, LATITUDE]",
                get_fill_color=[253, 174, 97, 220],
                get_line_color=[127, 59, 8, 255],
                stroked=True,
                get_radius=24,
                radius_min_pixels=3,
                radius_max_pixels=8,
                pickable=True,
            )
        )

    deck = pdk.Deck(
        layers=layers,
        initial_view_state=pdk.ViewState(latitude=38.9072, longitude=-77.0369, zoom=11.5, pitch=0),
        tooltip={
            "html": (
                "<b>{ROUTENAME}</b> ({FLAG_CAT})<br/>"
                "From: {FROMSTREET} → {TOSTREET}<br/>"
                "Permits: {PRMT_CNT} (Max Exp: {PRMT_MAXEX})<br/>"
                "SRs: {SR_CNT} (Max Init: {SR_MAXINIT})<br/>"
                "{PermitNumber} {CSRNUMBER} {DESCRIPTION}"
            ),
            "style": {"backgroundColor": "#1e293b", "color": "white", "fontSize": "12px"},
        },
    )
    st.pydeck_chart(deck, use_container_width=True, height=620)


def render_qa_tab(subblocks: pd.DataFrame, permits: pd.DataFrame, srs: pd.DataFrame) -> None:
    """Render priority overlap blocks table and permit snapping / SR assignment QA."""
    st.subheader("Top Priority Blocks (Permits + Open Service Requests)")
    both = (
        subblocks[subblocks["BOTH_FLAG"] == 1]
        .assign(TOTAL_ACTIVITY=lambda d: d["PRMT_CNT"] + d["SR_CNT"])
        .sort_values("TOTAL_ACTIVITY", ascending=False)
    )
    st.dataframe(
        both[["SUBBLOCKKEY", "ROUTENAME", "FROMSTREET", "TOSTREET", "WARD_ID", "PRMT_CNT", "PRMT_MAXEX", "SR_CNT", "SR_MAXINIT"]],
        hide_index=True,
        use_container_width=True,
    )

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Permit Snapping QA")
        snap_summary = (
            permits.groupby(["SNAP_STAT", "COUNTED"], as_index=False)
            .agg(
                Permits=("OBJECTID", "count"),
                Avg_Dist_m=("SNAP_DIST", lambda s: round(float(s.mean()), 3)),
                Max_Dist_m=("SNAP_DIST", lambda s: round(float(s.max()), 3)),
            )
        )
        st.dataframe(snap_summary, hide_index=True, use_container_width=True)
    with c2:
        st.subheader("Cityworks SR Status & Assignment")
        sr_summary = (
            srs.assign(Unassigned=lambda d: d["SB_SUBBLOCKKEY"].isna())
            .groupby(["STATUS", "DESCRIPTION"], as_index=False)
            .agg(Count=("OBJECTID", "count"), Unassigned=("Unassigned", "sum"))
        )
        st.dataframe(sr_summary, hide_index=True, use_container_width=True)


def render_lineage_tab(history: pd.DataFrame) -> None:
    """Render geoprocessing history and automated validation summary."""
    st.subheader("Geoprocessing History (GeoPackage `geoprocessing_history`)")
    search = st.text_input("Filter steps by keyword (e.g., joinbynearest, extract, shapefile)")
    view = history[history["step"].str.contains(search, case=False) | history["algorithm"].str.contains(search, case=False)] if search else history
    st.dataframe(view[["seq", "step", "algorithm", "note", "seconds"]], hide_index=True, use_container_width=True)

    val_path = DOCS_DIR / "validation_summary.txt"
    if val_path.exists():
        st.subheader("Automated Validation Summary (`docs/validation_summary.txt`)")
        st.code(val_path.read_text(encoding="utf-8"), language="text")


def main() -> None:
    st.set_page_config(page_title="DDOT Roadway Subblock Enrichment", page_icon="🛣️", layout="wide")
    st.title("DDOT Roadway Subblock Enrichment Explorer")
    st.caption("Interactive companion dashboard for `CS12_Roadway_Enrichment.qgz` · Data snapshot: 2026-11-09 · CRS: EPSG:26985 → WGS84")

    if not GPKG_PATH.exists():
        st.error(f"Missing GeoPackage: {GPKG_PATH}")
        st.stop()

    subblocks, permits, srs, history = load_gpkg_data()

    # Global sidebar filters drive KPIs, charts, map layers, and QA tables together.
    st.sidebar.header("Dashboard & Map Filters")
    selected_cats = st.sidebar.multiselect(
        "Subblock Category (FLAG_CAT)",
        options=list(CATEGORY_STYLES.keys()),
        default=list(CATEGORY_STYLES.keys()),
    )
    wards = sorted(w for w in subblocks["WARD_ID"].dropna().unique() if str(w).strip())
    selected_wards = st.sidebar.multiselect("Ward", options=wards, default=[])
    roadtypes = sorted(r for r in subblocks["ROADTYPE"].dropna().unique() if str(r).strip())
    selected_roadtypes = st.sidebar.multiselect(
        "Roadway Type (1=Street, 2=Svc, 3=Ramp)",
        options=roadtypes,
        default=roadtypes,
    )
    min_permits = st.sidebar.slider("Min Permits on Block", 0, int(subblocks["PRMT_CNT"].max()), 0)
    show_permits = st.sidebar.checkbox("Show Snapped Permits on Map", value=True)
    show_srs = st.sidebar.checkbox("Show Cityworks SRs on Map", value=True)

    filtered_sb = subblocks[
        subblocks["FLAG_CAT"].isin(selected_cats)
        & subblocks["ROADTYPE"].isin(selected_roadtypes)
        & (subblocks["PRMT_CNT"] >= min_permits)
    ]
    if selected_wards:
        filtered_sb = filtered_sb[filtered_sb["WARD_ID"].isin(selected_wards)]

    filters_active = (
        len(selected_cats) < len(CATEGORY_STYLES)
        or len(selected_roadtypes) < len(roadtypes)
        or bool(selected_wards)
        or min_permits > 0
    )
    if filters_active:
        sb_keys = set(filtered_sb["SUBBLOCKKEY"])
        filtered_permits = permits[permits["SB_SUBBLOCKKEY"].isin(sb_keys)]
        filtered_srs = srs[srs["SB_SUBBLOCKKEY"].isin(sb_keys)]
    else:
        filtered_permits = permits
        filtered_srs = srs

    total_counts = (len(subblocks), len(permits), len(srs))
    tab_overview, tab_map, tab_qa, tab_lineage = st.tabs(
        ["Overview & Method", "Interactive Map", "Priority Blocks & QA", "Lineage & Validation"]
    )
    with tab_overview:
        render_overview_tab(filtered_sb, filtered_permits, filtered_srs, total_counts, filters_active)
    with tab_map:
        render_map_tab(filtered_sb, filtered_permits, filtered_srs, show_permits, show_srs)
    with tab_qa:
        render_qa_tab(filtered_sb, filtered_permits, filtered_srs)
    with tab_lineage:
        render_lineage_tab(history)


if __name__ == "__main__":
    main()
