"""Local snapshot retention contracts."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


SnapshotProtection = Literal["draft", "versions", "testRuns", "repairs", "activeTasks"]


class SnapshotRetentionSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retentionDays: int | None = Field(ge=1, le=36500, strict=True)


class ProtectedSnapshot(BaseModel):
    snapshotId: str
    stage: str
    capturedAt: str
    reasons: list[SnapshotProtection]


class SnapshotCleanupPreview(BaseModel):
    previewId: str
    retentionDays: int | None
    eligibleCount: int
    estimatedBytes: int
    retainedByAgeCount: int
    unsafePathCount: int
    pendingFileCount: int
    pendingBytes: int
    protectedSnapshots: list[ProtectedSnapshot]


class SnapshotCleanupConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    previewId: str = Field(min_length=1, max_length=128)


class SnapshotCleanupResult(BaseModel):
    removedSnapshotCount: int
    releasedBytes: int
    skippedCount: int
    pendingFileCount: int
