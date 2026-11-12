"""Generate docs/capabilities.md and docs/config.md from the code, so they cannot drift.

uv run python scripts/gen_docs.py            # write
uv run python scripts/gen_docs.py --check    # exit 1 if the files differ
"""

from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel

from gorde.config.models import (
    BeaconConfig,
    Config,
    JobConfig,
    RepositoryConfig,
    RestoreVerifyConfig,
    RetentionConfig,
    ScratchInstanceConfig,
    SourceConfig,
    VerifyConfig,
)
from gorde.sources.registry import available_engines, get_driver_class

ROOT = Path(__file__).resolve().parent.parent
CAPABILITY_ROWS = [
    ("dump_formats", "Dump formats"),
    ("supports_online", "Online backup"),
    ("supports_offline", "Cold / offline"),
    ("supports_stream", "Stream (no staging)"),
    ("supports_incremental", "Incremental / log shipping"),
    ("supports_pitr", "Point-in-time restore"),
    ("granularity", "Granularity"),
    ("requires_local_execution", "Requires local execution"),
    ("requires_superuser", "Requires superuser"),
    ("verification_level", "Verification without restore"),
    ("client_tools", "Client tools"),
]


def _cell(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict):
        return ", ".join(f"`{k}` {v}" for k, v in value.items()) or "none"
    if isinstance(value, list | tuple):
        return ", ".join(f"`{v}`" for v in value)
    if isinstance(value, int):
        return {0: "none", 1: "sha256", 2: "engine-level"}.get(value, str(value))
    return str(value)


def capabilities_md() -> str:
    engines = [e for e in available_engines() if e != "fake"]
    caps = {e: get_driver_class(e).capabilities.as_dict() for e in engines}
    lines = [
        "# Engine capability matrix",
        "",
        "Generated from each driver's declared capabilities by `scripts/gen_docs.py`; a test fails",
        "when this file and the code disagree. Declared, not discovered: `gorde plan` reports these",
        "before a job runs. Source options can narrow them (a `wal` or `binlog` job cannot stream).",
        "",
        "| Capability | " + " | ".join(engines) + " |",
        "| --- | " + " | ".join("---" for _ in engines) + " |",
    ]
    lines += [
        f"| {label} | " + " | ".join(_cell(caps[e][key]) for e in engines) + " |"
        for key, label in CAPABILITY_ROWS
    ]
    lines += [
        "",
        "Verification levels: 1 = sha256 recorded at dump time; 2 = an engine-level structural check",
        "(`pg_restore --list`, `RESTORE VERIFYONLY WITH CHECKSUM`, `PRAGMA integrity_check`, tar",
        "listing for base backups). MySQL logical dumps have no level 2: SQL text can only be verified",
        "by executing it, which is `gorde verify --restore` (level 3) for every engine.",
        "",
    ]
    return "\n".join(lines)


def _type_name(annotation: Any) -> str:
    # typing.Union prints as `Union[a, b]` before 3.14 and `a | b` from 3.14; render it one way.
    if get_origin(annotation) in (Union, types.UnionType):
        return " | ".join(_type_name(arg) for arg in get_args(annotation))
    if annotation is type(None):
        return "None"
    text = (
        str(annotation)
        .replace("typing.", "")
        .replace("pathlib._local.", "")  # 3.13 only
        .replace("pathlib.", "")
        .replace("gorde.config.models.", "")
        .replace("gorde.config.secrets.", "")
    )
    return text.replace("<class '", "").replace("'>", "")


def _model_section(title: str, model: type[BaseModel], note: str = "") -> list[str]:
    lines = [f"## {title}", ""]
    if note:
        lines += [note, ""]
    lines += ["| Key | Type | Default | Meaning |", "| --- | --- | --- | --- |"]
    for name, field in model.model_fields.items():
        default = (
            field.get_default(call_default_factory=True) if not field.is_required() else "required"
        )
        if isinstance(default, BaseModel):
            default = "see below"
        if isinstance(default, Path):
            # environment-independent: the default lives under the system temp dir
            default = str(default).replace(tempfile.gettempdir(), "$TMPDIR").replace("\\", "/")
        if isinstance(default, str) and default not in ("required", "see below"):
            default = f"`{default}`"
        if isinstance(default, list | dict):
            default = "`{}`" if default == {} else (f"`{default}`" if default else "`[]`")
        if default is None:
            default = "none"
        desc = (field.description or "").replace("\n", " ").replace("|", "\\|")
        key = field.alias or name
        lines.append(f"| `{key}` | `{_type_name(field.annotation)}` | {default} | {desc} |")
    lines.append("")
    return lines


def config_md() -> str:
    lines = [
        "# Configuration reference",
        "",
        "Generated from the pydantic models by `scripts/gen_docs.py`. Every mapping is strict: an",
        "unknown key is a config error naming the key, because a typo in a backup config silently",
        "disables something.",
        "",
        "Secret references: `env:VAR`, `file:/path`, `exec:command`, `keyring:service/user`. A bare",
        "value is accepted as an inline secret and logged as a warning.",
        "",
    ]
    lines += _model_section(
        "Top level",
        Config,
        "`sources.<name>` entries are validated by the engine named in their `engine` key; see the per-engine sections.",
    )
    lines += _model_section("Repository (`repositories.<name>`)", RepositoryConfig)
    lines += _model_section("Job (`jobs.<name>`)", JobConfig)
    lines += _model_section(
        "Retention (`jobs.<name>.retention`)",
        RetentionConfig,
        "Maps to `restic forget --keep-*`. Empty retention makes `prune` refuse.",
    )
    lines += _model_section("Verification (`jobs.<name>.verify`)", VerifyConfig)
    lines += _model_section(
        "Restore verification (`jobs.<name>.verify.restore`)", RestoreVerifyConfig
    )
    lines += _model_section(
        "Scratch instance (`jobs.<name>.verify.restore.instance`)", ScratchInstanceConfig
    )
    lines += _model_section("Beacon (`jobs.<name>.beacon`)", BeaconConfig)
    lines += _model_section("Source, common keys", SourceConfig)
    for engine in (e for e in available_engines() if e != "fake"):
        model = get_driver_class(engine).config_model
        common = set(SourceConfig.model_fields)
        lines.append(f"## Source: `{engine}`")
        lines.append("")
        lines += ["| Key | Type | Default | Meaning |", "| --- | --- | --- | --- |"]
        for name, field in model.model_fields.items():
            if name in common and name != "engine":
                continue
            default = (
                field.get_default(call_default_factory=True)
                if not field.is_required()
                else "required"
            )
            if isinstance(default, str) and default != "required":
                default = f"`{default}`"
            if default is None:
                default = "none"
            if isinstance(default, list | dict):
                default = "`[]`" if not default else f"`{default}`"
            desc = (field.description or "").replace("\n", " ").replace("|", "\\|")
            lines.append(
                f"| `{field.alias or name}` | `{_type_name(field.annotation)}` | {default} | {desc} |"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    outputs = {
        ROOT / "docs" / "capabilities.md": capabilities_md(),
        ROOT / "docs" / "config.md": config_md(),
    }
    check = "--check" in argv
    stale = []
    for path, content in outputs.items():
        if check:
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                stale.append(str(path.relative_to(ROOT)))
        else:
            path.write_text(content, encoding="utf-8")
    if stale:
        sys.stderr.write(
            "stale generated docs: " + ", ".join(stale) + " (run scripts/gen_docs.py)\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
