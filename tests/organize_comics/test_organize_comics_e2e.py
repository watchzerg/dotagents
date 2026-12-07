"""用临时漫画库走完父目录的整理、汇聚和撤销。"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[2] / "skills/organize-comics/scripts/organize_comics.py"

BW, COLOR, AUTHOR_2D = "Comic-2D-BW", "Comic-2D-Color", "Comic-2D-byAuthor"
ASIA, US, AUTHOR_3D = "Comic-3D-Asia", "Comic-3D-US", "Comic-3D-byAuthor"
MAGAZINES, SHORTS = "Comic-2D-雑誌", "Comic-3D-短篇"

FILES_2D = {
    BW: (
        "[甲别名] 春 [中文]/1.jpg",
        "[作者甲] 夏 x/1.jpg",
        "[作者乙] 海/1.jpg",
        "[社团 (作者乙)] 山/1.jpg",
        "作者丁] 分卷/第一卷/1.jpg",
        "作者丁] 分卷/第二卷/1.jpg",
        "[Anthology] 选集/1.jpg",
        "资料 [collection]/原目录/1.jpg",
        "说明.txt",
    ),
    COLOR: (
        "01[作者甲] 秋.pdf/1.jpg",
        "作者乙 - 湖/1.jpg",
        "[作者丙] 同名 [English]/1.jpg",
    ),
    AUTHOR_2D: (
        "lowercase/初作 [日文]/1.jpg",
        "旧名一/合集壳/独立甲/1.jpg",
        "旧名一/合集壳/独立乙/1.jpg",
        "旧名一/合集壳/.DS_Store",
        "旧名二/外壳/内层/1.jpg",
        "旧名二/连载/第一话/1.jpg",
        "旧名二/连载/第二话/1.jpg",
        "旧名二/[月光汉化组] 新作/1.jpg",
        "作者丙 [wbest]/[作者丙] 同名 [EN]/1.jpg",
    ),
    MAGAZINES: ("[作者甲] 杂志 [中文]/一期/1.jpg", "空目录/"),
}
FILES_3D = {
    ASIA: ("[本地作者] 旅途 [中文]/1.jpg",),
    US: (
        "某作者 Collection/远航 [English]/1.jpg",
        "某作者 Collection/归来/内层/1.jpg",
        "某作者 Collection/出发/1.jpg",
        "某作者 Collection/封面.jpg",
        "某作者 Collection/.DS_Store",
        "另一作者 Collection [wbest]/夜景/1.jpg",
        "出版系列/[甲] 第一期/1.jpg",
        "出版系列/[乙] 第二期/1.jpg",
        "[海外作者] 公路 [日文]/1.jpg",
    ),
    SHORTS: ("[某作者] 短篇 [中文]/1.jpg", "空目录/"),
}

MERGED_WORKS = {
    "合并作者/[合并作者] 独立甲",
    "合并作者/[合并作者] 独立乙",
    "合并作者/[合并作者] 外壳",
    "合并作者/[合并作者] 连载",
    "合并作者/[合并作者] [月光汉化组] 新作 [ZH]",
    "Lowercase/[Lowercase] 初作 [JP]",
    "作者丙 [wbest]/[作者丙] 同名 [EN]",
}
RETAINED_BW = {"[作者丁] 分卷", "[Anthology] 选集", "资料 [collection]"}


def build_tree(root: Path, files: dict[str, tuple[str, ...]]) -> None:
    for library, paths in files.items():
        for name in paths:
            path = root / library / name
            if name.endswith("/"):
                path.mkdir(parents=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"{library}/{name}", encoding="utf-8")


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def work_dirs(library: Path, *, author: bool = False) -> set[str]:
    return {
        re.sub(r" \[dup-[0-9a-f]{4}\]$", " [dup-xxxx]", path.relative_to(library).as_posix())
        for path in library.glob("*/*" if author else "*")
        if path.is_dir()
    }


class Workflow:
    def __init__(self, tmp_path: Path, files: dict[str, tuple[str, ...]], unrelated: str) -> None:
        self.tmp_path = tmp_path
        self.root = tmp_path / "漫画库"
        self.aliases = tmp_path / "aliases.json"
        self.aliases.write_text("{}", encoding="utf-8")
        self.logs: list[Path] = []
        build_tree(self.root, files)
        self.original = snapshot(self.root)
        self.unrelated = self.root / unrelated
        self.unrelated_original = snapshot(self.unrelated)

    def cli(self, command: str, *args: str | Path) -> str:
        argv = [sys.executable, "-I", "-B", str(SCRIPT), command, *map(str, args)]
        read_only = command in {"scan", "plan", "gather"}
        before = snapshot(self.root) if read_only else None
        if read_only:
            argv.extend(["--aliases", str(self.aliases)])
        result = subprocess.run(
            argv,
            env={
                **os.environ,
                "HOME": str(self.tmp_path / "home"),
                "XDG_CONFIG_HOME": str(self.tmp_path / "config"),
                "XDG_STATE_HOME": str(self.tmp_path / "state"),
            },
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 0, f"{argv}\n{result.stdout}\n{result.stderr}"
        if read_only:
            assert snapshot(self.root) == before
        assert self.unrelated.is_dir()
        assert snapshot(self.unrelated) == self.unrelated_original
        return result.stdout

    def plan(self, library: str, layout: str, decisions: dict | None = None) -> Path:
        output = self.tmp_path / f"{library}.plan.json"
        args: list[str | Path] = []
        if decisions is not None:
            choices = self.tmp_path / f"{library}.decisions.json"
            choices.write_text(json.dumps(decisions), encoding="utf-8")
            args.extend(["--decisions", choices])
        self.cli("plan", self.root / library, "--layout", layout, "--out", output, *args)
        return output

    def apply(self, plan: Path) -> None:
        log = self.tmp_path / "state/organize-comics" / f"{len(self.logs)}-{plan.stem}.json"
        self.cli("apply", plan, "--log", log)
        self.logs.append(log)

    def organize(self, library: str, layout: str, plan: Path) -> None:
        assert read_json(plan)["moves"]
        self.apply(plan)
        after = read_json(self.plan(library, layout))
        assert after["moves"] == after["remove_empty"] == []

    def undo_all(self) -> None:
        for log in reversed(self.logs):
            self.cli("undo", log)
        assert snapshot(self.root) == self.original


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_organize_and_gather_2d_into_existing_library(tmp_path: Path) -> None:
    flow = Workflow(tmp_path, FILES_2D, MAGAZINES)
    root = flow.root
    flow.aliases.write_text(json.dumps({"作者甲": ["甲别名"]}), encoding="utf-8")
    bw = json.loads(flow.cli("scan", root / BW, "--layout", "flat"))
    color = json.loads(flow.cli("scan", root / COLOR, "--layout", "flat"))
    author = json.loads(flow.cli("scan", root / AUTHOR_2D, "--layout", "author"))
    assert bw["nested"]["作者丁] 分卷"]["children"] == ["第一卷", "第二卷"]
    assert bw["author_variants"] == [["作者乙", "社团 (作者乙)"]]
    assert bw["no_author"] == ["作者丁] 分卷"]
    assert color["no_author"] == ["作者乙 - 湖"]
    assert color["language_unknown"] == ["01[作者甲] 秋.pdf", "作者乙 - 湖"]
    assert set(author["nested"]["旧名一/合集壳"]["children"]) == {"独立甲", "独立乙"}
    assert author["nested"]["旧名二/外壳"]["children"] == ["内层"]
    assert author["nested"]["旧名二/连载"]["children"] == ["第一话", "第二话"]
    assert author["foreign"] == author["translation_clues"] == ["旧名二/[月光汉化组] 新作"]

    bw_plan = flow.plan(BW, "flat", {"works": {"作者丁] 分卷": {"title": "[作者丁] 分卷"}}})
    color_plan = flow.plan(COLOR, "flat", {"works": {"作者乙 - 湖": {"title": "[作者乙] 湖"}}})
    author_plan = flow.plan(
        AUTHOR_2D,
        "author",
        {
            "authors": {"旧名一": "合并作者", "旧名二": "合并作者"},
            "nested": {
                "旧名一/合集壳": {"op": "lift"},
                "旧名二/外壳": {"op": "unwrap"},
                "旧名二/连载": {"op": "keep"},
            },
            "works": {"旧名二/[月光汉化组] 新作": {"prefix": True, "lang": "ZH"}},
        },
    )
    flow.organize(BW, "flat", bw_plan)
    flow.organize(COLOR, "flat", color_plan)
    flow.organize(AUTHOR_2D, "author", author_plan)
    assert work_dirs(root / BW) == RETAINED_BW | {
        "[作者甲] 春 [ZH]",
        "[作者甲] 夏",
        "[作者乙] 海",
        "[社团 (作者乙)] 山",
    }
    assert work_dirs(root / COLOR) == {"[作者甲] 秋", "[作者乙] 湖", "[作者丙] 同名 [EN]"}
    assert work_dirs(root / AUTHOR_2D, author=True) == MERGED_WORKS
    assert (root / BW / "[作者丁] 分卷/第二卷/1.jpg").is_file()
    assert (root / BW / "说明.txt").read_text(encoding="utf-8") == f"{BW}/说明.txt"
    assert (root / AUTHOR_2D / "合并作者/[合并作者] 连载/第二话/1.jpg").is_file()
    assert (root / AUTHOR_2D / "合并作者/[合并作者] 外壳/1.jpg").is_file()
    assert not list((root / AUTHOR_2D).rglob(".DS_Store"))

    output = tmp_path / "gather-2d.json"
    args = ("gather", root, "--from", BW, "--from", COLOR, "--to", AUTHOR_2D, "--out", output)
    flow.cli(*args)
    initial = read_json(output)
    assert initial["author_variants"] == [["作者乙", "社团 (作者乙)"]]
    assert initial["new_authors"] == {"作者甲": 3}
    assert initial["existing_authors"] == {"作者丙 [wbest]": 1}
    aliases = {"作者甲": ["甲别名"], "作者乙": ["社团 (作者乙)"]}
    flow.aliases.write_text(json.dumps(aliases), encoding="utf-8")
    flow.cli(*args)
    revised = read_json(output)
    assert revised["author_variants"] == []
    assert revised["new_authors"] == {"作者甲": 3, "作者乙": 3}
    flow.apply(output)
    assert work_dirs(root / BW) == RETAINED_BW
    assert work_dirs(root / COLOR) == set()
    assert work_dirs(root / AUTHOR_2D, author=True) == MERGED_WORKS | {
        "作者甲/[作者甲] 春 [ZH]",
        "作者甲/[作者甲] 夏",
        "作者甲/[作者甲] 秋",
        "作者乙/[作者乙] 海",
        "作者乙/[作者乙] 山",
        "作者乙/[作者乙] 湖",
        "作者丙 [wbest]/[作者丙] 同名 [EN] [dup-xxxx]",
    }
    collision = root / AUTHOR_2D / "作者丙 [wbest]"
    (duplicate,) = (path for path in collision.iterdir() if " [dup-" in path.name)
    assert (duplicate / "1.jpg").read_text(
        encoding="utf-8"
    ) == f"{COLOR}/[作者丙] 同名 [English]/1.jpg"
    flow.cli(*args)
    assert read_json(output)["moves"] == []
    assert read_json(flow.plan(AUTHOR_2D, "author"))["moves"] == []
    flow.undo_all()


def test_organize_and_gather_3d_bundles_into_new_library(tmp_path: Path) -> None:
    flow = Workflow(tmp_path, FILES_3D, SHORTS)
    root = flow.root
    target = root / AUTHOR_3D
    assert not target.exists()
    asia = json.loads(flow.cli("scan", root / ASIA, "--layout", "flat"))
    assert asia["authors"] == {"本地作者": 1}
    scan = json.loads(flow.cli("scan", root / US, "--layout", "flat"))
    assert scan["nested"]["某作者 Collection"]["file_count"] == 1
    assert set(scan["nested"]["某作者 Collection"]["children"]) == {
        "出发",
        "归来",
        "远航 [English]",
    }
    publisher = root / US / "出版系列"
    publisher_original = snapshot(publisher)
    assert set(scan["nested"]["出版系列"]["children"]) == {"[乙] 第二期", "[甲] 第一期"}
    asia_plan, us_plan = flow.plan(ASIA, "flat"), flow.plan(US, "flat")
    flow.organize(ASIA, "flat", asia_plan)
    flow.organize(US, "flat", us_plan)
    retained_us = {"出版系列", "[海外作者] 公路 [JP]"}
    assert work_dirs(root / ASIA) == {"[本地作者] 旅途 [ZH]"}
    assert work_dirs(root / US) == retained_us | {
        "某作者 Collection",
        "另一作者 Collection [wbest]",
    }
    assert not target.exists()

    output = tmp_path / "gather-3d.json"
    args = ("gather", root, "--from", ASIA, "--from", US, "--to", AUTHOR_3D, "--out", output)
    bundles = ("--bundle", f"{US}/某作者 Collection", "某作者")
    flow.cli(*args, *bundles, "--bundle", f"{US}/另一作者 Collection [wbest]", "另一作者")
    plan = read_json(output)
    assert plan["new_authors"] == {"某作者": 3, "另一作者 [wbest]": 1}
    assert set(plan["remove_empty"]) == {
        f"{US}/某作者 Collection",
        f"{US}/另一作者 Collection [wbest]",
    }
    flow.apply(output)
    assert work_dirs(root / ASIA) == {"[本地作者] 旅途 [ZH]"}
    assert work_dirs(root / US) == retained_us
    assert snapshot(publisher) == publisher_original
    gathered = {
        "某作者/[某作者] 出发",
        "某作者/[某作者] 远航 [EN]",
        "某作者/[某作者] 归来",
        "另一作者 [wbest]/[另一作者] 夜景",
    }
    assert work_dirs(target, author=True) == gathered
    assert (target / "某作者/封面.jpg").read_text(
        encoding="utf-8"
    ) == f"{US}/某作者 Collection/封面.jpg"
    assert not list(target.rglob(".DS_Store"))
    flow.cli(*args)
    assert read_json(output)["moves"] == []

    scan = json.loads(flow.cli("scan", target, "--layout", "author"))
    assert scan["nested"]["某作者/[某作者] 归来"]["children"] == ["内层"]
    unwrap = {"nested": {"某作者/[某作者] 归来": {"op": "unwrap"}}}
    flow.organize(AUTHOR_3D, "author", flow.plan(AUTHOR_3D, "author", unwrap))
    assert work_dirs(target, author=True) == gathered
    image = target / "某作者/[某作者] 归来/1.jpg"
    assert image.read_text(encoding="utf-8") == f"{US}/某作者 Collection/归来/内层/1.jpg"
    assert not (image.parent / "内层").exists()
    flow.undo_all()
    assert not target.exists()
