"""Load the mandated hyphenated source directory as an importable package."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "wechat_bridge"
if PACKAGE_NAME not in sys.modules:
    package = ModuleType(PACKAGE_NAME)
    package.__path__ = [str(ROOT)]
    package.__package__ = PACKAGE_NAME
    spec = importlib.util.spec_from_loader(PACKAGE_NAME, loader=None, is_package=True)
    spec.submodule_search_locations = [str(ROOT)]
    package.__spec__ = spec
    sys.modules[PACKAGE_NAME] = package
