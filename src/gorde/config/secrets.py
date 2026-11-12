"""Secret references: `env:VAR`, `file:/path`, `exec:command`, `keyring:service/user`.

An inline value is accepted, with a warning at resolve time, never silently.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from gorde.core.errors import ConfigError
from gorde.core.logging import log

Scheme = Literal["env", "file", "exec", "keyring", "inline"]
_SCHEMES = ("env", "file", "exec", "keyring")


class SecretRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scheme: Scheme
    value: str

    @model_validator(mode="before")
    @classmethod
    def _from_string(cls, data: Any) -> Any:
        if isinstance(data, str):
            for scheme in _SCHEMES:
                prefix = scheme + ":"
                if data.startswith(prefix):
                    body = data[len(prefix) :]
                    if not body:
                        raise ValueError(f"empty {scheme} secret reference")
                    return {"scheme": scheme, "value": body}
            return {"scheme": "inline", "value": data}
        return data

    def __repr__(self) -> str:
        return f"SecretRef({self.scheme}:***)"

    __str__ = __repr__

    def resolve(self) -> str:
        if self.scheme == "inline":
            log.warn(
                "inline secret in config; use env:, file:, exec: or keyring:",
                reason="inline_secret",
            )
            return self.value
        if self.scheme == "env":
            val = os.environ.get(self.value)
            if val is None:
                raise ConfigError(
                    f"environment variable {self.value} is not set",
                    reason="secret_env_missing",
                    variable=self.value,
                )
            return val
        if self.scheme == "file":
            path = Path(self.value).expanduser()
            try:
                return path.read_text(encoding="utf-8").rstrip("\r\n")
            except OSError as e:
                raise ConfigError(
                    f"cannot read secret file {path}: {e.strerror}",
                    reason="secret_file_unreadable",
                    path=str(path),
                ) from e
        if self.scheme == "exec":
            try:
                proc = subprocess.run(
                    shlex.split(self.value),
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                raise ConfigError(
                    f"secret command failed to run: {e}", reason="secret_exec_failed"
                ) from e
            if proc.returncode != 0:
                raise ConfigError(
                    f"secret command exited {proc.returncode}: {proc.stderr.strip()[:200]}",
                    reason="secret_exec_failed",
                    exit_code=proc.returncode,
                )
            return proc.stdout.rstrip("\r\n")
        if self.scheme == "keyring":
            service, sep, user = self.value.partition("/")
            if not sep or not user:
                raise ConfigError(
                    "keyring reference must be keyring:service/user",
                    reason="secret_keyring_invalid",
                )
            try:
                import keyring
            except ImportError as e:
                raise ConfigError(
                    "keyring secret reference requires `pip install gorde[keyring]`",
                    reason="secret_keyring_unavailable",
                ) from e
            val = keyring.get_password(service, user)
            if val is None:
                raise ConfigError(
                    f"no keyring entry for {service}/{user}",
                    reason="secret_keyring_missing",
                    service=service,
                    user=user,
                )
            return str(val)
        raise ConfigError(f"unknown secret scheme {self.scheme}", reason="secret_scheme_unknown")
