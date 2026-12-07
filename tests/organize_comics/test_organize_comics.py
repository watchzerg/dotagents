"""在临时目录验证命名、计划与可撤销移动。"""

import importlib.util
import json
import sys
import unicodedata
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "skills/organize-comics/scripts/organize_comics.py"
_spec = importlib.util.spec_from_file_location("organize_comics", SCRIPT)
assert _spec is not None and _spec.loader is not None
comics = importlib.util.module_from_spec(_spec)
sys.modules["organize_comics"] = comics
_spec.loader.exec_module(comics)


@pytest.mark.parametrize(
    ("title", "lang", "expected"),
    [
        ("[作者] 作品 [中国翻訳] [DL版]", None, ("[作者] 作品 [DL版]", "ZH")),
        ("作品汉化合集 [中国翻訳][某某个人汉化]", None, ("作品汉化合集 [某某个人汉化]", "ZH")),
        ("作品[C]", None, ("作品", "ZH")),
        ("作品 (全彩 [中国翻訳])", None, ("作品 (全彩)", "ZH")),
        ("[作者 (Chinese)] 作品", None, ("[作者] 作品", "ZH")),
        ("作品 [English] [ZH]", "JP", ("作品", "JP")),
        ("作品 (no text) [Notext] [ZH]", "Textless", ("作品", "Textless")),
        ("作品 [ZH]", None, ("作品", "ZH")),
        ("作品 [4K掃圖組]", None, ("作品 [4K掃圖組]", "ZH")),
        ("作品 [4K掃圖組] [日文]", None, ("作品 [4K掃圖組]", "JP")),
    ],
)
def test_language(title: str, lang: str | None, expected: tuple[str, str]) -> None:
    assert comics.language_parts(title, lang) == expected


@pytest.mark.parametrize(
    ("title", "expected", "foreign"),
    [
        ("(作品场次) 【作者 别名】 作品", "[作者甲] (作品场次) 作品", False),
        ("[作者别名 (署名乙)] 作品", "[作者甲] [署名乙] 作品", False),
        ("[作者别名、作者乙] 作品", "[作者甲] [作者别名、作者乙] 作品", False),
        ("（作品场次） [作者乙] 作品", "（作品场次） [作者乙] 作品", True),
        ("[wBEST] 作品 [English] [dup-ABCD]", "[作者甲] 作品 [wbest] [EN]", False),
    ],
)
def test_author_prefix(title: str, expected: str, foreign: bool) -> None:
    name = comics.work_name(title, "作者甲", {"作者别名"})
    assert (name.base, name.foreign) == (expected, foreign)
    if "[dup-" in title:
        assert name.dup == "abcd"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("[作者甲] 作品 [Chinese] x", "[作者甲] 作品 [ZH]"),
        ("[作者甲] 作品 xxx [wbest] [ZH]", "[作者甲] 作品 [wbest] [ZH]"),
        ("[作者甲] 作品 [中国語]-1280x", "[作者甲] 作品 [ZH]"),
        ("作品 x [作者甲]", "[作者甲] 作品"),
        ("[作者甲] 作品 (2)", "[作者甲] 作品 (2)"),
        ("[作者甲] 作品 X", "[作者甲] 作品 X"),
        ("[作者甲] x", "[作者甲] x"),
    ],
)
def test_trailing_noise(title: str, expected: str) -> None:
    assert comics.work_name(title, "作者甲", set()).base == expected
    if title.startswith("["):
        assert comics.flat_name(title, {})[0].base == expected


