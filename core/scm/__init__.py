"""Provider registry and dynamic plugin loader for SCMAdapter implementations."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Any

from core.config_schema import SCMConfig
from core.scm.base import SCMAdapter, SCMError

ProviderFactory = str | type[SCMAdapter] | Callable[..., SCMAdapter]

_PROVIDER_REGISTRY: dict[str, ProviderFactory] = {
    "github": "core.scm.github:GitHubAdapter",
}

__all__ = [
    "SCMAdapter",
    "SCMError",
    "load_adapter",
    "register_provider",
]


def _normalize_provider_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Provider name must be a non-empty string")
    return name.strip().lower()


def register_provider(name: str, factory: ProviderFactory) -> None:
    """Register an SCM provider name to a ``module:Class`` spec or adapter factory."""
    key = _normalize_provider_name(name)
    if isinstance(factory, str):
        _parse_plugin_spec(factory)
    elif isinstance(factory, type):
        if not issubclass(factory, SCMAdapter):
            raise TypeError("factory class must be a subclass of SCMAdapter")
    elif not callable(factory):
        raise TypeError("factory must be a 'module:Class' string, SCMAdapter subclass, or callable")
    _PROVIDER_REGISTRY[key] = factory


def _parse_plugin_spec(spec: str) -> tuple[str, str]:
    if not isinstance(spec, str) or ":" not in spec:
        raise ValueError(
            f"Invalid plugin specification {spec!r}; expected 'package.module:ClassName'"
        )
    module_name, attr_name = spec.split(":", 1)
    module_name = module_name.strip()
    attr_name = attr_name.strip()
    if (
        not module_name
        or not attr_name
        or ":" in attr_name
        or not all(part.isidentifier() for part in module_name.split("."))
        or not attr_name.isidentifier()
    ):
        raise ValueError(
            f"Invalid plugin specification {spec!r}; expected 'package.module:ClassName'"
        )
    return module_name, attr_name


def _load_class_from_spec(spec: str) -> type[SCMAdapter]:
    module_name, attr_name = _parse_plugin_spec(spec)
    module = importlib.import_module(module_name)
    if not hasattr(module, attr_name):
        raise ImportError(f"Module {module_name!r} has no attribute {attr_name!r}")
    cls = getattr(module, attr_name)
    if not isinstance(cls, type) or not issubclass(cls, SCMAdapter):
        raise TypeError(
            f"Plugin target {spec!r} must be a subclass of SCMAdapter, got {cls!r}"
        )
    return cls


def load_adapter(scm_config: SCMConfig, repo_root: str) -> SCMAdapter:
    """Instantiate an ``SCMAdapter`` from ``scm_config.plugin_module`` or provider registry."""
    options: dict[str, Any] = dict(scm_config.options or {})

    if scm_config.plugin_module:
        cls = _load_class_from_spec(scm_config.plugin_module)
        return cls(repo_root=repo_root, options=options)

    provider_key = _normalize_provider_name(scm_config.provider)
    if provider_key not in _PROVIDER_REGISTRY:
        raise ValueError(f"Unknown SCM provider: {scm_config.provider!r}")

    factory = _PROVIDER_REGISTRY[provider_key]
    if isinstance(factory, str):
        cls = _load_class_from_spec(factory)
        return cls(repo_root=repo_root, options=options)

    if isinstance(factory, type):
        if not issubclass(factory, SCMAdapter):
            raise TypeError(f"Registered provider {provider_key!r} is not an SCMAdapter subclass")
        return factory(repo_root=repo_root, options=options)

    adapter = factory(repo_root=repo_root, options=options)
    if not isinstance(adapter, SCMAdapter):
        raise TypeError(
            f"Provider factory for {provider_key!r} must return SCMAdapter, got {type(adapter).__name__}"
        )
    return adapter
