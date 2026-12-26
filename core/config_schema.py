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
class CSRConfig(SerializableModel):
    scm: SCMConfig = field(default_factory=SCMConfig)
    auto_approve: AutoApproveConfig = field(default_factory=AutoApproveConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    ignore_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_IGNORE_PATTERNS))
    strictness: Strictness = 2
    pass2_model: str | None = None
    max_concurrency: int = 4
