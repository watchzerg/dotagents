"""验证 delegate.py 的降级顺序、只在 worker 不可用时降级、结果判定与防转包。

PATH 只含临时目录里的替身 codex、agy、grok；替身按 FAKE_<NAME> 环境变量模拟各种结果，
并把收到的 DOTAGENTS_DELEGATED 值记进调用日志。
"""

import json
import os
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
