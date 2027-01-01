"""Deterministic serialization for canonical models.

Project-wide rule: ``model_dump(mode="json")`` then
``json.dumps(..., indent=2, sort_keys=True, ensure_ascii=False) + "\n"``.

Deterministic bytes are load-bearing: they make git diffs meaningful and are
the exact mechanism the incremental scrape uses to detect per-bill changes.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel


def serialize_json(obj: Any) -> str:
    """Serialize a JSON-safe object to canonical, deterministic text."""
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def serialize_model(model: BaseModel) -> str:
    """Serialize one canonical model to canonical text."""
    return serialize_json(model.model_dump(mode="json"))


def serialize_models(models: list[BaseModel]) -> str:
    """Serialize a list of canonical models to canonical text."""
    return serialize_json([m.model_dump(mode="json") for m in models])
