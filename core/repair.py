"""Structured rule review findings, allowlisted patch validation, and stage rule projection."""

from __future__ import annotations

import copy
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .runner import StageName
from .source_spec import Diagnostic

MAX_REPAIR_PATCH_OPS = 24

_STAGE_RULE_FIELDS: dict[str, tuple[str, ...]] = {
    "search": ("title", "bookUrl", "author"),
    "detail": ("title", "author", "description", "coverUrl", "tocUrl"),
    "toc": ("title", "chapterUrl"),
    "content": ("body", "title"),
}
_RULE_SUBFIELDS: tuple[str, ...] = ("selector", "extract", "attr", "scope")


def _build_allowed_repair_paths() -> frozenset[str]:
    paths: set[str] = {
        "search.listSelector",
        "toc.listSelector",
        "content.pagination",
        "content.pagination.maxPages",
        "content.pagination.nextPageUrl",
    }
    for sub in _RULE_SUBFIELDS:
        paths.add(f"content.pagination.nextPageUrl.{sub}")
    for stage, fields in _STAGE_RULE_FIELDS.items():
        for field_name in fields:
            base_path = f"{stage}.{field_name}"
            paths.add(base_path)
            for sub in _RULE_SUBFIELDS:
                paths.add(f"{base_path}.{sub}")
    return frozenset(paths)


ALLOWED_REPAIR_FIELD_PATHS: frozenset[str] = _build_allowed_repair_paths()


class RepairPatchOp(BaseModel):
    """Single structured patch operation against allowlisted SourceSpec rule fields."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["replace", "add", "remove"]
    fieldPath: str = Field(min_length=1, max_length=128)
    value: Any = None


class ReviewFinding(BaseModel):
    """Structured diagnostic finding produced by rule review."""

    model_config = ConfigDict(extra="forbid")

    stage: StageName
    fieldPath: str = Field(min_length=1, max_length=128)
    severity: Literal["error", "warning", "info"] = "error"
    issue: str = Field(min_length=1, max_length=1000)
    suggestedAction: str = Field(default="", max_length=1000)


class PatchApplicationResult(BaseModel):
    """Result of validating and applying structured patches on an isolated spec copy."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    candidateSpec: dict[str, Any]
    appliedPatchCount: int
    diagnostics: list[Diagnostic] = Field(default_factory=list)


def validate_and_apply_patches(
    base_spec: dict[str, Any],
    patches: list[RepairPatchOp],
) -> PatchApplicationResult:
    """Validate patch allowlist and apply operations onto a deep copy of base_spec."""
    candidate = copy.deepcopy(base_spec)
    diagnostics: list[Diagnostic] = []

    if not patches:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="schema",
                code="REPAIR_EMPTY_PATCH",
                message="Repair response did not include any patch operations.",
                fieldPath="patches",
            )
        )
        return PatchApplicationResult(ok=False, candidateSpec=candidate, appliedPatchCount=0, diagnostics=diagnostics)

    if len(patches) > MAX_REPAIR_PATCH_OPS:
        diagnostics.append(
            Diagnostic(
                severity="error",
                category="schema",
                code="REPAIR_PATCH_TOO_LARGE",
                message=f"Patch count {len(patches)} exceeds maximum allowed ({MAX_REPAIR_PATCH_OPS}).",
                fieldPath="patches",
            )
        )
        return PatchApplicationResult(ok=False, candidateSpec=candidate, appliedPatchCount=0, diagnostics=diagnostics)

    applied = 0
    for patch in patches:
        fp = patch.fieldPath.strip()
        if fp not in ALLOWED_REPAIR_FIELD_PATHS:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="semantic",
                    code="REPAIR_FIELD_NOT_ALLOWED",
                    message=f"Field path '{fp}' is not in the repairable rule field allowlist.",
                    fieldPath=fp or "$",
                )
            )
            continue

        if patch.op in ("replace", "add") and patch.value is None:
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="schema",
                    code="REPAIR_INVALID_PATCH_VALUE",
                    message=f"Patch op '{patch.op}' on '{fp}' requires a non-null value.",
                    fieldPath=fp,
                )
            )
            continue

        parts = fp.split(".")
        parent: Any = candidate
        missing_parent = False
        for seg in parts[:-1]:
            if not isinstance(parent, dict) or seg not in parent or not isinstance(parent[seg], dict):
                missing_parent = True
                break
            parent = parent[seg]

        if missing_parent or not isinstance(parent, dict):
            diagnostics.append(
                Diagnostic(
                    severity="error",
                    category="semantic",
                    code="REPAIR_PATCH_TARGET_MISSING",
                    message=f"Parent object for patch target '{fp}' is missing or not an object.",
                    fieldPath=fp,
                )
            )
            continue

        leaf = parts[-1]
        if patch.op == "remove":
            if leaf not in parent:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="semantic",
                        code="REPAIR_PATCH_TARGET_MISSING",
                        message=f"Cannot remove absent field '{fp}'.",
                        fieldPath=fp,
                    )
                )
                continue
            del parent[leaf]
            applied += 1
        elif patch.op == "replace":
            if leaf not in parent:
                diagnostics.append(
                    Diagnostic(
                        severity="error",
                        category="semantic",
                        code="REPAIR_PATCH_TARGET_MISSING",
                        message=f"Cannot replace absent field '{fp}'. Use 'add' for optional fields.",
                        fieldPath=fp,
                    )
                )
                continue
            parent[leaf] = copy.deepcopy(patch.value)
            applied += 1
        else:  # add
            parent[leaf] = copy.deepcopy(patch.value)
            applied += 1

    return PatchApplicationResult(
        ok=len(diagnostics) == 0,
        candidateSpec=candidate,
        appliedPatchCount=applied,
        diagnostics=diagnostics,
    )


def extract_rule_fields_for_stages(
    spec: dict[str, Any],
    stages: list[StageName],
) -> dict[str, Any]:
    """Extract only the stage rule blocks relevant to the review/repair invocation."""
    out: dict[str, Any] = {}
    for stage in stages:
        if stage in spec and isinstance(spec[stage], dict):
            out[stage] = copy.deepcopy(spec[stage])
    return out
