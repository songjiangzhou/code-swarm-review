"""Domain models and serialization helpers for code-swarm-review."""

from __future__ import annotations

import types
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from typing import Any, Literal, TypeVar, Union, get_args, get_origin, get_type_hints

T = TypeVar("T")

Severity = Literal["P0", "P1", "P2"]
DiffScope = Literal["in_diff", "outside_diff"]
FindingStatus = Literal["open", "still_open", "author_disputed_p0", "addressed", "dismissed"]
Pass2VerdictKind = Literal["CONFIRMED", "REJECTED"]
FeedbackOutcome = Literal[
    "ADOPTED",
    "DISMISSED_EXPLICIT",
    "DISPUTED_FALSE_POSITIVE",
    "IGNORED_IMPLICIT",
]
PatternStatus = Literal["active", "suppressed"]
RiskLevel = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
Strictness = Literal[1, 2, 3]
InlineSide = Literal["LEFT", "RIGHT"]
SliceTrack = Literal["production", "test", "docs", "mixed"]


def to_dict(obj: Any) -> Any:
    """Recursively convert dataclasses and containers into JSON-serializable primitives."""
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_dict(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_dict(v) for v in obj]
    return obj


def _coerce_value(annotation: Any, value: Any, field_label: str = "value") -> Any:
    """Coerce and validate a raw JSON value against a dataclass field type annotation."""
    if annotation is Any:
        return value

    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin is Literal:
        for allowed in args:
            if type(value) is type(allowed) and value == allowed:
                return value
        allowed_repr = ", ".join(repr(a) for a in args)
        raise ValueError(
            f"Invalid value {value!r} for '{field_label}'; expected one of {allowed_repr}"
        )

    if origin in (Union, types.UnionType):
        if value is None:
            if type(None) in args:
                return None
            raise ValueError(f"Expected non-null value for '{field_label}'")
        non_none = [arg for arg in args if arg is not type(None)]
        if len(non_none) == 1:
            return _coerce_value(non_none[0], value, field_label)
        for candidate in non_none:
            try:
                return _coerce_value(candidate, value, field_label)
            except (ValueError, TypeError):
                continue
        raise ValueError(f"Invalid value for '{field_label}': got {type(value).__name__}")

    if value is None:
        if annotation is type(None):
            return None
        raise ValueError(f"Expected non-null value for '{field_label}'")

    if origin is list or annotation is list:
        if not isinstance(value, list):
            raise ValueError(f"Expected list for '{field_label}', got {type(value).__name__}")
        elem_type = args[0] if args else Any
        return [
            _coerce_value(elem_type, item, f"{field_label}[{idx}]")
            for idx, item in enumerate(value)
        ]

    if origin is dict or annotation is dict:
        if not isinstance(value, dict):
            raise ValueError(f"Expected dict for '{field_label}', got {type(value).__name__}")
        key_type = args[0] if len(args) > 0 else Any
        val_type = args[1] if len(args) > 1 else Any
        return {
            _coerce_value(key_type, k, f"{field_label}.<key>"): _coerce_value(
                val_type, v, f"{field_label}[{k!r}]"
            )
            for k, v in value.items()
        }

    if isinstance(annotation, type) and is_dataclass(annotation):
        if isinstance(value, annotation):
            return value
        if isinstance(value, dict):
            return from_dict(annotation, value)
        raise ValueError(
            f"Expected dict or {annotation.__name__} for '{field_label}', got {type(value).__name__}"
        )

    if annotation is bool:
        if not isinstance(value, bool):
            raise ValueError(f"Expected bool for '{field_label}', got {type(value).__name__}")
        return value

    if annotation is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"Expected int for '{field_label}', got {type(value).__name__}")
        return value

    if annotation is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Expected float for '{field_label}', got {type(value).__name__}")
        return float(value)

    if annotation is str:
        if not isinstance(value, str):
            raise ValueError(f"Expected str for '{field_label}', got {type(value).__name__}")
        return value

    return value


def from_dict(cls: type[T], data: dict[str, Any]) -> T:
    """Construct a dataclass instance from a dictionary, coercing nested dataclasses."""
    if not isinstance(cls, type) or not is_dataclass(cls):
        raise TypeError(f"{getattr(cls, '__name__', repr(cls))} is not a dataclass")
    if isinstance(data, cls):
        return data
    if not isinstance(data, dict):
        raise ValueError(f"Expected dict for {cls.__name__}, got {type(data).__name__}")

    hints = get_type_hints(cls)
    kwargs: dict[str, Any] = {}
    for f in fields(cls):
        if f.name in data:
            kwargs[f.name] = _coerce_value(
                hints.get(f.name, Any),
                data[f.name],
                field_label=f"{cls.__name__}.{f.name}",
            )
        elif f.default is MISSING and f.default_factory is MISSING:
            raise ValueError(f"Missing required field '{f.name}' for {cls.__name__}")
    return cls(**kwargs)


def normalize_enum_fields(
    data: Any,
    *,
    upper: tuple[str, ...] = (),
    lower: tuple[str, ...] = (),
) -> Any:
    """Return a shallow copy of ``data`` with string enum fields case-normalized."""
    if not isinstance(data, dict):
        return data
    normalized = dict(data)
    for key in upper:
        val = normalized.get(key)
        if isinstance(val, str):
            normalized[key] = val.strip().upper()
    for key in lower:
        val = normalized.get(key)
        if isinstance(val, str):
            normalized[key] = val.strip().lower()
    return normalized