def write(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def plan(
    root: Path, tmp_path: Path, decisions: dict | None = None, layout: str = "author"
) -> tuple[Path, dict]:
    aliases = tmp_path / "aliases.json"
    write(aliases, json.dumps({"作者甲": ["作者别名"]}, ensure_ascii=False))
    output = tmp_path / "plan.json"
    args = ["plan", str(root), "--layout", layout, "--aliases", str(aliases), "--out", str(output)]
    if decisions is not None:
        choices = tmp_path / "decisions.json"
        write(choices, json.dumps(decisions, ensure_ascii=False))
        args.extend(["--decisions", str(choices)])
    assert comics.main(args) == 0
    return output, json.loads(output.read_text(encoding="utf-8"))


def test_plan_apply_and_undo(tmp_path: Path) -> None:
    root = tmp_path / "漫画库"
    for path in (
        "作者甲 [wbest]/[作者甲] 作品一 [ZH]/图.jpg",
        "作者别名/作品一 [中文]/图.jpg",
        "作者别名/说明.txt",
        "作者甲 [wbest]/外层/中层/[作者别名] 作品二 [日文]/图.jpg",
        "作者甲 [wbest]/外层/中层/.DS_Store",
        "作者甲 [wbest]/外壳 [EN]/内层/图.jpg",
        "作者甲 [wbest]/作品三 [KO]/章节甲/图.jpg",
        "作者甲 [wbest]/[其他作者] 作品四 [ZH]/图.jpg",
        "empty/.DS_Store",
        "author/作品五 [ZH]/图.jpg",
        "author/[Author] 作品六 [ZH]/图.jpg",
        "collection [COLLECTION]/原目录/图.jpg",
    ):
        write(root / path, path)
    original = snapshot(root)
    decision = {
        "authors": {"作者别名": "作者甲"},
        "nested": {
            "作者甲 [wbest]/外层": {"op": "lift"},
            "作者甲 [wbest]/外层/中层": {"op": "lift", "author": "作者乙"},
            "作者甲 [wbest]/外壳 [EN]": {"op": "unwrap"},
            "作者甲 [wbest]/作品三 [KO]": {"op": "keep"},
        },
    }
    path, data = plan(root, tmp_path, decision)
    assert not data["errors"]
    assert snapshot(root) == original
    log = tmp_path / "log.json"
    assert comics.main(["apply", str(path), "--log", str(log)]) == 0
    current = snapshot(root)
    assert "Empty/.DS_Store" in current
    assert "作者乙/[作者别名] 作品二 [JP]/图.jpg" in current
    assert "作者甲 [wbest]/[作者甲] 外壳 [EN]/图.jpg" in current
    assert "作者甲 [wbest]/[作者甲] 作品三 [KO]/章节甲/图.jpg" in current
    assert "作者甲 [wbest]/说明.txt" in current
    assert "Author/[Author] 作品五 [ZH]/图.jpg" in current
    assert "Author/[Author] 作品六 [ZH]/图.jpg" in current
    assert "Collection [COLLECTION]/原目录/图.jpg" in current
    present = root / "作者甲 [wbest]"
    assert len(list(present.glob("[[]作者甲] 作品一 [[]ZH] [[]dup-????]"))) == 1
    _, second = plan(root, tmp_path)
    assert not second["moves"]
    assert not second["remove_empty"]
    assert second["foreign"] == [
        "作者乙/[作者别名] 作品二 [JP]",
        "作者甲 [wbest]/[其他作者] 作品四 [ZH]",
    ]
    assert comics.main(["undo", str(log)]) == 0
    assert snapshot(root) == original


def test_undo_after_partial_apply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "漫画库"
    write(root / "author/作品一 [ZH]/图.jpg", "甲")
    write(root / "author/作品二 [ZH]/图.jpg", "乙")
    original = snapshot(root)
    path, _ = plan(root, tmp_path)
    log = tmp_path / "log.json"
    move = comics.move_item

    def fail_after_first_destination(source: Path, destination: Path) -> None:
        if destination.name == "[Author] 作品二 [ZH]":
            assert log.is_file()
            raise OSError("模拟中途失败")
        move(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(comics, "move_item", fail_after_first_destination)
        assert comics.main(["apply", str(path), "--log", str(log)]) == 1
    assert (root / "Author/[Author] 作品一 [ZH]/图.jpg").is_file()
    assert comics.main(["undo", str(log)]) == 0
    assert snapshot(root) == original


def test_apply_rejects_occupied_destination(tmp_path: Path) -> None:
    root = tmp_path / "漫画库"
    write(root / "作者甲/作品一 [中文]/图.jpg", "甲")
    write(root / "作者甲/作品二 [中文]/图.jpg", "乙")
    path, _ = plan(root, tmp_path)
    write(root / "作者甲/[作者甲] 作品二 [ZH]/图.jpg", "占用")
    before = snapshot(root)
    log = tmp_path / "log.json"
    assert comics.main(["apply", str(path), "--log", str(log)]) == 2
    assert not log.exists()
    assert snapshot(root) == before


def test_author_file_conflict_keeps_source_author_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "漫画库"
    write(root / "作者甲/说明.txt", "甲")
    write(root / "作者甲/作品一 [ZH]/图.jpg", "甲")
    write(root / "作者乙/说明.txt", "乙")
    write(root / "作者乙/[作者乙] 作品二 [ZH]/图.jpg", "乙")
    original = snapshot(root)

    path, data = plan(root, tmp_path, {"authors": {"作者甲": "作者乙"}})
    assert [error["path"] for error in data["errors"]] == ["作者甲"]
    assert not data["moves"]
    log = tmp_path / "log.json"
    write(log, "既有日志")
    assert comics.main(["apply", str(path), "--log", str(log)]) == 2
    assert log.read_text(encoding="utf-8") == "既有日志"
    assert snapshot(root) == original


def test_decisions_match_decomposed_names(tmp_path: Path) -> None:
    root = tmp_path / "漫画库"
    author, work = "ガギ", "[グループ] ゲーム"
    decomposed = unicodedata.normalize("NFD", f"{author}/外层/{work}")
    write(root / decomposed / "图.jpg", "甲")
    write(root / "来源/外层/另一部/图.jpg", "乙")
    decisions = {
        "authors": {author: "作者丙"},
        "nested": {
            f"{author}/外层": {"op": "lift"},
            "来源/外层": {"op": "lift", "author": author},
        },
        "works": {f"{author}/外层/{work}": {"prefix": True, "lang": "ZH"}},
    }
    path, _ = plan(root, tmp_path, decisions)
    assert comics.main(["apply", str(path), "--log", str(tmp_path / "state/新建/log.json")]) == 0
    assert (root / f"作者丙/[作者丙] {work} [ZH]/图.jpg").is_file()
    assert (root / "作者丙/[作者丙] 另一部/图.jpg").is_file()


def test_flat_plan_apply_and_undo(tmp_path: Path) -> None:
    root = tmp_path / "平铺库"
    for path in (
        "(C97) [作者别名] 作品一 [中文]/图.jpg",
        "[作者甲] 作品一 [ZH]/图.jpg",
        "[中国翻訳][社团 (作者乙)] 作品二 [wbest]/1/图.jpg",
        "作者丙] 作品三 [wbest]/图.jpg",
        "作品四  上 [English]/图.jpg",
        "[作者别名] 作品五 [中文]/图.jpg",
        "[作者甲] 作品五 [ZH]/图.jpg",
        "杂图 [collection]/原样/图.jpg",
        "说明.txt",
    ):
        write(root / path, path)
    original = snapshot(root)
    decisions = {"works": {"作者丙] 作品三 [wbest]": {"title": "[作者丙] 作品三", "lang": "JP"}}}
    path, data = plan(root, tmp_path, decisions, "flat")
    assert data["no_author"] == ["作品四  上 [English]"]
    assert "errors" not in data
    log = tmp_path / "log.json"
    assert comics.main(["apply", str(path), "--log", str(log)]) == 0
    names = {child.name for child in root.iterdir()}
    dup = {name for name in names if "[dup-" in name}
    assert len(dup) == 1 and dup.pop().startswith("[作者甲] 作品五 [ZH] [dup-")
    assert {name for name in names if "[dup-" not in name} == {
        "[作者甲] (C97) 作品一 [ZH]",
        "[作者甲] 作品一 [ZH]",
        "[社团 (作者乙)] 作品二 [wbest] [ZH]",
        "[作者丙] 作品三 [wbest] [JP]",
        "作品四 上 [EN]",
        "[作者甲] 作品五 [ZH]",
        "杂图 [collection]",
        "说明.txt",
    }
    assert (root / "[社团 (作者乙)] 作品二 [wbest] [ZH]/1/图.jpg").is_file()
    assert not plan(root, tmp_path, layout="flat")[1]["moves"]
    assert comics.main(["undo", str(log)]) == 0
    assert snapshot(root) == original


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("01[作者乙] 作品 1-3 .pdf", "[作者乙] 作品 1-3"),
        ("002 作品.pdf", "作品"),
        ("01[作者乙] 作品.pdf x", "[作者乙] 作品"),
        ("02[作者乙] 作品", "02[作者乙] 作品"),
        ("作品 (1).pdf", "作品 (1)"),
        ("作品.pdf", "作品.pdf"),
    ],
)
def test_flat_cleans_converted_pdf_names(name: str, expected: str) -> None:
    assert comics.flat_name(name, {})[0].base == expected


