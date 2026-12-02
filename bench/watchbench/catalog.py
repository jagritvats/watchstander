"""Loads fault specs from bench/faults/*.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml

from .models import FaultSpec

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "faults"


def load_faults(directory: Path = DEFAULT_DIR) -> dict[str, FaultSpec]:
    faults: dict[str, FaultSpec] = {}
    for path in sorted(directory.glob("*.yaml")):
        spec = FaultSpec.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
        if spec.id != path.stem:
            raise ValueError(f"{path.name}: id {spec.id!r} must match the file name")
        faults[spec.id] = spec
    return faults


def select(faults: dict[str, FaultSpec], which: str) -> list[FaultSpec]:
    """`all`, a category name, or a comma-separated list of ids."""
    if which == "all":
        return list(faults.values())
    by_category = [f for f in faults.values() if f.category == which]
    if by_category:
        return by_category
    picked = []
    for fid in (x.strip() for x in which.split(",") if x.strip()):
        if fid not in faults:
            raise KeyError(f"unknown fault {fid!r}; known: {', '.join(sorted(faults))}")
        picked.append(faults[fid])
    return picked
