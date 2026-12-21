"""Fire risk analysis package and bundled runtime resources."""

from pathlib import Path

__version__ = "0.1.0"
PACKAGE_ROOT = Path(__file__).resolve().parent
RESOURCE_ROOT = PACKAGE_ROOT / "resources"
PROJECT_ROOT = Path.cwd()
if not RESOURCE_ROOT.is_dir():
    RESOURCE_ROOT = PROJECT_ROOT
ASSET_DIR = "assets" if RESOURCE_ROOT != PROJECT_ROOT else "src/fire_safety/assets"
ASSET_ROOT = RESOURCE_ROOT / ASSET_DIR

__all__ = ["ASSET_ROOT", "PACKAGE_ROOT", "PROJECT_ROOT", "RESOURCE_ROOT", "__version__"]
