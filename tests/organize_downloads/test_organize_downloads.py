"""用虚拟下载目录验证分类结果和撤销。"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "skills/organize-downloads/scripts"
_spec = importlib.util.spec_from_file_location("organize_downloads_rules", SCRIPTS / "rules.py")
assert _spec is not None and _spec.loader is not None
rules = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rules
_spec.loader.exec_module(rules)

MIB = 1024 * 1024


# 期望名取自旧番号测试与 JAV 分析测试；站点域名、非番号前缀和去噪边界来自用户决定。
@pytest.mark.parametrize(
    ("original", "serial", "rebuilt"),
    [
        ("abc_123.mp4", "ABC-123", "ABC-123.mp4"),
        ("AB-01234.mp4", "AB-1234", "AB-1234.mp4"),
        ("ABC123_video.mp4", "ABC-123", "ABC-123 video.mp4"),
        ("AB-12345.mp4", None, "AB-12345.mp4"),
        ("ABC-１２３.mp4", None, "ABC-１２３.mp4"),
        ("ABC-123４.mp4", None, "ABC-123４.mp4"),
        ("hhd800.com@SDAB-047.mp4", "SDAB-047", "SDAB-047.mp4"),
        ("[site-123.com]ABC-123-C.mp4", "ABC-123", "ABC-123 C.mp4"),
        ("ABC-123-site.com.mp4", "ABC-123", "ABC-123 site.com.mp4"),
        ("hhd800.com.mp4", None, "hhd800.com.mp4"),
        ("Call.me ABC-123.mp4", "ABC-123", "ABC-123 Call.me-serialId.mp4"),
        ("HD1080 SDAB-047.mp4", "SDAB-047", "SDAB-047 HD1080-serialId.mp4"),
        ("IMG_1234.jpg", None, "IMG_1234.jpg"),
        ("SPP-168.mp4", "SPP-168", "SPP-168.mp4"),
        ("PP-168 ABC-123.mp4", "ABC-123", "ABC-123.mp4"),
        ("ABC123 foo-456.mp4", "ABC-123", "ABC-123 foo-456.mp4"),
        ("foo ABC-123 中文字幕.MP4", "ABC-123", "ABC-123 foo-serialId-中文字幕.MP4"),
        (
            "x" + "中" * 79 + " ABC-123 tail.mp4",
            "ABC-123",
            "ABC-123 x" + "中" * 77 + "-serialId.mp4",
        ),
    ],
)
def test_serial_and_rebuilt_filename(original: str, serial: str | None, rebuilt: str) -> None:
    recognized = rules.recognize_serial_id(original)
    filename, embedded = rules.generate_jav_filename(original)
    assert (str(recognized) if recognized else None) == serial
    assert (filename, embedded) == (rebuilt, recognized)


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["CD1", "SDAB-047 中文", "ABC-123"], "SDAB-047"),
        (["SDAB-047-1080p"], "SDAB-047"),
        (["SDAB-001~SDAB-050", "ABC-123"], None),
        (["SDAB-001-050"], None),
        (["show"], None),
    ],
)
def test_directory_serial(names: list[str], expected: str | None) -> None:
    serial = rules.directory_serial_id(names)
    assert (str(serial) if serial else None) == expected


@pytest.mark.parametrize(
    ("name", "keywords", "expected"),
    [
        ("ａｍｚｎ_clip", ("AMZN",), "AMZN"),
        ("AMZN.ABC-123.bar", ("ABC-123", "AMZN"), "ABC-123"),
        ("prefixabc-123 ABC-1234", ("ABC-123",), None),
        ("論壇文宣_archive", ("论坛文宣",), "论坛文宣"),
        ("_发布器_", ("發布器",), "發布器"),
        ("前缀掃碼后缀", ("扫码",), None),
    ],
)
def test_bounded_keywords(name: str, keywords: tuple[str, ...], expected: str | None) -> None:
    assert rules.first_matching_keyword(name, keywords) == expected


def cli(cwd: Path, *args: str | Path, code: int = 0) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "organize_downloads.py"), *map(str, args)],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == code, (result.stdout, result.stderr)
    return result


def make_file(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        if size:
            stream.write(b"x")
        stream.truncate(size)


def snapshot(root: Path) -> dict[str, tuple[int, int] | None]:
    result: dict[str, tuple[int, int] | None] = {}
    for path in root.rglob("*"):
        name = path.relative_to(root).as_posix()
        if path.is_dir():
            result[name] = None
        else:
            info = path.stat()
            result[name] = (info.st_size, info.st_ino)
    return result


# 路由来自旧管线默认配置和用户决定的改进。待删除路径用固定占位段表示计划时间。
JAV = {
    "inbox/sub/ABC-123_video.mp4": (200 * MIB, "sorted/A/AB/ABC/ABC-123 video-jfk-xxxx.mp4"),
    "sorted/A/AB/ABC/ABC-123 video.mp4": (1, "sorted/A/AB/ABC/ABC-123 video.mp4"),
    "inbox/hhd800.com@SDAB-047.mp4": (200 * MIB, "sorted/S/SD/SDAB/SDAB-047.mp4"),
    "inbox/SDAB-048/1.mp4": (200 * MIB, "sorted/S/SD/SDAB/SDAB-048 1.mp4"),
    "inbox/SDAB-048/scans/cover.jpg": (1, "sorted/S/SD/SDAB/SDAB-048 cover.jpg"),
    "inbox/SDAB-048/ABC-321.jpg": (1, "sorted/A/AB/ABC/ABC-321.jpg"),
    "inbox/SDAB-048/trailer.mp4": (MIB, "pending_delete/RUN/SDAB-048/trailer.mp4"),
    "inbox/SDAB-001~SDAB-050/1.mp4": (200 * MIB, "unsorted/1.mp4"),
    "inbox/._ABC-123.jpg": (4096, "pending_delete/RUN/._ABC-123.jpg"),
    "inbox/ABC-456.jpg": (1, "sorted/A/AB/ABC/ABC-456.jpg"),
    "inbox/Z/ABC-789.jpg": (1, "sorted/A/AB/ABC/ABC-789.jpg"),
    "inbox/ABC-789.jpg": (2, "sorted/A/AB/ABC/ABC-789-jfk-xxxx.jpg"),
    "inbox/no_serial.srt": (1, "unsorted/no_serial.srt"),
    "inbox/archive.7z": (1, "archive/archive.7z"),
    "inbox/private.xyz": (MIB + 1, "misc/private.xyz"),
    "inbox/empty.zip": (0, "pending_delete/RUN/empty.zip"),
    "inbox/sub/no_serial.jpg": (1, "pending_delete/RUN/sub/no_serial.jpg"),
    "inbox/short/ABC-124.mp4": (200 * MIB - 1, "pending_delete/RUN/short/ABC-124.mp4"),
    "inbox/disc.iso": (900 * MIB, "pending_delete/RUN/disc.iso"),
    "inbox/論壇文宣.zip": (1, "pending_delete/RUN/論壇文宣.zip"),
    "inbox/notes.xyz": (MIB, "pending_delete/RUN/notes.xyz"),
}

RAW = {
    "inbox/AMZN_VirtualTaboo_x.srt": (1, "files_video_movie/AMZN/AMZN_VirtualTaboo_x.srt"),
    "inbox/Lethal.Hardcore.VR.clip.mp4": (
        1,
        "files_video_us_vr/LethalHardcoreVR/Lethal.Hardcore.VR.clip.mp4",
    ),
    "inbox/Private.24.01.mp4": (1, "files_video_us/Private/Private.24.01.mp4"),
    "inbox/Saving.Private.Ryan.mp4": (1, "files_video_misc/Saving.Private.Ryan.mp4"),
    "inbox/pack/Babes.24.mp4": (1, "files_video_us/Babes/pack Babes.24.mp4"),
    "inbox/SIVR-123 [VR].mp4": (1, "files_video_jav_vr/SIVR-123 [VR].mp4"),
    "inbox/SDAB-001~SDAB-050/SDAB-007.mp4": (1, "files_video_jav/SDAB-007.mp4"),
    "inbox/SDAB-049 中文/SDAB-049.mp4": (1, "files_video_jav/SDAB-049 中文 SDAB-049.mp4"),
    "inbox/show/001.mp4": (1, "files_video_misc/show 001.mp4"),
    "inbox/m/n/m_n.mp4": (1, "files_video_misc/m_n.mp4"),
    "inbox/._pack/clip.mp4": (1, "files_video_misc/._pack clip.mp4"),
    "inbox/mac/clip.mp4": (1, "files_video_misc/mac clip.mp4"),
    "inbox/mac/.DS_Store": (6148, "pending_delete/RUN/mac/.DS_Store"),
    "inbox/.DS_Store": (6148, "pending_delete/RUN/.DS_Store"),
    "inbox/JAVR-001.mp4": (1, "files_video_jav_vr/JAVR-001.mp4"),
    "inbox/ABCD-001.mp4": (1, "files_video_jav/ABCD-001.mp4"),
    "inbox/u.txt": (1, "files_misc/u.txt"),
    "inbox/ad_FC2-PPV.zip": (100 * MIB, "files_to_delete/ad_FC2-PPV.zip"),
    "files_misc/old.zip": (1, "files_compressed/old.zip"),
    "inbox/a.mp3": (1, "files_audio/a.mp3"),
    "inbox/abc/def/ghi/clip0.mp4": (1, "files_video_misc/abc def ghi clip0.mp4"),
    "inbox/p/q/x.jpg": (1, "files_pic/p q x.jpg"),
    "inbox/album/a.jpg": (1, "folders_pic/album/a.jpg"),
    "inbox/album/deep/b.jpg": (1, "folders_pic/album/deep/b.jpg"),
    "inbox/album/deep/ad.txt": (1, "pending_delete/RUN/album/deep/ad.txt"),
    "inbox/trash-FC2-PPV/kept.mp4": (1, "folders_to_delete/trash-FC2-PPV/kept.mp4"),
    "inbox/release/release.mp4": (1024 * MIB, "files_video_misc/release.mp4"),
    "inbox/release/release.srt": (1, "files_video_misc/release.srt"),
    "inbox/release/sample.mp4": (300 * MIB - 1, "files_to_delete/release sample.mp4"),
    "inbox/release/shot0.jpg": (1, "files_to_delete/release shot0.jpg"),
    "inbox/release/shot1.jpg": (1, "files_to_delete/release shot1.jpg"),
    "inbox/release/shot2.jpg": (1, "files_to_delete/release shot2.jpg"),
}


def normalize_landing(path: str) -> str:
    without_time = re.sub(r"^pending_delete/[^/]+", "pending_delete/RUN", path)
    return re.sub(r"-jfk-[a-z]{4}(?=\.[^/]+$)", "-jfk-xxxx", without_time)


@pytest.mark.parametrize(("mode", "fixture"), [("jav", JAV), ("raw", RAW)])
def test_plan_apply_and_undo(
    tmp_path: Path, mode: str, fixture: dict[str, tuple[int, str]]
) -> None:
    target = tmp_path / "library"
    source = target / "inbox"
    plan = tmp_path / "plan.json"
    log = tmp_path / "log.json"
    (source / "empty/deeper").mkdir(parents=True)
    if mode == "raw":
        (source / "album/deep/empty").mkdir(parents=True)
    for name, (size, _) in fixture.items():
        make_file(target / name, size)
    before = snapshot(target)

    summary = cli(tmp_path, "plan", mode, source, target, "--out", plan).stdout
    assert "待删除" in summary
    if mode == "raw":
        assert "old.zip" in summary
    assert snapshot(target) == before

    operations = json.loads(plan.read_text(encoding="utf-8"))
    assert (operations["mode"], operations["source"], operations["target"]) == (
        mode,
        str(source.resolve()),
        str(target.resolve()),
    )
    if mode == "raw":
        # 先从原目录移出垃圾文件，再搬整目录。保留的子项跟随整目录移动。
        moves = [move["src"] for move in operations["moves"]]
        album = source.resolve() / "album"
        assert moves.index(str(album / "deep/ad.txt")) < moves.index(str(album))
        assert str(album / "deep/b.jpg") not in moves

    cli(tmp_path, "apply", plan, "--log", log)

    expected = {"inbox": None}
    for origin, (_, destination) in fixture.items():
        expected[destination] = before[origin]
        for parent in Path(destination).parents:
            if parent != Path("."):
                expected[parent.as_posix()] = None
    assert {
        normalize_landing(path): metadata for path, metadata in snapshot(target).items()
    } == expected

    cli(tmp_path, "undo", log)
    assert snapshot(target) == before


@pytest.mark.parametrize("progress_lost", [False, True])
def test_undo_after_interrupted_apply(tmp_path: Path, progress_lost: bool) -> None:
    target = tmp_path / "library"
    source = target / "inbox"
    plan = tmp_path / "plan.json"
    log = tmp_path / "log.json"
    make_file(source / "a/b/first.zip", 1)
    make_file(source / "locked/second.zip", 1)
    before = snapshot(target)
    cli(tmp_path, "plan", "jav", source, target, "--out", plan)

    (source / "locked").chmod(0o555)
    cli(tmp_path, "apply", plan, "--log", log, code=1)
    (source / "locked").chmod(0o755)
    assert (target / "archive/first.zip").exists()

    if progress_lost:
        # 模拟移动已完成、进度写入前进程被终止。
        text = log.read_text(encoding="utf-8")
        applied = int(json.loads(text)["applied"])
        log.write_text(text.replace(f"{applied:020d}", f"{applied - 1:020d}", 1), encoding="utf-8")
    cli(tmp_path, "undo", log)
    assert snapshot(target) == before


def test_changed_source_prevents_all_writes(tmp_path: Path) -> None:
    target = tmp_path / "library"
    source = target / "inbox"
    plan = tmp_path / "plan.json"
    log = tmp_path / "log.json"
    make_file(source / "before.zip", 10)
    cli(tmp_path, "plan", "jav", source, target, "--out", plan)

    os.truncate(source / "before.zip", 11)
    before = snapshot(target)
    cli(tmp_path, "apply", plan, "--log", log, code=2)

    assert snapshot(target) == before
    assert not log.exists()


@pytest.mark.parametrize(
    ("source_name", "target_name"),
    [("root", "root"), ("root", "root/nested"), ("root/files_misc/nested", "root")],
)
def test_invalid_directory_relations(tmp_path: Path, source_name: str, target_name: str) -> None:
    source, target = tmp_path / source_name, tmp_path / target_name
    source.mkdir(parents=True)
    target.mkdir(parents=True, exist_ok=True)
    plan = tmp_path / "plan.json"
    cli(tmp_path, "plan", "raw", source, target, "--out", plan, code=2)
    assert not plan.exists()
