"""Step 5 - Render PNG previews of the project (whole District + a zoomed block)."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qgis_env as Q  # noqa: E402


def make_renderer(
    project: Any,
    visible_layers: list[Any],
) -> Callable[[Any, Path, tuple[int, int]], None]:
    """Return a closure that renders a project extent to a PNG file."""
    from qgis.core import QgsMapRendererParallelJob, QgsMapSettings
    from qgis.PyQt.QtCore import QSize
    from qgis.PyQt.QtGui import QColor

    def render(extent: Any, output_path: Path, size: tuple[int, int] = (1600, 1600)) -> None:
        # Configure an off-screen QgsMapSettings job matching the project's destination CRS (EPSG:3857).
        settings = QgsMapSettings()
        settings.setLayers(visible_layers)
        settings.setDestinationCrs(project.crs())
        settings.setOutputSize(QSize(*size))
        settings.setBackgroundColor(QColor("white"))
        settings.setExtent(extent)
        job = QgsMapRendererParallelJob(settings)
        job.start()
        job.waitForFinished()
        job.renderedImage().save(str(output_path))
        print("wrote", output_path)

    return render


def main() -> None:
    with Q.qgis_session():
        from qgis.core import QgsCoordinateTransform, QgsProject

        proj = QgsProject.instance()
        if not proj.read(str(Q.PATHS.project_file)):
            raise RuntimeError(f"Failed to read project: {Q.PATHS.project_file}")

        # Preserve layer-tree draw order by taking only visible spatial layers.
        visible_layers = [
            node.layer()
            for node in proj.layerTreeRoot().findLayers()
            if node.isVisible() and node.layer().isSpatial()
        ]
        enriched = next(lyr for lyr in visible_layers if "ENRICHED" in lyr.name())
        render = make_renderer(proj, visible_layers)

        # Transform EPSG:26985 layer extents into the project's EPSG:3857 CRS before rendering.
        transform = QgsCoordinateTransform(enriched.crs(), proj.crs(), proj)
        render(transform.transformBoundingBox(enriched.extent()), Q.PATHS.docs_dir / "map_preview_district.png", (1600, 1600))

        # Zoom to the highest-permit BOTH_FLAG=1 subblock with a 120 m buffer for detail preview.
        both = next(lyr for lyr in proj.mapLayers().values() if "BOTH_FLAG" in lyr.name())
        top_block = max(both.getFeatures(), key=lambda feat: feat["PRMT_CNT"])
        bbox = top_block.geometry().boundingBox()
        bbox.grow(120)
        render(transform.transformBoundingBox(bbox), Q.PATHS.docs_dir / "map_preview_block.png", (1400, 1000))


if __name__ == "__main__":
    main()