def test_flat_scan_reports_author_hints(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "平铺库"
    for name in (
        "[作者乙] 一",
        "[社团 (作者乙)] 二",
        "[作者乙] 三",
        "[作者丁] 四",
        "[作者 乙] 六",
        "五",
    ):
        write(root / name / "图.jpg", name)
    aliases = tmp_path / "aliases.json"
    write(aliases, "{}")
    args = ["scan", str(root), "--layout", "flat", "--aliases", str(aliases)]
    assert comics.main(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["author_variants"] == [["作者 乙", "作者乙", "社团 (作者乙)"]]
    assert data["authors"] == {"作者 乙": 1, "作者乙": 2, "作者丁": 1, "社团 (作者乙)": 1}
    assert data["no_author"] == ["五"]


def gather_args(root: Path, sources: tuple[str, ...], aliases: Path, output: Path) -> list[str]:
    args = ["gather", str(root)]
    for source in sources:
        args.extend(["--from", source])
    return [*args, "--to", "作者库", "--aliases", str(aliases), "--out", str(output)]


def test_gather_apply_and_undo(tmp_path: Path) -> None:
    root = tmp_path / "漫画库"
    gathered = (
        "黑白/[作者甲] 一/图.jpg",
        "黑白/[作者别名] 二/图.jpg",
        "全彩/[作者甲] 三/图.jpg",
        "全彩/[作者丁别名] 四 [中文] [dup-abcd]/图.jpg",
    )
    retained = (
        "黑白/[作者乙] 五/图.jpg",
        "黑白/[作者 乙] 十二/图.jpg",
        "全彩/[社团 (作者乙)] 七/图.jpg",
        "黑白/无作者/图.jpg",
        "黑白/[Anthology] 八/图.jpg",
        "全彩/[Anthology] 九/图.jpg",
        "全彩/[Anthology] 十/图.jpg",
        "未指定/[作者甲] 十一/图.jpg",
        "作者库/作者丁 [wbest]/[作者丁] 四 [ZH]/图.jpg",
    )
    for path in (*gathered, *retained):
        write(root / path, path)

    aliases = tmp_path / "aliases.json"
    write(aliases, json.dumps({"作者甲": ["作者别名"], "作者丁规范名": ["作者丁", "作者丁别名"]}))
    output = tmp_path / "gather.json"
    args = gather_args(root, ("黑白", "全彩"), aliases, output)
    original = snapshot(root)

    assert comics.main([*args, "--exclude", "作者别名"]) == 0
    excluded = json.loads(output.read_text(encoding="utf-8"))
    assert not excluded["new_authors"]
    assert excluded["existing_authors"] == {"作者丁 [wbest]": 1}

    assert comics.main(args) == 0
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["root"] == str(root.resolve())
    assert data["remove_empty"] == data["errors"] == []
    assert data["new_authors"] == {"作者甲": 3}
    assert data["existing_authors"] == {"作者丁 [wbest]": 1}
    assert data["author_variants"] == [["作者乙", "社团 (作者乙)"]]
    expected = {
        "黑白/[作者甲] 一": "作者库/作者甲/[作者甲] 一",
        "黑白/[作者别名] 二": "作者库/作者甲/[作者甲] 二",
        "全彩/[作者甲] 三": "作者库/作者甲/[作者甲] 三",
        "全彩/[作者丁别名] 四 [中文] [dup-abcd]": "作者库/作者丁 [wbest]/[作者丁] 四 [ZH] [dup-abcd]",
    }
    assert {move["src"]: move["dest"] for move in data["moves"]} == expected
    assert snapshot(root) == original

    log = tmp_path / "log.json"
    assert comics.main(["apply", str(output), "--log", str(log)]) == 0
    for source, destination in expected.items():
        assert not (root / source).exists()
        assert (root / destination / "图.jpg").read_text(encoding="utf-8") == f"{source}/图.jpg"
    for path in retained:
        assert (root / path).read_text(encoding="utf-8") == path
    assert comics.main(args) == 0
    assert not json.loads(output.read_text(encoding="utf-8"))["moves"]
    assert (
        comics.main(
            [
                "plan",
                str(root / "作者库"),
                "--layout",
                "author",
                "--aliases",
                str(aliases),
                "--out",
                str(output),
            ]
        )
        == 0
    )
    assert not json.loads(output.read_text(encoding="utf-8"))["moves"]
    assert comics.main(["undo", str(log)]) == 0
    assert snapshot(root) == original


def test_gather_bundles_into_new_library(tmp_path: Path) -> None:
    root = tmp_path / "漫画库"
    for path in (
        "亚洲/[作者甲] 一/图.jpg",
        "欧美/作者甲 Collection/一/图.jpg",
        "欧美/作者甲 Collection/二 x/01/图.jpg",
        "欧美/作者甲 Collection/封面.jpg",
        "欧美/作者甲 Collection/.DS_Store",
        "欧美/出版系列/第一期/图.jpg",
        "欧美/[作者乙] 三/图.jpg",
        "欧美/作者丙 [wbest]/四/图.jpg",
        "欧美/[作者丙] 五/图.jpg",
    ):
        write(root / path, path)
    original = snapshot(root)
    aliases = tmp_path / "aliases.json"
    write(aliases, '{"tes_mel": ["作者丙"]}')
    output = tmp_path / "gather.json"
    args = gather_args(root, ("亚洲", "欧美"), aliases, output)
    bundles = ["--bundle", "欧美/作者甲 Collection", "作者甲"]
    bundles += ["--bundle", "欧美/作者丙 [wbest]", "作者丙"]
    assert comics.main([*args, *bundles]) == 0
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["new_authors"] == {"作者甲": 3, "Tes_mel [wbest]": 2}
    assert data["remove_empty"] == ["欧美/作者丙 [wbest]", "欧美/作者甲 Collection"]
    assert not data["errors"]
    assert snapshot(root) == original

    log = tmp_path / "log.json"
    assert comics.main(["apply", str(output), "--log", str(log)]) == 0
    shelf = root / "作者库/作者甲"
    names = {child.name for child in shelf.iterdir()}
    duplicates = {name for name in names if name.startswith("[作者甲] 一 [dup-")}
    assert len(duplicates) == 1
    assert names - duplicates == {"[作者甲] 一", "[作者甲] 二", "封面.jpg"}
    assert (shelf / "[作者甲] 二/01/图.jpg").is_file()
    marked = root / "作者库/Tes_mel [wbest]"
    assert {child.name for child in marked.iterdir()} == {"[Tes_mel] 四", "[Tes_mel] 五"}
    assert {child.name for child in (root / "欧美").iterdir()} == {"出版系列", "[作者乙] 三"}
    assert comics.main(args) == 0
    assert not json.loads(output.read_text(encoding="utf-8"))["moves"]
    assert not plan(root / "作者库", tmp_path)[1]["moves"]
    assert comics.main(["undo", str(log)]) == 0
    assert snapshot(root) == original


def test_plan_rejects_all_unusable_destinations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "漫画库"
    write(root / "Marked [wbest]/说明.txt", "标记")
    write(root / "Author" / ("作" * 83) / "图.jpg", "甲")
    aliases = tmp_path / "aliases.json"
    write(aliases, "{}")
    choices = tmp_path / "decisions.json"
    write(choices, json.dumps({"authors": {"Marked [wbest]": "A" * 255}}))
    output = tmp_path / "plan.json"
    args = [
        "plan",
        str(root),
        "--layout",
        "author",
        "--aliases",
        str(aliases),
        "--decisions",
        str(choices),
        "--out",
        str(output),
    ]
    assert comics.main(args) == 2
    error = capsys.readouterr().err
    assert "Marked [wbest]" in error
    assert f"Author/{'作' * 83}" in error
    assert not output.exists()
