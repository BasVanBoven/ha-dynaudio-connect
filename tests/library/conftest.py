"""Makes the client library importable without Home Assistant."""

from pathlib import Path
import sys

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "custom_components" / "dynaudio"))
