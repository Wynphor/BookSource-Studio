"""Workbench contracts for local project backup and restore."""

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from core.project_package import PackageReplayScope, ProjectPackageV1
from core.runner import StageName


class BackupBindings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stageSnapshotRefs: dict[StageName, str] = Field(default_factory=dict)
    contentPageSnapshotRefs: list[str] = Field(default_factory=list)
    omittedStageBindings: list[StageName] = Field(default_factory=list)
    omittedContentPageCount: int = Field(default=0, ge=0)


class LocalProjectBackupV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backupVersion: Literal[1]
    projectPackage: ProjectPackageV1
    entryBookUrl: str | None = None
    draftBindings: BackupBindings = Field(default_factory=BackupBindings)


class BackupSampleOption(BaseModel):
    snapshotId: str
    stage: StageName
    pageUrl: str
    capturedAt: str
    byteSize: int
    usage: list[str]


class ProjectBackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshotIds: list[UUID] = Field(default_factory=list)


class BackupReplaySummary(BaseModel):
    version: int | None = None
    includedStages: list[StageName]
    missingStages: list[StageName]
    includedContentPages: int
    omittedContentPages: int
    replayScope: PackageReplayScope
    diagnostics: list[str]


class ProjectBackupScope(BaseModel):
    projectName: str
    baseUrl: str
    entryBookUrl: str | None
    currentVersionNumber: int | None
    draftStatus: Literal["VALID", "INVALID", "MISSING"]
    draftDiagnostics: list[str]
    sampleCount: int
    draft: BackupReplaySummary
    versions: list[BackupReplaySummary]


class ProjectBackupResponse(BaseModel):
    backup: LocalProjectBackupV1
    scope: ProjectBackupScope


class ProjectRestorePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package: dict[str, Any]


class ProjectRestoreConfirmRequest(ProjectRestorePreviewRequest):
    targetProjectId: UUID
    previewToken: str = Field(max_length=2048)


class ProjectRestorePreviewResponse(BaseModel):
    targetProjectId: UUID
    previewToken: str
    scope: ProjectBackupScope


class ProjectRestoreResponse(BaseModel):
    projectId: str
