"""在临时目录中用 ffmpeg 现场生成小视频并人为损坏，验证各判定、跳过规则与续扫。

需要 PATH 上的 ffmpeg（含 libx264 与 aac 编码器）。
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / ".agents/skills/scan-media-integrity/scripts/scan_media_integrity.py"
)
INTERVAL_KIB = 64
BLOCK = 256 << 10


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", *args], check=True)


def overwrite(src: Path, dst: Path, offset: int, data: bytes) -> None:
    shutil.copyfile(src, dst)
    with dst.open("r+b") as f:
        f.seek(offset)
        f.write(data)


def mid_block(path: Path) -> int:
    """文件中部按 64 KiB 对齐的位置。"""
    return (path.stat().st_size // 2) // (INTERVAL_KIB << 10) * (INTERVAL_KIB << 10)


def run_scan(root: Path, out: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-I",
            SCRIPT,
            "scan",
            root,
            "--out",
            out,
            "--interval-kib",
            str(INTERVAL_KIB),
        ],
        capture_output=True,
        text=True,
        check=True,
    )


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture(scope="module")
def library(tmp_path_factory: pytest.TempPathFactory) -> Path:
    src = tmp_path_factory.mktemp("src")
    root = tmp_path_factory.mktemp("lib")
    base = src / "base.mp4"
    ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", "8", "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "3M", "-g", "25",
        "-c:a", "aac", "-shortest", str(base),
    )  # fmt: skip
    ffmpeg("-i", str(base), "-c", "copy", str(src / "base.mkv"))
    ffmpeg("-i", str(base), "-c", "copy", str(src / "base.ts"))
    ffmpeg("-i", str(base), "-c", "copy", "-movflags", "+faststart", str(src / "fast.mp4"))

    for ext in ("mp4", "mkv", "ts"):
        b = src / f"base.{ext}"
        shutil.copyfile(b, root / f"clean.{ext}")
        overwrite(b, root / f"random.{ext}", mid_block(b), os.urandom(BLOCK))
    mp4 = src / "base.mp4"
    overwrite(mp4, root / "zero.mp4", mid_block(mp4), bytes(BLOCK))

    # moov 在文件尾：把 stsz 的条目数加一，盒子长度与条目数不再一致
    data = bytearray(mp4.read_bytes())
    k = data.rfind(b"stsz") + 4 + 8
    data[k : k + 4] = (int.from_bytes(data[k : k + 4]) + 1).to_bytes(4)
    (root / "sub").mkdir()
    (root / "sub" / "broken-moov.mp4").write_bytes(data)

    fast = (src / "fast.mp4").read_bytes()
    (root / "truncated.mp4").write_bytes(fast[: len(fast) * 6 // 10])
    shutil.copyfile(src / "base.mkv", root / "really-mkv.mp4")
    shutil.copyfile(mp4, root / "skipped.avi")
    shutil.copyfile(mp4, root / ".hidden.mp4")
    return root


@pytest.fixture(scope="module")
def results(library: Path, tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict]:
    out = tmp_path_factory.mktemp("out") / "results.jsonl"
    run_scan(library, out)
    return {r["path"]: r for r in read_jsonl(out)}


def test_verdicts(results: dict[str, dict]) -> None:
    verdicts = {path: r["verdict"] for path, r in results.items()}
    assert verdicts == {
        "clean.mp4": "ok",
        "clean.mkv": "ok",
        "clean.ts": "ok",
        "random.mp4": "corrupt",
        "random.mkv": "corrupt",
        "random.ts": "corrupt",
        "zero.mp4": "corrupt",
        "sub/broken-moov.mp4": "unreadable",
        "truncated.mp4": "truncated",
        "really-mkv.mp4": "unsupported",
    }  # 白名单外的 .avi 与隐藏文件不记录


def test_corrupt_range_covers_damaged_block(results: dict[str, dict], library: Path) -> None:
    for name in ("random.mp4", "random.mkv", "random.ts", "zero.mp4"):
        start = mid_block(library / name)
        ranges = results[name]["ranges"]
        assert any(g["start"] <= start + BLOCK and start <= g["end"] for g in ranges), name
        assert any(g["decode_errors"] for g in ranges), name
    assert all(g["zero"] for g in results["zero.mp4"]["ranges"])
    assert not any(g["zero"] for g in results["random.mp4"]["ranges"])


def test_resume_skips_unchanged_and_rescans_changed(library: Path, tmp_path: Path) -> None:
    out = tmp_path / "results.jsonl"
    run_scan(library, out)
    first = read_jsonl(out)
    with out.open("a", encoding="utf-8") as f:
        f.write('{"path": "clean.mp4", "trunc')  # 模拟中断写入的末行

    run_scan(library, out)
    assert len(out.read_text(encoding="utf-8").splitlines()) == len(first) + 1

    target = library / "clean.ts"
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    proc = run_scan(library, out)
    assert "1 to scan" in proc.stderr
    assert read_jsonl_last(out)["path"] == "clean.ts"

    report = subprocess.run(
        [sys.executable, "-I", SCRIPT, "report", out], capture_output=True, text=True, check=True
    )
    assert "corrupt=4" in report.stdout and "random.mkv" in report.stdout


def read_jsonl_last(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
