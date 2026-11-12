"""deploy/aws/gorde-ephemeral.sh against stubbed aws, docker, IMDS and block-device tools."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "aws" / "gorde-ephemeral.sh"
GIB = 1024**3
VOLUME_ID = "vol-0abc123"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or os.name == "nt", reason="needs bash on a POSIX host"
)

STUBS = {
    # IMDS: the last argument is the URL.
    "curl": r"""
url="${@: -1}"
case "$url" in
  */api/token) echo tok ;;
  */meta-data/instance-id) echo i-0123 ;;
  */meta-data/placement/availability-zone) echo ap-southeast-2a ;;
  */tags/instance/gorde:job) [[ -n "${STUB_JOB:-}" ]] && echo "$STUB_JOB" || exit 22 ;;
  */tags/instance/gorde:command) [[ -n "${STUB_COMMAND:-}" ]] && echo "$STUB_COMMAND" || exit 22 ;;
  *) exit 22 ;;
esac
""",
    "aws": r"""
echo "aws $*" >>"$STUB_CALLS"
case "$1 $2" in
  "ssm get-parameter") printf 'jobs: {}\n' ;;
  "secretsmanager get-secret-value")
    id="$4"
    if [[ "$id" == *missing* ]]; then exit 255; fi
    if [[ "$id" == arn:* ]]; then echo '{"username":"admin","password":"s3cret"}'; else echo "plain-$id"; fi ;;
  "ec2 create-volume") echo "$STUB_VOLUME_ID" ;;
  "ec2 attach-volume") touch "$GORDE_DEVICE_DIR/nvme-Amazon_Elastic_Block_Store_${STUB_VOLUME_ID/-/}" ;;
esac
exit 0
""",
    "docker": r"""
echo "docker $*" >>"$STUB_CALLS"
[[ "$1" == run ]] || exit 0
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [[ "${args[i]}" == --env-file ]]; then
    cp "${args[i+1]}" "$STUB_DIR/env-copy"
    stat -c %a "${args[i+1]}" 2>/dev/null >"$STUB_DIR/env-mode" || stat -f %Lp "${args[i+1]}" >"$STUB_DIR/env-mode"
  fi
