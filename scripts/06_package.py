"""
Step 6 - Zip the project folder as <Name>_GIS.zip and verify the zipped project opens.

Usage: python-qgis.bat 06_package.py [FirstName_M_LastName] [verify_dir]   (default name: Fulton_Q_Shannon)
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
import shutil
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import qgis_env as Q  # noqa: E402

SKIP_DIRS = frozenset({"submission", "__pycache__", ".venv", ".git"})
SKIP_SUFFIXES = (".gpkg-wal", ".gpkg-shm", ".lock", ".pdf")


def should_include(rel_path: Path) -> bool:
    """Predicate deciding whether a project-relative path belongs in the submission zip."""
    parts = rel_path.parts
    if parts[0] in SKIP_DIRS or "__pycache__" in parts:
        return False
    posix = rel_path.as_posix()
    # Cached REST pages (raw JSON) are re-creatable; the merged raw GeoPackage is kept.
    if posix.startswith("data/raw/") and posix.endswith(".json") and len(parts) > 3:
        return False
    return not posix.endswith(SKIP_SUFFIXES)


def iter_package_files(root: Path, predicate: Callable[[Path], bool]) -> Iterator[tuple[Path, Path]]:
    """Yield `(absolute_path, relative_path)` pairs matching `predicate` under `root`."""
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if predicate(rel):
            yield path, rel


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    package_name = (args[0] if args else "Fulton_Q_Shannon") + "_GIS"
    root = Q.PATHS.root
    out_dir = root / "submission"
    zip_path = out_dir / f"{package_name}.zip"

    out_dir.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()

    # Stream matching files into a single top-level <Name>_GIS/ folder inside the archive.
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for abs_path, rel_path in iter_package_files(root, should_include):
            zf.write(abs_path, Path(package_name) / rel_path)
            count += 1
    print(f"zipped {count} files -> {zip_path} ({zip_path.stat().st_size / 1e6:.1f} MB)")

    # Extract to an isolated directory and verify every local OGR layer resolves inside it.
    custom_verify = len(args) > 1
    verify_dir = Path(args[1]) if custom_verify else out_dir / "_verify"
    shutil.rmtree(verify_dir, ignore_errors=True)
    bad: list[str] = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(verify_dir)
        with Q.qgis_session():
            from qgis.core import QgsProject  # noqa: E402

            proj = QgsProject.instance()
            if not proj.read(str(verify_dir / package_name / "CS12_Roadway_Enrichment.qgz")):
                raise RuntimeError("Failed to open packaged QGIS project")
            # Normalize to POSIX lowercase so Windows backslash/drive-case differences never cause false negatives.
            verify_norm = verify_dir.resolve().as_posix().casefold()
            for lyr in proj.mapLayers().values():
                is_local = lyr.providerType() == "ogr"
                src_norm = lyr.source().replace("\\", "/").casefold()
                ok = lyr.isValid() and (not is_local or verify_norm in src_norm)
                print(f"  {'OK ' if ok else 'BAD'} {lyr.providerType():20s} {lyr.name()}")
                if not ok:
                    bad.append(lyr.name())
            proj.clear()
    finally:
        if not custom_verify:
            shutil.rmtree(verify_dir, ignore_errors=True)

    print("VERIFY:", "all layers valid and resolved inside the unzipped copy" if not bad else f"problems: {bad}")
    if bad:
        sys.exit(1)


if __name__ == "__main__":
    main()
