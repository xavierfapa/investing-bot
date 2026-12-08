"""Strategy registry.

To add a strategy: create a module in `investbot/strategy/`, subclass
`Strategy`, decorate it with `@register`, and reference its `name` in the
YAML. Nothing else in the codebase needs to change.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Any

from pydantic import ValidationError

from investbot.strategy.base import Strategy, StrategyParams

_REGISTRY: dict[str, type[Strategy]] = {}
_DISCOVERED = False

# Modules in the package that are infrastructure, not strategies.
_NON_STRATEGY_MODULES = {"base", "registry"}


class StrategyConfigError(ValueError):
    pass


def register(cls: type[Strategy]) -> type[Strategy]:
    name = getattr(cls, "name", None)
    if not name or not isinstance(name, str):
        raise TypeError(f"{cls.__qualname__} must define a non-empty class attribute `name`")
    params_cls = getattr(cls, "Params", None)
    if not (isinstance(params_cls, type) and issubclass(params_cls, StrategyParams)):
        raise TypeError(f"{cls.__qualname__}.Params must subclass StrategyParams")
    existing = _REGISTRY.get(name)
    if existing is not None and existing is not cls:
        raise ValueError(f"Strategy name {name!r} already registered by {existing.__qualname__}")
    _REGISTRY[name] = cls
    return cls


def _discover() -> None:
    """Import every module of the strategy package so their @register runs."""
    global _DISCOVERED
    if _DISCOVERED:
        return
    import investbot.strategy as pkg

    for mod in pkgutil.iter_modules(pkg.__path__):
        if mod.name not in _NON_STRATEGY_MODULES and not mod.name.startswith("_"):
            importlib.import_module(f"{pkg.__name__}.{mod.name}")
    _DISCOVERED = True


def available() -> list[str]:
    _discover()
    return sorted(_REGISTRY)


def get_class(name: str) -> type[Strategy]:
    _discover()
    try:
        return _REGISTRY[name]
    except KeyError:
        raise StrategyConfigError(
            f"Unknown strategy {name!r}. Available: {', '.join(available()) or '(none)'}"
        ) from None


def validate_params(name: str, params: dict[str, Any]) -> StrategyParams:
    cls = get_class(name)
    try:
        return cls.Params(**(params or {}))
    except ValidationError as exc:
        raise StrategyConfigError(f"Invalid params for strategy {name!r}:\n{exc}") from exc


def build(name: str, params: dict[str, Any]) -> Strategy:
    return get_class(name)(validate_params(name, params))