done
if [[ " $* " == *" plan "* ]]; then printf '%s\n' "$STUB_PLAN"; exit 0; fi
exit "${STUB_RUN_RC:-0}"
""",
    "shutdown": 'echo "shutdown $*" >>"$STUB_CALLS"',
    "mkfs.xfs": 'echo "mkfs.xfs $*" >>"$STUB_CALLS"',
    "mount": 'echo "mount $*" >>"$STUB_CALLS"',
    "chown": 'echo "chown $*" >>"$STUB_CALLS"',
    "sleep": "exit 0",
}


@dataclass
class Result:
    code: int
    calls: list[str]
    logs: list[dict[str, object]]
    stub_dir: Path

    def called(self, prefix: str) -> list[str]:
        return [c for c in self.calls if c.startswith(prefix)]

    def created_size(self) -> int | None:
        for c in self.called("aws ec2 create-volume"):
            parts = c.split()
            return int(parts[parts.index("--size") + 1])
        return None


def plan_json(estimated: int | None, staging: str = "always") -> str:
    return json.dumps({"estimated_bytes": estimated, "staging": staging, "job": "nightly"})


def run_script(
    tmp_path: Path,
    *,
    job: str | None = "nightly",
    command: str | None = None,
    plan: str = plan_json(100 * GIB),
    run_rc: int = 0,
    secrets: str = "",
    extra_env: dict[str, str] | None = None,
) -> Result:
    stub_dir = tmp_path / "stubs"
    bin_dir = stub_dir / "bin"
    bin_dir.mkdir(parents=True)
    for name, body in STUBS.items():
        p = bin_dir / name
        p.write_text("#!/usr/bin/env bash\n" + body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    devices = tmp_path / "dev"
    devices.mkdir()
    calls = stub_dir / "calls"
    calls.touch()
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "STUB_CALLS": str(calls),
        "STUB_DIR": str(stub_dir),
        "STUB_JOB": job or "",
        "STUB_COMMAND": command or "",
        "STUB_PLAN": plan,
        "STUB_RUN_RC": str(run_rc),
        "STUB_VOLUME_ID": VOLUME_ID,
        "GORDE_IMAGE": "ghcr.io/metaphor-cloud/gorde:1.0.0",
        "GORDE_CONFIG_PARAMETER": "/example/gorde/config",
        "GORDE_LOG_GROUP": "/example/gorde",
        "GORDE_SECRETS": secrets,
        "GORDE_DEVICE_DIR": str(devices),
        "GORDE_WORK_DIR": str(tmp_path / "work"),
        "GORDE_RUNTIME_DIR": str(tmp_path / "run"),
        **(extra_env or {}),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False, timeout=60
    )
    logs = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
    return Result(proc.returncode, calls.read_text().splitlines(), logs, stub_dir)


def reasons(r: Result) -> list[object]:
    return [log["data"].get("reason") for log in r.logs if isinstance(log["data"], dict)]


def test_run_sizes_the_volume_from_the_plan_and_powers_off(tmp_path: Path) -> None:
    r = run_script(tmp_path, plan=plan_json(100 * GIB))
    assert r.code == 0, r.logs
    # 100 GiB * 150% + 20 GiB headroom
    assert r.created_size() == 170
    runs = [c for c in r.called("docker run") if " plan " not in c]
    assert len(runs) == 1
    assert runs[0].endswith("--log-format json run nightly")
    assert "awslogs-stream=nightly/i-0123/gorde" in runs[0]
    assert "TMPDIR=/work" in runs[0]
    assert r.called("aws ec2 modify-instance-attribute")
    assert r.called("mount ")
    assert r.calls[-1] == "shutdown -h now"
    assert r.logs[-1]["message"] == "runner finished"


def test_volume_rounds_up_partial_gibibytes(tmp_path: Path) -> None:
    r = run_script(tmp_path, plan=plan_json(1))
    assert r.created_size() == 21


def test_streamed_job_and_missing_estimate_use_the_default_size(tmp_path: Path) -> None:
    streamed = run_script(tmp_path / "a", plan=plan_json(500 * GIB, staging="never"))
    assert streamed.created_size() == 50
    unknown = run_script(tmp_path / "b", plan=plan_json(None))
    assert unknown.created_size() == 50


@pytest.mark.parametrize(
    ("command", "argv"),
    [
        ("prune", "prune nightly"),
        ("check", "check nightly --read-data-subset 5%"),
        ("init", "init nightly"),
    ],
)
def test_maintenance_commands_skip_the_plan(tmp_path: Path, command: str, argv: str) -> None:
    r = run_script(tmp_path, command=command)
    assert r.code == 0
    assert not [c for c in r.called("docker run") if " plan " in c]
    assert r.created_size() == 50
    assert r.called("docker run")[-1].endswith(argv)


def test_estimate_over_the_cap_fails_before_creating_a_volume(tmp_path: Path) -> None:
    r = run_script(tmp_path, plan=plan_json(5000 * GIB))
    assert r.code == 1
    assert r.created_size() is None
    assert "volume_too_large" in reasons(r)
    assert r.calls[-1] == "shutdown -h now"


def test_gorde_failure_is_the_exit_code_and_still_powers_off(tmp_path: Path) -> None:
    r = run_script(tmp_path, run_rc=2)
    assert r.code == 2
    assert r.logs[-1]["level"] == "error"
    assert r.logs[-1]["data"] == {"exit_code": 2, "reason": "gorde_exit_2"}
    assert r.calls[-1] == "shutdown -h now"


def test_missing_job_tag_fails_closed(tmp_path: Path) -> None:
    r = run_script(tmp_path, job=None)
    assert r.code == 1
    assert "job_tag_missing" in reasons(r)
    assert not r.called("docker")
    assert r.calls[-1] == "shutdown -h now"


def test_unsupported_command_fails_closed(tmp_path: Path) -> None:
    r = run_script(tmp_path, command="restore")
    assert r.code == 1
    assert "command_unsupported" in reasons(r)


def test_secrets_become_a_private_env_file(tmp_path: Path) -> None:
    arn = "arn:aws:secretsmanager:ap-southeast-2:123456789012:secret:/example/db-AbCdEf"
    r = run_script(tmp_path, secrets=f"MYSQL_PASSWORD={arn}:password RESTIC_PASSWORD=restic-key")
    assert r.code == 0, r.logs
    env_file = (r.stub_dir / "env-copy").read_text().splitlines()
    assert env_file == ["MYSQL_PASSWORD=s3cret", "RESTIC_PASSWORD=plain-restic-key"]
    assert (r.stub_dir / "env-mode").read_text().strip() == "600"
    # Secret values never reach the logs or the recorded command lines.
    assert "s3cret" not in json.dumps(r.logs)
    assert not any("s3cret" in c for c in r.calls)
    assert not (tmp_path / "run").exists()


def test_unreadable_secret_fails_before_any_volume(tmp_path: Path) -> None:
    r = run_script(tmp_path, secrets="DB=missing-secret")
    assert r.code == 1
    assert "secret_unreadable" in reasons(r)
    assert r.created_size() is None
