"""Driver registry: built-ins plus the `gorde.sources` entry-point group."""

from __future__ import annotations

from importlib.metadata import entry_points

from gorde.core.errors import ConfigError
from gorde.sources.base import SourceDriver

_BUILTIN: dict[str, str] = {
    "sqlite": "gorde.sources.sqlite.driver:SQLiteDriver",
    "postgres": "gorde.sources.postgres.driver:PostgresDriver",
    "mysql": "gorde.sources.mysql.driver:MySQLDriver",
    "mssql": "gorde.sources.mssql.driver:MSSQLDriver",
}
_registry: dict[str, type[SourceDriver]] = {}
_loaded = False


def register(driver: type[SourceDriver]) -> type[SourceDriver]:
    _registry[driver.engine] = driver
    return driver


def _load() -> None:
    global _loaded
    if _loaded:
        return
    for name, target in _BUILTIN.items():
        if name in _registry:
            continue
        module, _, attr = target.partition(":")
        mod = __import__(module, fromlist=[attr])
        register(getattr(mod, attr))
    for ep in entry_points(group="gorde.sources"):
        if ep.name in _registry:
            continue
        cls = ep.load()
        if isinstance(cls, type) and issubclass(cls, SourceDriver):
            register(cls)
    _loaded = True


def available_engines() -> list[str]:
    _load()
    return sorted(_registry)


def get_driver_class(engine: str) -> type[SourceDriver]:
    _load()
    try:
        return _registry[engine]
    except KeyError:
        raise ConfigError(
            f"unknown engine {engine!r}; available: {', '.join(available_engines()) or 'none'}",
            reason="unknown_engine",
            engine=engine,
        ) from None