class SerializableModel:
    """Mixin providing classmethod ``from_dict`` and instance ``to_dict``."""

    @classmethod
    def from_dict(cls: type[T], data: dict[str, Any]) -> T:
        return from_dict(cls, data)

    def to_dict(self) -> dict[str, Any]:
        return to_dict(self)


_SerializableModel = SerializableModel


@dataclass(frozen=True)
class SCMCapabilities(SerializableModel):
    supports_inline_comments: bool = True
    supports_suggestions: bool = True
    supports_reactions: bool = True
    supports_thread_resolution: bool = True
    supports_comment_edit: bool = True
    supports_approve: bool = True


@dataclass
class PRInfo(SerializableModel):
    id: str
    number: int
    title: str
    body: str
    url: str
    state: str
    is_draft: bool
    author_login: str
    base_branch: str
    head_branch: str
    base_sha: str
    head_sha: str
    merge_commit_sha: str | None = None
    merged_at: str | None = None


@dataclass
class Reaction(SerializableModel):
    content: str
    user_login: str


@dataclass
class PRComment(SerializableModel):
    id: str
    author_login: str
    body: str
    created_at: str = ""
    reactions: list[Reaction] = field(default_factory=list)
    url: str | None = None


@dataclass
class ReviewThread(SerializableModel):
    id: str
    path: str
    line: int | None
    start_line: int | None = None
    is_resolved: bool = False
    is_outdated: bool = False
    comments: list[PRComment] = field(default_factory=list)


@dataclass
class InlineComment(SerializableModel):
    path: str
    line: int
    body: str
    start_line: int | None = None
    side: InlineSide = "RIGHT"


@dataclass
class DiffHunk(SerializableModel):
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str
    lines: list[str]
    diff_lines: int


@dataclass
class FileDiff(SerializableModel):
    path: str
    old_path: str | None
    is_binary: bool
    is_rename: bool
    hunks: list[DiffHunk]
    diff_lines: int


@dataclass
class Slice(SerializableModel):
    slice_id: str
    files: list[str]
    diff_lines: int
    hunks: list[dict[str, Any]]
    graph_context: dict[str, Any]
    oversized_hunk: bool = False
    track: SliceTrack = "production"


@dataclass
class SliceManifest(SerializableModel):
    slices: list[Slice]
    ignored_files: list[str]
    binary_files: list[str]
    total_diff_lines: int
    warnings: list[str] = field(default_factory=list)


@dataclass
class RelatedLocation(SerializableModel):
    file: str
    start_line: int
    end_line: int
    temp_id: str | None = None


@dataclass
class Pass1Finding(SerializableModel):
    temp_id: str
    slice_id: str
    file: str
    start_line: int
    end_line: int
    severity: Severity
    category: str
    title: str
    claim: str
    trigger_scenario: str
    evidence_symbols: list[str]
    suggested_fix: str
    diff_scope: DiffScope = "in_diff"
    suggested_fix_code: str | None = None
    trigger_source_symbol: str | None = None


@dataclass
class Pass2Verdict(SerializableModel):
    temp_id: str
    verdict: Pass2VerdictKind
    severity: Severity
    reason_code: str | None = None
    rationale: str = ""
    fp: str | None = None
    finding_id: str | None = None
    merged_into: str | None = None
    refined_suggested_fix: str | None = None
    drop_suggested_fix_code: bool = False
    trigger_source_symbol: str | None = None


@dataclass
class TrackedFinding(SerializableModel):
    id: str
    fp: str
    file: str
    start_line: int
    end_line: int
    severity: Severity
    category: str
    title: str
    claim: str
    diff_scope: DiffScope
    status: FindingStatus
    round_introduced: int
    suggested_fix: str = ""
    suggested_fix_code: str | None = None
    comment_url: str | None = None
    dismissal_reason: str | None = None
    related_locations: list[RelatedLocation] = field(default_factory=list)


@dataclass
class ReviewState(SerializableModel):
    round: int
    last_reviewed_commit: str | None
    summary_comment_id: str | None
    outside_diff_comment_id: str | None
    findings: list[TrackedFinding]
    round_history: dict[str, str] = field(default_factory=dict)
    summary_finding_ids: list[str] = field(default_factory=list)


@dataclass
class ScoreResult(SerializableModel):
    score: int
    verdict: str
    merge_allowed: bool
    blocking_counts: dict[str, int]
    advisory_count: int = 0


@dataclass
class AutoApproveDecision(SerializableModel):
    should_approve: bool
    reasons: list[str]


@dataclass
class FeedbackRecord(SerializableModel):
    pr_id: str
    finding_id: str
    fp: str
    severity: Severity
    category: str
    path_glob: str
    pattern_slug: str
    summary: str
    outcome: FeedbackOutcome
    thumbs_up: int = 0
    thumbs_down: int = 0
    human_rationale: str = ""


@dataclass
class MemoryPattern(SerializableModel):
    pattern_key: str
    category: str
    path_glob: str
    pattern_slug: str
    summary: str
    status: PatternStatus = "active"
    shown: int = 0
    adopted: int = 0
    dismissed: int = 0
    ignored: int = 0
    thumbs_up: int = 0
    thumbs_down: int = 0
    sample_prs: list[str] = field(default_factory=list)
    rationales: list[str] = field(default_factory=list)
    has_p0: bool = False


@dataclass
class NoiseMemory(SerializableModel):
    patterns: dict[str, MemoryPattern] = field(default_factory=dict)
    processed_findings: list[str] = field(default_factory=list)
    false_positive_calibration: list[dict[str, Any]] = field(default_factory=list)
