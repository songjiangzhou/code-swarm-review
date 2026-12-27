"""Pure configuration schema dataclasses for code-swarm-review (L0 leaf)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.models import RiskLevel, SerializableModel, Strictness

DEFAULT_IGNORE_PATTERNS: tuple[str, ...] = (
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "Pipfile.lock",
    "Cargo.lock",
    "Gemfile.lock",
    "composer.lock",
    "go.sum",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.lock",
    "*.generated.*",
    "*.pb.go",
    "vendor/**",
    "node_modules/**",
    "dist/**",
    "build/**",
)

VALID_RISK_LEVELS: frozenset[str] = frozenset({"LOW", "MEDIUM", "HIGH", "CRITICAL"})
DEFAULT_CONSTITUTION_FILES: tuple[str, ...] = ("AGENTS.md",)
DEFAULT_CONSTITUTION_MAX_CHARS: int = 12000


@dataclass
class SCMConfig(SerializableModel):
    provider: str = "github"
    plugin_module: str | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class AutoApproveConfig(SerializableModel):
    enabled: bool = True
    max_risk: RiskLevel = "CRITICAL"
    exclude_paths: list[str] = field(default_factory=list)


@dataclass
class MemoryConfig(SerializableModel):
    dismiss_threshold: int = 3
    ignore_threshold: int = 5


@dataclass
class SlicerConfig(SerializableModel):
    max_files: int = 15
    max_lines: int = 499
    tail_slack_lines: int = 50


@dataclass
class CSRConfig(SerializableModel):
    scm: SCMConfig = field(default_factory=SCMConfig)
    auto_approve: AutoApproveConfig = field(default_factory=AutoApproveConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    slicer: SlicerConfig = field(default_factory=SlicerConfig)
    ignore_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_PATTERNS))
    strictness: Strictness = 2
    pass2_model: str | None = None
    max_concurrency: int = 4
    constitution_files: list[str] = field(default_factory=lambda: list(DEFAULT_CONSTITUTION_FILES))
    constitution_max_chars: int = DEFAULT_CONSTITUTION_MAX_CHARS
    auto_resolve_addressed: bool = False
