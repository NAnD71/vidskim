"""Data-driven lexicon loader backed by packaged JSON files in `lexicons/`."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any


@lru_cache(maxsize=16)
def load_lexicon_file(name: str) -> dict[str, Any]:
    """Load a packaged JSON lexicon file from `optogram.intelligence/lexicons/<name>.json`."""
    resource = files("optogram.intelligence").joinpath("lexicons", f"{name}.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def lexicon_tuple(name: str, key: str) -> tuple[str, ...]:
    """Return a tuple of string entries from a named lexicon JSON file."""
    return tuple(str(item) for item in load_lexicon_file(name)[key])


def lexicon_frozenset(name: str, key: str) -> frozenset[str]:
    """Return a frozenset of string entries from a named lexicon JSON file."""
    return frozenset(str(item) for item in load_lexicon_file(name)[key])
