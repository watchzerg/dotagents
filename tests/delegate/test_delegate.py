"""验证 delegate.py 只在 worker 不可用时返回 unavailable、结果判定与防转包。

PATH 只含 git 和临时目录里的替身 agy；替身按 FAKE_<NAME> 环境变量模拟各种结果，
并把收到的 DOTAGENTS_DELEGATED 值记进调用日志。
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "skills/delegate/scripts/delegate.py"

FAKE = f"""#!{sys.executable}
import json, os, sys, time
name = os.path.basename(sys.argv[0])
mode = os.environ.get("FAKE_" + name.upper(), "ok")
with open(os.environ["CALLS"], "a") as f:
    f.write(f"{{name}} {{os.environ.get('DOTAGENTS_DELEGATED')}}\\n")
if mode == "slow":
    time.sleep(30)
if name == "agy" and mode in ("write_quota", "write_auth"):
    with open("partial.txt", "w") as f:
        f.write("partial")
    mode = mode.removeprefix("write_")
if name == "agy":
    result = {{
        "ok": ({{"status": "SUCCESS", "response": "agy done"}}, 0),
        "quota": ({{"status": "ERROR", "error": "You have exhausted your quota on this model."}}, 1),
        "auth": ({{"status": "ERROR", "error": "Authentication required."}}, 1),
        "denied": ({{"status": "ERROR", "error": "tool call denied"}}, 0),
        "fail": ({{"status": "ERROR", "error": "boom"}}, 1),
        "command": ({{"status": "ERROR", "response": "Authentication required", "error": "boom"}}, 1),
    }}[mode]
    print(json.dumps(result[0]))
    sys.exit(result[1])
"""


@pytest.fixture
def env(tmp_path: Path) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = shutil.which("git")
    assert git
    (bin_dir / "git").symlink_to(git)
    for name in ("agy",):
        fake = bin_dir / name
        fake.write_text(FAKE)
        fake.chmod(0o755)
    (tmp_path / "work").mkdir()
    (tmp_path / "task.md").write_text("do it")
    base = {k: v for k, v in os.environ.items() if k != "DOTAGENTS_DELEGATED"}
    return {
        **base,
        "PATH": str(bin_dir),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "TMPDIR": str(tmp_path),
        "CALLS": str(tmp_path / "calls.log"),
        "TMP": str(tmp_path),
    }


def delegate(env: dict, *extra: str, **modes: str) -> tuple[int, dict, list[str]]:
    env = {**env, **{f"FAKE_{k.upper()}": v for k, v in modes.items()}}
    tmp = Path(env["TMP"])
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "--cwd", str(tmp / "work"),
         "--prompt-file", str(tmp / "task.md"), *extra],
        env=env, capture_output=True, text=True,
    )  # fmt: skip
    calls = Path(env["CALLS"]).read_text().splitlines() if Path(env["CALLS"]).exists() else []
    return r.returncode, json.loads(r.stdout) if r.stdout else {}, calls


def results(out: dict) -> list[tuple[str, str]]:
    return [(a["worker"], a["result"]) for a in out["attempts"]]


def test_agy_runs_with_guard(env: dict) -> None:
    code, out, calls = delegate(env)
    assert (code, out["outcome"], out["worker"], out["message"]) == (0, "done", "agy", "agy done")
    assert calls == ["agy 1"]


@pytest.mark.parametrize("mode", ["quota", "auth"])
def test_quota_or_auth_is_unavailable(env: dict, mode: str) -> None:
    code, out, _ = delegate(env, agy=mode)
    assert (code, out["outcome"], out["worker"]) == (1, "unavailable", None)
    assert results(out) == [("agy", mode)]


def test_task_failure_does_not_fall_back(env: dict) -> None:
    code, out, calls = delegate(env, agy="fail")
    assert (code, out["outcome"], out["worker"]) == (1, "failed", "agy")
    assert "boom" in out["message"]
    assert calls == ["agy 1"]


@pytest.mark.parametrize("result", ["quota", "auth"])
def test_workspace_change_stops_fallback(env: dict, result: str) -> None:
    work = Path(env["TMP"]) / "work"
    subprocess.run(["git", "init", "-q"], cwd=work, env=env, check=True)
    code, out, calls = delegate(env, agy=f"write_{result}")
    assert (code, out["outcome"], out["worker"]) == (1, "failed", "agy")
    assert results(out) == [("agy", result)]
    assert out["message"].startswith("工作区已被修改，未降级：")
    assert calls == ["agy 1"]
    assert not (work / ".git/index").exists()
    assert not (Path(out["log_dir"]) / "index").exists()


def test_write_outside_git_is_still_unavailable(env: dict) -> None:
    code, out, _ = delegate(env, agy="write_quota")
    assert (Path(env["TMP"]) / "work/partial.txt").exists()
    assert (code, out["outcome"]) == (1, "unavailable")


def test_response_text_is_not_an_auth_error(env: dict) -> None:
    code, out, calls = delegate(env, agy="command")
    assert (code, out["outcome"]) == (1, "failed")
    assert calls == ["agy 1"]


def test_agy_error_status_with_exit_zero_is_failure(env: dict) -> None:
    code, out, _ = delegate(env, agy="denied")
    assert (code, out["outcome"], out["worker"]) == (1, "failed", "agy")


def test_missing_worker_is_unavailable(env: dict) -> None:
    (Path(env["PATH"]) / "agy").unlink()
    code, out, _ = delegate(env)
    assert (code, out["outcome"]) == (1, "unavailable")
    assert results(out) == [("agy", "missing")]


def test_timeout_stops_without_fallback(env: dict) -> None:
    code, out, calls = delegate(env, "--timeout", "1", agy="slow")
    assert (code, out["outcome"], out["worker"]) == (1, "timeout", "agy")
    assert calls == ["agy 1"]


def test_refuses_inside_a_worker(env: dict) -> None:
    code, out, calls = delegate({**env, "DOTAGENTS_DELEGATED": "1"})
    assert (code, out, calls) == (2, {}, [])
