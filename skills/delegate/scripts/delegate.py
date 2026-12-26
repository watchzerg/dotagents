#!/usr/bin/env python3
"""把一个执行任务交给本机的外部 CLI agent（worker），目前只有 agy。

worker 不可用（未安装、配额耗尽、未登录）时换下一个，都不可用则返回 unavailable；任务失败或超时直接返回，不重跑。
只在错误信息中识别配额和登录问题。若 Git 快照显示工作区已变化，直接返回失败。
stdout 输出一个 JSON 汇总，worker 的原始输出写进日志目录。
退出码：0 有 worker 完成任务；1 任务失败、超时或全部 worker 不可用；2 参数错误或在 worker 内被调用。
"""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

# 防止层层转包：worker 进程及其子进程都带这个变量。
GUARD_ENV = "DOTAGENTS_DELEGATED"


@dataclass
class Run:
    returncode: int
    stdout: str
    stderr: str


@dataclass
class Worker:
    name: str
    quota_markers: tuple[str, ...]
    auth_markers: tuple[str, ...]

    def command(self, cwd: Path, prompt_file: Path, timeout: int) -> list[str]:
        raise NotImplementedError

    def error_text(self, run: Run) -> str:
        raise NotImplementedError

    def done_message(self, run: Run) -> str | None:
        """任务完成时返回 worker 的最后回复，否则返回 None。"""
        raise NotImplementedError


class Agy(Worker):
    def error_text(self, run):
        return run.stderr + "\n" + str(parse_json(run.stdout).get("error", ""))

    def command(self, cwd, prompt_file, timeout):
        # agy 没有 --cwd，由调用方以 cwd 启动；stdin 传 prompt 不可靠，只能作为参数。
        return [
            "agy", "-p", prompt_file.read_text(), "--dangerously-skip-permissions",
            "--output-format", "json", "--print-timeout", f"{timeout}s",
        ]  # fmt: skip

    def done_message(self, run):
        # 权限被拒时退出码仍为 0，必须看 status。
        data = parse_json(run.stdout)
        if run.returncode != 0 or data.get("status") != "SUCCESS":
            return None
        return str(data.get("response", ""))


# 顺序即优先级。识别文案来自源码与程序字符串，见 docs/skills/delegate/research.md。
WORKERS: list[Worker] = [
    Agy(
        "agy",
        quota_markers=("exhausted your quota", "resource_exhausted", "prepaid balance"),
        auth_markers=("authentication required", "authentication expired"),
    ),
]


def parse_json(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def classify(worker: Worker, run: Run) -> str:
    """把失败的运行分为 quota、auth 或 failed。只对已判定未完成的运行调用。"""
    text = worker.error_text(run).replace("’", "'").lower()
    if any(m in text for m in worker.quota_markers):
        return "quota"
    if any(m in text for m in worker.auth_markers):
        return "auth"
    return "failed"


def execute(cmd: list[str], cwd: Path, timeout: int) -> Run | None:
    """运行 worker；超时时杀掉整个进程组并返回 None。"""
    env = {**os.environ, GUARD_ENV: "1"}
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return None
    return Run(proc.returncode, out, err)


def write_log(log_dir: Path, name: str, cmd: list[str], run: Run | None) -> None:
    lines = [f"$ {' '.join(cmd)}"]
    if run is None:
        lines.append("[timeout]")
    else:
        lines += [f"[exit {run.returncode}]", "[stdout]", run.stdout, "[stderr]", run.stderr]
    (log_dir / f"{name}.log").write_text("\n".join(lines))


def snapshot(cwd: Path, log_dir: Path) -> str | None:
    """用临时索引计算整个工作树的哈希，不改动用户的暂存区。"""
    index = log_dir / "index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}

    def git(directory: Path, *args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=directory, env=env, stderr=subprocess.DEVNULL, text=True
        ).removesuffix("\n")

    try:
        root = Path(git(cwd, "rev-parse", "--show-toplevel"))
        git(root, "add", "-A")
        return git(root, "write-tree")
    except OSError, subprocess.CalledProcessError:
        return None
    finally:
        index.unlink(missing_ok=True)


def delegate(cwd: Path, prompt_file: Path, timeout: int, log_dir: Path) -> dict:
    attempts = []
    for worker in WORKERS:
        if shutil.which(worker.name) is None:
            attempts.append({"worker": worker.name, "result": "missing"})
            continue
        cmd = worker.command(cwd, prompt_file, timeout)
        before = snapshot(cwd, log_dir)
        run = execute(cmd, cwd, timeout)
        after = snapshot(cwd, log_dir)
        write_log(log_dir, worker.name, cmd, run)
        if run is None:
            attempts.append({"worker": worker.name, "result": "timeout"})
            return summary("timeout", worker.name, "", attempts, log_dir)
        message = worker.done_message(run)
        if message is not None:
            attempts.append({"worker": worker.name, "result": "done"})
            return summary("done", worker.name, message, attempts, log_dir)
        result = classify(worker, run)
        attempts.append({"worker": worker.name, "result": result})
        tail = (run.stderr.strip() or run.stdout.strip())[-2000:]
        if result == "failed":
            return summary("failed", worker.name, tail, attempts, log_dir)
        if before is not None and after is not None and before != after:
            tail = "工作区已被修改，未降级：" + tail
            return summary("failed", worker.name, tail, attempts, log_dir)
    return summary("unavailable", None, "", attempts, log_dir)


def summary(outcome: str, worker: str | None, message: str, attempts: list, log_dir: Path):
    return {
        "outcome": outcome,
        "worker": worker,
        "message": message,
        "attempts": attempts,
        "log_dir": str(log_dir),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cwd", required=True, type=Path, help="worker 的工作目录")
    parser.add_argument("--prompt-file", required=True, type=Path, help="任务说明文件")
    parser.add_argument("--timeout", type=int, default=1800, help="单个 worker 的超时秒数")
    args = parser.parse_args()

    if os.environ.get(GUARD_ENV):
        print(f"错误：{GUARD_ENV} 已设置，当前进程是被委派的 worker，不再转派。", file=sys.stderr)
        return 2
    cwd = args.cwd.expanduser().resolve()
    prompt_file = args.prompt_file.expanduser().resolve()
    if not cwd.is_dir() or not prompt_file.is_file():
        print("错误：--cwd 必须是目录，--prompt-file 必须是文件。", file=sys.stderr)
        return 2

    log_dir = Path(tempfile.mkdtemp(prefix="delegate-"))
    result = delegate(cwd, prompt_file, args.timeout, log_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["outcome"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
