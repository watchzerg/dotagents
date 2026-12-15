"""验证 delegate.py 的降级顺序、只在 worker 不可用时降级、结果判定与防转包。

PATH 只含 git 和临时目录里的替身 codex、agy、grok；替身按 FAKE_<NAME> 环境变量模拟各种结果，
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
if name == "codex":
    with open(os.environ["ARGV"], "w") as f:
        json.dump(sys.argv, f)
    if mode in ("write_quota", "write_auth"):
        with open("partial.txt", "w") as f:
            f.write("partial")
        if mode == "write_auth":
            print(json.dumps({{"type": "error", "message": "401 Unauthorized"}}))
            sys.exit(1)
        mode = "quota"
    if mode == "command":
        item = {{"type": "command_execution", "aggregated_output": "401 Unauthorized"}}
        print(json.dumps({{"type": "item.completed", "item": item}}))
        mode = "fail"
    if mode == "turn_failed":
        print("not JSON")
        print(json.dumps({{"type": "turn.failed", "error": {{"message": "out of credits"}}}}))
        sys.exit(1)
    if mode == "ok":
        with open(sys.argv[sys.argv.index("-o") + 1], "w") as f:
            f.write("codex done")
        sys.exit(0)
    msg = {{"quota": "You\\u2019ve hit your usage limit. Try again later.", "fail": "boom"}}[mode]
    print(msg, file=sys.stderr)
    sys.exit(1)
if name == "agy":
    result = {{
        "ok": ({{"status": "SUCCESS", "response": "agy done"}}, 0),
        "quota": ({{"status": "ERROR", "error": "You have exhausted your quota on this model."}}, 1),
        "denied": ({{"status": "ERROR", "error": "tool call denied"}}, 0),
    }}[mode]
    print(json.dumps(result[0]))
    sys.exit(result[1])
if name == "grok":
    if mode == "auth":
        print(json.dumps({{"type": "error", "message": "unauthorized"}}))
        sys.exit(1)
    print(json.dumps({{"text": "grok done"}}))
"""


@pytest.fixture
def env(tmp_path: Path) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = shutil.which("git")
    assert git
    (bin_dir / "git").symlink_to(git)
    for name in ("codex", "agy", "grok"):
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
        "ARGV": str(tmp_path / "argv.json"),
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


def test_falls_back_in_order_on_quota_and_sets_guard(env: dict) -> None:
    code, out, calls = delegate(env, codex="quota", agy="quota")
    assert code == 0
    assert (out["outcome"], out["worker"], out["message"]) == ("done", "grok", "grok done")
    assert results(out) == [("codex", "quota"), ("agy", "quota"), ("grok", "done")]
    assert calls == ["codex 1", "agy 1", "grok 1"]


def test_first_available_worker_wins(env: dict) -> None:
    code, out, calls = delegate(env)
    assert (code, out["worker"], out["message"]) == (0, "codex", "codex done")
    assert calls == ["codex 1"]


def test_task_failure_does_not_fall_back(env: dict) -> None:
    code, out, calls = delegate(env, codex="fail")
    assert (code, out["outcome"], out["worker"]) == (1, "failed", "codex")
    assert "boom" in out["message"]
    assert calls == ["codex 1"]


@pytest.mark.parametrize("result", ["quota", "auth"])
def test_workspace_change_stops_fallback(env: dict, result: str) -> None:
    work = Path(env["TMP"]) / "work"
    subprocess.run(["git", "init", "-q"], cwd=work, env=env, check=True)
    code, out, calls = delegate(env, codex=f"write_{result}")
    assert (code, out["outcome"], out["worker"]) == (1, "failed", "codex")
    assert results(out) == [("codex", result)]
    assert out["message"].startswith("工作区已被修改，未降级：")
    assert calls == ["codex 1"]
    assert not (work / ".git/index").exists()
    assert not (Path(out["log_dir"]) / "index").exists()


def test_write_outside_git_still_falls_back(env: dict) -> None:
    code, out, calls = delegate(env, codex="write_quota")
    assert (Path(env["TMP"]) / "work/partial.txt").exists()
    assert (code, out["worker"]) == (0, "agy")
    assert calls == ["codex 1", "agy 1"]


def test_command_output_is_not_an_auth_error(env: dict) -> None:
    code, out, calls = delegate(env, codex="command")
    assert (code, out["outcome"], out["message"]) == (1, "failed", "boom")
    assert calls == ["codex 1"]


def test_turn_failed_quota_falls_back(env: dict) -> None:
    work = Path(env["TMP"]) / "work"
    subprocess.run(["git", "init", "-q"], cwd=work, env=env, check=True)
    code, out, _ = delegate(env, codex="turn_failed")
    assert code == 0
    assert results(out) == [("codex", "quota"), ("agy", "done")]


def test_read_only_sandbox(env: dict) -> None:
    code, out, _ = delegate(env, "--read-only")
    assert (code, out["worker"]) == (0, "codex")
    argv = json.loads(Path(env["ARGV"]).read_text())
    assert argv[argv.index("-s") + 1] == "read-only"


def test_agy_error_status_with_exit_zero_is_failure(env: dict) -> None:
    code, out, _ = delegate(env, codex="quota", agy="denied")
    assert (code, out["outcome"], out["worker"]) == (1, "failed", "agy")


def test_missing_and_unauthorized_workers_are_unavailable(env: dict) -> None:
    (Path(env["PATH"]) / "codex").unlink()
    code, out, _ = delegate(env, agy="quota", grok="auth")
    assert (code, out["outcome"]) == (1, "unavailable")
    assert results(out) == [("codex", "missing"), ("agy", "quota"), ("grok", "auth")]


def test_timeout_stops_without_fallback(env: dict) -> None:
    code, out, calls = delegate(env, "--timeout", "1", codex="slow")
    assert (code, out["outcome"], out["worker"]) == (1, "timeout", "codex")
    assert calls == ["codex 1"]


def test_refuses_inside_a_worker(env: dict) -> None:
    code, out, calls = delegate({**env, "DOTAGENTS_DELEGATED": "1"})
    assert (code, out, calls) == (2, {}, [])
