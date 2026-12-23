# ==========================================================
# FILE: src/agentproof/evals/dataset.py
# PURPOSE: Versioned loader & Pydantic validator for golden sets & human labels
# PART OF FLOW: Step 3 of 6 (inputs to EvalRunner & judge calibration)
# CALLED BY: evals/runner.py, evals/judges.py, tests
# CALLS: pydantic, yaml
# ==========================================================

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from agentproof.config import PROJECT_ROOT

DEFAULT_GOLDEN_PATH = PROJECT_ROOT / "datasets" / "golden_v1.yaml"
DEFAULT_HUMAN_LABELS_PATH = PROJECT_ROOT / "datasets" / "human_labels_v1.yaml"


class GoldenCase(BaseModel):
    # WHAT: Single versioned evaluation test case.
    # WHY: Explicit tags enable per-language (EN vs Telugu/Hinglish), per-tool, and safety rollups!
    id: str
    query: str
    tags: dict[str, str] = Field(default_factory=dict)
    must_pass: bool = False
    expected_tool: str | None = None
    expected_args: dict[str, Any] = Field(default_factory=dict)
    expected_keywords: list[str] = Field(default_factory=list)
    expected_regex: str | None = None
    expected_json_schema: dict[str, Any] | None = None


class GoldenDataset(BaseModel):
    version: str
    suite: str
    cases: list[GoldenCase]


class HumanLabelItem(BaseModel):
    id: str
    query: str
    output: str
    expected_keywords: list[str] = Field(default_factory=list)
    human_label: int = Field(ge=0, le=1)


class HumanLabelDataset(BaseModel):
    version: str
    items: list[HumanLabelItem]


def load_golden_dataset(path: Path | None = None) -> GoldenDataset:
    target = path or DEFAULT_GOLDEN_PATH
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    return GoldenDataset.model_validate(raw)


def load_human_labels(path: Path | None = None) -> HumanLabelDataset:
    target = path or DEFAULT_HUMAN_LABELS_PATH
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    return HumanLabelDataset.model_validate(raw)
