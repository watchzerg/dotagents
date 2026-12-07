#!/usr/bin/env python3
"""为漫画库生成整理计划，执行并撤销目录移动。

布局由 --layout 指定：author 为“作者/作品”两层，flat 为总目录下直接是作品。
gather 合并统计多个平铺库，生成把作品归入作者库的计划。
规则与取舍见 dotagents 仓库的 docs/skills/organize-comics/design.md。
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import unicodedata
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VERSION = 1
# 多个平铺库中同一作者合计达到该数量时，可新建书架。
FREQUENT_WORKS = 3
ANTHOLOGY = "Anthology"
BRACKETS = {"[": "]", "(": ")", "（": "）", "【": "】"}
WBEST = re.compile(r"\[wbest\]", re.IGNORECASE)
DUP = re.compile(r"\[dup-([0-9a-f]{4})\]", re.IGNORECASE)
# 由 PDF 转成的图片目录：`01[作者] 标题.pdf`，序号与扩展名同时出现才清理。
PDF_DIR = re.compile(r"\d{2,3}(?!\d)\s*(.*\S)\s*\.pdf", re.IGNORECASE)
# `标题 (1).pdf` 只去掉扩展名：括号里的数字可能是卷号。
NUMBERED_PDF = re.compile(r"(.*\(\d\))\.pdf", re.IGNORECASE)
# 用户复制时为避开重名随手加的 x，以及图片宽度。
NOISE = re.compile(r"(?:\s+x{1,3}|\s*-1280x)+$")
CIRCLE_SIGNATURE = re.compile(r"(.+?)\s*[（(]([^()（）]+)[）)]")
COLLECTION = re.compile(r"\[collection\]$", re.IGNORECASE)
LANGUAGES = {
    "ZH": "Chinese|CN|ZH|中国翻訳|中国翻译|中國翻譯|中国語|中文|中文版|汉化|漢化",
    "JP": "Japanese|JP|日文|日本语",
    "EN": "English|EN|ENG|英語|英訳",
    "KO": "Korean|KO|韓国翻訳",
    "Textless": "Textless|No Text|Notext",
}
# 用户确认过作品语言的制作组：没有语言标签时据此判断，组名标签保留。
GROUP_LANGUAGES = {"4k掃圖組": "ZH"}
LANGUAGE_TAGS = {
    tag.casefold(): language for language, tags in LANGUAGES.items() for tag in tags.split("|")
}
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp", ".tif", ".tiff"}


def nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def name_key(value: str) -> str:
    return nfc(value).casefold()


def alias_key(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def bracket_spans(value: str) -> list[tuple[int, int]]:
    stack: list[int] = []
    spans = []
    for index, char in enumerate(value):
        if char in BRACKETS:
            stack.append(index)
        elif char in BRACKETS.values():
            if stack and BRACKETS[value[stack[-1]]] == char:
                spans.append((stack.pop(), index + 1))
            else:
                stack.clear()
    return sorted(spans)


def remove_spans(value: str, spans: list[tuple[int, int]]) -> str:
    parts = []
    start = 0
    for left, right in spans:
        parts.append(value[start:left])
        start = right
    parts.append(value[start:])
    return "".join(parts)


def language_parts(value: str, override: str | None = None) -> tuple[str, str | None]:
    tags = []
    groups_found = set()
    for left, right in bracket_spans(value):
        content = value[left + 1 : right - 1].strip()
        if group_language := GROUP_LANGUAGES.get(content.casefold()):
            groups_found.add(group_language)
        language = "ZH" if value[left:right] == "[C]" else LANGUAGE_TAGS.get(content.casefold())
        if language:
            tags.append((left, right, language))
    languages = {language for _, _, language in tags} or groups_found
    target = override or (next(iter(languages)) if len(languages) == 1 else None)
    if target is None:
        return value, None

    # 合并相邻标签，只清理由移除标签产生的括号内侧空白。
    groups: list[tuple[int, int]] = []
    for left, right, _ in tags:
        if groups and not value[groups[-1][1] : left].strip():
            left = groups.pop()[0]
        groups.append((left, right))
    removals = []
    for left, right in groups:
        before = len(value[:left].rstrip())
        after = len(value) - len(value[right:].lstrip())
        if (before and value[before - 1] in BRACKETS) or (
            after < len(value) and value[after] in BRACKETS.values()
        ):
            left, right = before, after
        elif before < left and right < after:
            right = after
        removals.append((max(left, removals[-1][1] if removals else 0), right))
    return remove_spans(value, removals).strip(), target


def author_parts(value: str) -> tuple[str, bool]:
    return WBEST.sub("", value).strip(), bool(WBEST.search(value))


def author_name(value: str) -> str:
    if value and "a" <= value[0] <= "z" and value.islower():
        return value[0].upper() + value[1:]
    return value


def top_spans(value: str) -> list[tuple[int, int]]:
    top = []
    for left, right in sorted(bracket_spans(value), key=lambda span: (span[0], -span[1])):
        if not top or left >= top[-1][1]:
            top.append((left, right))
    return top


def prefix_title(
    value: str, author: str, aliases: set[str], force: bool = False
) -> tuple[str, bool]:
    keys = {alias_key(name) for name in aliases | {author}}
    spans = top_spans(value)
    labels = [
        (left, right, value[left + 1 : right - 1].strip())
        for left, right in spans
        if value[left] in "[【"
    ]
    for left, right, label in labels:
        if alias_key(label) in keys:
            return f"[{author}] {value[:left]}{value[right:]}", False
    for left, right, label in labels:
        group = CIRCLE_SIGNATURE.fullmatch(label)
        if group and alias_key(group[1]) in keys:
            credit = "" if alias_key(group[2]) in keys else f"[{group[2].strip()}]"
            return f"[{author}] {value[:left]}{credit}{value[right:]}", False
    for _, _, label in labels:
        if any(alias_key(part) in keys for part in re.split(r"[()（）、,，&]", label)):
            return f"[{author}] {value}", False

    if not force and leading_tag(value):
        return value, True
    return f"[{author}] {value}", False


def clean_title(value: str) -> str:
    """合并空格并去掉末尾杂质；去掉后只剩标签时，x 就是标题本身，保留。"""
    value = " ".join(value.split())
    cleaned = NOISE.sub("", value)
    return cleaned if remove_spans(cleaned, top_spans(cleaned)).strip() else value


@dataclass(frozen=True)
class WorkName:
    base: str
    dup: str | None
    foreign: bool
    language: str | None


def work_name(
    value: str, author: str, aliases: set[str], *, lang: str | None = None, prefix: bool = False
) -> WorkName:
    value = nfc(value)
    dup = DUP.search(value)
    value, wbest = author_parts(DUP.sub("", value))
    value, language = language_parts(value, lang)
    value, foreign = prefix_title(value.strip(), author, aliases, prefix)
    return finish_work_name(value, dup, wbest, foreign, language)


def finish_work_name(
    value: str, dup: re.Match[str] | None, wbest: bool, foreign: bool, language: str | None
) -> WorkName:
    parts = [clean_title(value)]
    for suffix in ("wbest" if wbest else None, language):
        if suffix:
            parts.append(f"[{suffix}]")
    return WorkName(" ".join(parts).strip(), dup[1].lower() if dup else None, foreign, language)


def read_object(path: Path) -> dict[str, Any]:
    return require_object(json.loads(path.read_text(encoding="utf-8")), str(path))


def require_object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} 必须是 JSON 对象")
    return value


def entries(path: Path) -> list[Path]:
    return sorted(path.iterdir())


def visible(path: Path) -> bool:
    return not path.name.startswith(".") and not path.is_symlink()


def relative(value: Any) -> Path:
    if not isinstance(value, str):
        raise ValueError("路径必须是字符串")
    path = Path(value)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\0" in value:
        raise ValueError(f"无效的相对路径：{value}")
    return path


def author_component(value: Any) -> str:
    if not isinstance(value, str) or relative(value).parts != (value,) or value.startswith("."):
        raise ValueError(f"无效的作者目录名：{value}")
    return value


def visible_dirs(path: Path) -> list[Path]:
    return [child for child in entries(path) if visible(child) and child.is_dir()]


def shell_contents(path: Path) -> list[Path]:
    return [
        child
        for child in entries(path)
        if child.name != ".DS_Store" or child.is_symlink() or not child.is_file()
    ]


def aliases_for(author: str, table: dict[str, Any]) -> set[str]:
    return {
        alias
        for name, aliases in table.items()
        if alias_key(name) == alias_key(author)
        for alias in aliases
    }


@dataclass
class Work:
    source: Path
    title: Path
    author: str


def collect_works(
    directory: Path,
    destination: str,
    root: Path,
    nested: dict[str, Any],
    used: set[str],
    shells: set[Path],
    works: list[Work],
) -> None:
    path = nfc(str(directory.relative_to(root)))
    choice = nested.get(path, {})
    op = choice.get("op", "keep")
    if path in nested:
        used.add(path)
        if not visible_dirs(directory):
            raise ValueError(f"目录没有可处理的子目录：{path}")
    if op == "keep":
        works.append(Work(directory, directory, destination))
        return
    children = shell_contents(directory)
    if any(not visible(child) or not child.is_dir() for child in children):
        raise ValueError(f"目录含文件或不可移动项：{path}")
    shells.add(directory)
    if op == "unwrap":
        if len(children) != 1:
            raise ValueError(f"unwrap 要求恰好一个子目录：{path}")
        works.append(Work(children[0], directory, destination))
    else:
        for child in children:
            collect_works(
                child, choice.get("author", destination), root, nested, used, shells, works
            )


def validate_decisions(decisions: dict[str, Any]) -> tuple[dict, dict, dict]:
    if decisions.keys() - {"authors", "nested", "works"}:
        raise ValueError("决策含未知字段")
    authors, nested, works = [
        require_object(decisions.get(field, {}), field) for field in ("authors", "nested", "works")
    ]
    for source, dest in authors.items():
        author_component(source)
        author_component(dest)
    for path, raw in nested.items():
        relative(path)
        choice = require_object(raw, path)
        op = choice.get("op", "keep")
        if op not in ("lift", "unwrap", "keep") or choice.keys() - {"op", "author"}:
            raise ValueError(f"无效的嵌套决策：{path}")
        if "author" in choice:
            if op != "lift":
                raise ValueError(f"只有 lift 可指定作者：{path}")
            author_component(choice["author"])
    for path, raw in works.items():
        relative(path)
        choice = require_object(raw, path)
        if (
            choice.keys() - {"prefix", "lang"}
            or ("prefix" in choice and not isinstance(choice["prefix"], bool))
            or ("lang" in choice and choice["lang"] not in tuple(LANGUAGES))
        ):
            raise ValueError(f"无效的作品决策：{path}")
    # 部分文件系统驱动返回分解形式的文件名，决策里的路径统一按 NFC 匹配。
    return (
        {nfc(source): nfc(dest) for source, dest in authors.items()},
        {nfc(path): dict(choice) for path, choice in nested.items()},
        {nfc(path): choice for path, choice in works.items()},
    )


def duplicate_name(base: str, source: str, used: set[str]) -> str:
    salt = ""
    while True:
        digest = hashlib.sha1((source + salt).encode(), usedforsecurity=False).hexdigest()
        for index in range(0, len(digest), 4):
            candidate = f"{base} [dup-{digest[index : index + 4]}]"
            if name_key(candidate) not in used:
                return candidate
        salt += ":"


type NameCandidate = tuple[Path, str, str | None]


def assign_names(
    group: list[NameCandidate], destination: Path, used: set[str], root: Path
) -> dict[Path, Path]:
    def rank(item: NameCandidate) -> tuple[bool, bool, Path]:
        source, base, _ = item
        target = destination / base
        return (
            name_key(str(source)) != name_key(str(target)),
            nfc(str(source)) != nfc(str(target)),
            source,
        )

    result = {}
    duplicates = []
    for source, base, dup in sorted(group, key=rank):
        key = name_key(base)
        if key in used:
            duplicates.append((source, base, dup))
        else:
            used.add(key)
            result[source] = destination / base

    pending = []
    for source, base, dup in duplicates:
        previous = f"{base} [dup-{dup}]"
        if dup and name_key(previous) not in used:
            used.add(name_key(previous))
            result[source] = destination / previous
        else:
            pending.append((source, base))
    for source, base in pending:
        candidate = duplicate_name(base, str(source.relative_to(root)), used)
        used.add(name_key(candidate))
        result[source] = destination / candidate
    return result


def serialize_moves(root: Path, moves: dict[Path, Path]) -> list[dict[str, str]]:
    """去掉原地不动的项；有任何目标名为空、隐藏或超长，就拒绝整份计划。"""
    result = []
    invalid = []
    for source, target in sorted(moves.items()):
        src = source.relative_to(root)
        dest = target.relative_to(root)
        if nfc(str(src)) == nfc(str(dest)):
            continue
        if not dest.parts or any(
            part.startswith(".") or len(part.encode()) > 255 for part in dest.parts
        ):
            invalid.append(str(src))
        else:
            result.append({"src": str(src), "dest": str(dest)})
    if invalid:
        raise ValueError(f"目标名称不可用，请缩短或修正名称：{invalid}")
    return result


def build_plan(root: Path, aliases: dict[str, Any], decisions: dict[str, Any]) -> dict[str, Any]:
    renames, nested, choices = validate_decisions(decisions)
    authors = {path.name: path for path in visible_dirs(root)}
    collections = {name for name in authors if COLLECTION.search(name)}
    ordinary = authors.keys() - collections
    disk_names = {nfc(name): name for name in sorted(ordinary)}
    unknown_authors = renames.keys() - disk_names.keys()
    if unknown_authors:
        raise ValueError(f"作者决策不可用：{sorted(unknown_authors)}")

    for choice in nested.values():
        if "author" in choice:
            author = nfc(choice["author"])
            choice["author"] = disk_names.get(author, author)

    def identity(value: str) -> tuple[str, bool]:
        base, marked = author_parts(value)
        if not base or COLLECTION.search(base):
            raise ValueError(f"无效的作者目标：{value}")
        author_component(base)
        return author_name(base), marked

    names = {name: identity(renames.get(nfc(name), name)) for name in sorted(ordinary)}
    works: list[Work] = []
    shells: set[Path] = set()
    used_nested: set[str] = set()
    for name in sorted(ordinary):
        for directory in visible_dirs(authors[name]):
            collect_works(directory, name, root, nested, used_nested, shells, works)
    if nested.keys() - used_nested:
        raise ValueError(f"嵌套决策不可用：{sorted(nested.keys() - used_nested)}")
    work_paths = {nfc(str(work.title.relative_to(root))) for work in works}
    if choices.keys() - work_paths:
        raise ValueError(f"作品决策不可用：{sorted(choices.keys() - work_paths)}")

    destinations = dict(names)
    for work in works:
        if work.author not in destinations:
            destinations[work.author] = identity(work.author)
    canonical: dict[str, str] = {}
    marked_authors = set()
    for source, (base, marked) in sorted(
        destinations.items(), key=lambda item: (item[0] != item[1][0], item[0])
    ):
        key = name_key(base)
        canonical.setdefault(key, base)
        if marked or (source in authors and author_parts(source)[1]):
            marked_authors.add(key)

    def destination(name: str) -> Path:
        key = name_key(destinations[name][0])
        marker = " [wbest]" if key in marked_authors else ""
        return root / (canonical[key] + marker)

    errors: list[dict[str, str]] = []
    blocked: set[str] = set()

    def block(name: str, reason: str) -> None:
        blocked.add(name)
        errors.append({"path": name, "reason": reason})

    collection_moves = {}
    root_occupancy = {name_key(path.name): path for path in entries(root)}
    for name in sorted(collections):
        source = authors[name]
        marker = COLLECTION.search(name)
        assert marker is not None
        target = root / (author_name(name[: marker.start()]) + marker[0])
        key = name_key(target.name)
        if key in root_occupancy and root_occupancy[key] != source:
            block(name, f"合集目标已被占用：{target.name}")
        elif nfc(name) != nfc(target.name):
            collection_moves[source] = target

    files = {
        name: [path for path in entries(authors[name]) if visible(path) and path.is_file()]
        for name in sorted(ordinary)
    }
    for name in sorted(ordinary):
        target = destination(name)
        occupant = root_occupancy.get(name_key(target.name))
        if occupant is not None and occupant.name not in ordinary:
            block(name, f"作者目标已被占用：{target.name}")
        elif nfc(name) != nfc(target.name) and name_key(name) == name_key(target.name):
            if any(not visible(child) for child in shell_contents(authors[name])):
                block(name, "作者目录含跳过项，无法安全改名")

    # 某个作者保留原样后，需要以它的原路径重新检查其他作者的目标。
    while True:
        previous = set(blocked)
        file_targets: dict[str, list[tuple[str, Path]]] = defaultdict(list)
        for name, paths in files.items():
            target = authors[name] if name in blocked else destination(name)
            occupant = root_occupancy.get(name_key(target.name))
            if name not in blocked and occupant is not None and occupant.name in blocked:
                block(name, f"作者目标已被占用：{target.name}")
                target = authors[name]
            for path in paths:
                file_targets[name_key(str(target / path.name))].append((name, path))
        for items in file_targets.values():
            if len(items) > 1:
                for name, path in items:
                    if name not in blocked and nfc(name) != nfc(destination(name).name):
                        block(name, f"目标已有同名文件：{path.name}")
        if previous == blocked:
            break

    moves = dict(collection_moves)
    reserved: dict[Path, set[str]] = defaultdict(set)
    work_groups: dict[Path, list[NameCandidate]] = defaultdict(list)
    foreign: list[str] = []
    unknown: list[str] = []
    for name in sorted(ordinary):
        source = authors[name]
        if name in blocked:
            continue
        target = destination(name)
        for path in entries(source):
            if not visible(path) or not (path.is_dir() or path.is_file()):
                reserved[source].add(name_key(path.name))
        for path in files[name]:
            dest = target / path.name
            reserved[target].add(name_key(path.name))
            if nfc(str(path)) != nfc(str(dest)):
                moves[path] = dest

    for work in works:
        original = work.source.relative_to(root).parts[0]
        path = str(work.title.relative_to(root))
        if original in blocked:
            continue
        target = destination(work.author)
        occupant = root_occupancy.get(name_key(target.name))
        if occupant is not None and (occupant.name in blocked or occupant.name not in ordinary):
            raise ValueError(f"作品的目标作者不可用：{path} → {target.name}")
        author = author_parts(target.name)[0]
        old_author = author_parts(original)[0]
        known = aliases_for(author, aliases)
        if work.author == original:
            known |= aliases_for(old_author, aliases) | {old_author}
        name = work_name(work.title.name, author, known, **choices.get(nfc(path), {}))
        if name.foreign:
            foreign.append(path)
        if not name.language:
            unknown.append(path)
        work_groups[target].append((work.source, name.base, name.dup))

    for target, group in work_groups.items():
        moves.update(
            (source, dest)
            for source, dest in assign_names(group, target, reserved[target], root).items()
            if nfc(str(source)) != nfc(str(dest))
        )

    renamed = {
        authors[name]: destination(name)
        for name in sorted(ordinary - blocked)
        if nfc(name) != nfc(destination(name).name)
    }
    occupied = (set(authors.values()) - renamed.keys()) | {
        dest if dest.parent == root else dest.parent for dest in moves.values()
    }
    for source, target in renamed.items():
        if not shell_contents(source) and target not in occupied:
            moves[source] = target
            occupied.add(target)
        else:
            shells.add(source)

    removals: set[Path] = set()
    for shell in sorted(shells, key=lambda path: (-len(path.parts), path)):
        if shell.relative_to(root).parts[0] in blocked:
            continue
        if all(child in moves or child in removals for child in shell_contents(shell)):
            removals.add(shell)

    return {
        "version": VERSION,
        "root": str(root),
        "moves": serialize_moves(root, moves),
        "remove_empty": [str(path.relative_to(root)) for path in sorted(removals)],
        "foreign": sorted(foreign),
        "language_unknown": sorted(unknown),
        "errors": errors,
    }


def inspect_work(
    work: Path,
    root: Path,
    language: str | None,
    result: dict[str, Any],
    spans: list[tuple[int, int]],
    titles: dict[str, list[str]],
) -> None:
    """收集两种布局共用的材料：语言线索、同名标题和嵌套。"""
    path = str(work.relative_to(root))
    if not language:
        key = (
            "translation_clues"
            if re.search(r"翻[译訳譯]|汉化|漢化|translat", work.name, re.IGNORECASE)
            else "language_unknown"
        )
        result[key].append(path)
    title = name_key(" ".join(remove_spans(work.name, spans).split()))
    if title:
        titles[title].append(path)
    pending = [work]
    while pending:
        parent = pending.pop()
        subdirs = visible_dirs(parent)
        if not subdirs:
            continue
        direct_files = [child for child in entries(parent) if visible(child) and child.is_file()]
        result["nested"][str(parent.relative_to(root))] = {
            "children": [child.name for child in subdirs],
            "image_count": sum(file.suffix.lower() in IMAGES for file in direct_files),
            "file_count": len(direct_files),
        }
        pending.extend(reversed(subdirs))


def scan(root: Path, aliases: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "authors": {},
        "nested": {},
        "foreign": [],
        "language_unknown": [],
        "translation_clues": [],
        "similar_titles": [],
    }
    for directory in ordinary_dirs(root):
        author = author_parts(directory.name)[0]
        known = aliases_for(author, aliases)
        labels: Counter[str] = Counter()
        titles: dict[str, list[str]] = defaultdict(list)
        for work in visible_dirs(directory):
            name = work_name(work.name, author, known)
            if name.foreign:
                result["foreign"].append(str(work.relative_to(root)))
            spans = top_spans(work.name)
            labels.update(
                work.name[left:right] for left, right in spans if work.name[left] in "[【"
            )
            inspect_work(work, root, name.language, result, spans, titles)
        result["authors"][directory.name] = dict(labels)
        result["similar_titles"].extend(paths for paths in titles.values() if len(paths) > 1)
    return result


def leading_tag(value: str) -> tuple[int, int] | None:
    """开头的方括号标签，前面只允许有 `(C97)` 这类圆括号组。"""
    start = 0
    for left, right in top_spans(value):
        if value[start:left].strip():
            return None
        if value[left] in "[【":
            return left, right
        start = right
    return None


def canonical_author(tag: str, aliases: dict[str, Any]) -> str:
    key = alias_key(tag)
    for name, others in aliases.items():
        if key in {alias_key(other) for other in (name, *others)}:
            return author_name(nfc(name))
    return author_name(tag)


def flat_name(
    value: str, aliases: dict[str, Any], *, lang: str | None = None, title: str | None = None
) -> tuple[WorkName, str | None]:
    """平铺布局的成品名与作者；title 是模型修正后的名称，代替原名参与命名，原有标记保留。"""
    value = nfc(value)
    dup = DUP.search(value)
    wbest = bool(WBEST.search(value) or (title and WBEST.search(title)))
    value = author_parts(DUP.sub("", nfc(title) if title else value))[0]
    cleaned = clean_title(value)
    if converted := PDF_DIR.fullmatch(cleaned) or NUMBERED_PDF.fullmatch(cleaned):
        value = converted[1]
    value, language = language_parts(value, lang)
    author = None
    span = leading_tag(value)
    if span and (tag := " ".join(value[span[0] + 1 : span[1] - 1].split())):
        author = canonical_author(tag, aliases)
        value = f"[{author}] {value[: span[0]]}{value[span[1] :]}"
    return finish_work_name(value, dup, wbest, author is None, language), author


def ordinary_dirs(root: Path) -> list[Path]:
    return [path for path in visible_dirs(root) if not COLLECTION.search(path.name)]


def signature(author: str) -> str:
    """`社团 (作者)` 取作者，用于发现同一作者的不同写法。"""
    group = CIRCLE_SIGNATURE.fullmatch(author)
    return alias_key(group[2] if group else author)


def author_variants(authors: Iterable[str]) -> list[list[str]]:
    people: dict[str, list[str]] = defaultdict(list)
    for author in sorted(authors):
        people[signature(author)].append(author)
    return [names for names in people.values() if len(names) > 1]


def scan_flat(root: Path, aliases: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "authors": {},
        "author_variants": [],
        "no_author": [],
        "nested": {},
        "language_unknown": [],
        "translation_clues": [],
        "similar_titles": [],
    }
    authors: Counter[str] = Counter()
    titles: dict[str, list[str]] = defaultdict(list)
    for work in ordinary_dirs(root):
        name, author = flat_name(work.name, aliases)
        if author is None:
            result["no_author"].append(work.name)
        else:
            authors[author] += 1
        inspect_work(work, root, name.language, result, top_spans(work.name), titles)
    result["author_variants"] = author_variants(authors)
    result["authors"] = dict(sorted(authors.items()))
    result["similar_titles"] = [paths for paths in titles.values() if len(paths) > 1]
    return result


def build_flat_plan(
    root: Path, aliases: dict[str, Any], decisions: dict[str, Any]
) -> dict[str, Any]:
    if decisions.keys() - {"works"}:
        raise ValueError("平铺布局的决策只支持 works")
    choices: dict[str, dict[str, Any]] = {}
    for path, raw in require_object(decisions.get("works", {}), "works").items():
        choice = require_object(raw, path)
        title = choice.get("title")
        if (
            choice.keys() - {"title", "lang"}
            or ("lang" in choice and choice["lang"] not in tuple(LANGUAGES))
            or ("title" in choice and not (isinstance(title, str) and title.strip()))
        ):
            raise ValueError(f"无效的作品决策：{path}")
        if title:
            author_component(title)
        choices[nfc(path)] = choice
    works = ordinary_dirs(root)
    missing = choices.keys() - {nfc(work.name) for work in works}
    if missing:
        raise ValueError(f"作品决策不可用：{sorted(missing)}")

    work_set = set(works)
    reserved = {name_key(path.name) for path in entries(root) if path not in work_set}
    group: list[NameCandidate] = []
    no_author, unknown = [], []
    for work in works:
        name, author = flat_name(work.name, aliases, **choices.get(nfc(work.name), {}))
        if author is None:
            no_author.append(work.name)
        if not name.language:
            unknown.append(work.name)
        group.append((work, name.base, name.dup))

    moves = assign_names(group, root, reserved, root)
    return {
        "version": VERSION,
        "root": str(root),
        "moves": serialize_moves(root, moves),
        "remove_empty": [],
        "no_author": no_author,
        "language_unknown": unknown,
    }


def build_gather_plan(
    root: Path,
    sources: list[str],
    destination: str,
    aliases: dict[str, Any],
    exclude: list[str],
    bundles: list[list[str]],
) -> dict[str, Any]:
    libraries: list[Path] = []
    for raw in (*sources, destination):
        library = root / author_component(raw)
        if len(libraries) == len(sources) and not exists(library):
            libraries.append(library)  # 目标作者库可以由 apply 新建
            break
        if library.is_symlink() or not library.is_dir():
            raise ValueError(f"漫画库须是真实目录：{raw}")
        if any(library.samefile(other) for other in libraries):
            raise ValueError(f"漫画库须互不相同：{raw}")
        libraries.append(library)
    target = libraries[-1]

    def author_key(author: str) -> str:
        return alias_key(canonical_author(author, aliases))

    groups: dict[str, list[tuple[Path, str, str | None, str]]] = defaultdict(list)
    source_authors: set[str] = set()
    # 作者合集：子目录逐个归入该作者，不受数量门槛限制，移空后删除原目录。
    available = {
        nfc(str(path.relative_to(root))): path
        for library in libraries[:-1]
        for path in ordinary_dirs(library)
    }
    bundled: set[Path] = set()
    bundle_files: dict[str, list[Path]] = defaultdict(list)
    marked_bundles: dict[str, str] = {}
    for raw, name in bundles:
        path = available.get(nfc(raw))
        if path is None or path in bundled:
            raise ValueError(f"合集不在来源库或重复指定：{raw}")
        children = shell_contents(path)
        if not visible_dirs(path) or any(
            not visible(child) or not (child.is_dir() or child.is_file()) for child in children
        ):
            raise ValueError(f"合集没有子目录或含不可移动项：{raw}")
        author = canonical_author(author_component(author_parts(nfc(name))[0]), aliases)
        if WBEST.search(path.name):
            marked_bundles[alias_key(author)] = raw
        bundled.add(path)
        source_authors.add(author)
        for child in children:
            if child.is_dir():
                groups[alias_key(author)].append((child, nfc(child.name), None, author))
            else:
                bundle_files[alias_key(author)].append(child)
    bundle_keys = set(groups)

    for library in sorted(libraries[:-1]):
        for path in ordinary_dirs(library):
            if path in bundled:
                continue
            name, author = flat_name(path.name, aliases)
            if author is not None:
                groups[alias_key(author)].append((path, name.base, name.dup, author))
                source_authors.add(author)

    excluded = {alias_key(ANTHOLOGY), author_key(ANTHOLOGY)}
    for author in exclude:
        key = author_key(author)
        if key not in groups:
            raise ValueError(f"排除的作者未出现在来源库：{author}")
        excluded.add(key)
    if bundle_keys & excluded:
        raise ValueError("合集的作者同时被排除")

    shelves: dict[str, Path] = {}
    shelf_authors: set[str] = set()
    for shelf in ordinary_dirs(target) if target.is_dir() else []:
        author = canonical_author(author_parts(shelf.name)[0], aliases)
        key = alias_key(author)
        if key in shelves:
            raise ValueError(
                f"同一作者有多个书架，请先整理作者库：{shelves[key].name}、{shelf.name}"
            )
        shelves[key] = shelf
        shelf_authors.add(author)

    # 只差大小写或空白的写法已经合计，每位作者只留一种写法来比较。
    distinct = {alias_key(author): author for author in sorted(source_authors | shelf_authors)}
    active = {signature(author) for author in source_authors if alias_key(author) not in excluded}
    variants = [
        names for names in author_variants(distinct.values()) if signature(names[0]) in active
    ]

    new_authors, existing_authors = {}, {}
    moves: dict[Path, Path] = {}
    errors: list[dict[str, str]] = []
    occupied_shelves = (
        {name_key(path.name) for path in entries(target)} if target.is_dir() else set()
    )
    for key, group in sorted(groups.items()):
        shelf = shelves.get(key)
        if key in excluded or (
            shelf is None and key not in bundle_keys and len(group) < FREQUENT_WORKS
        ):
            continue
        counts = existing_authors if shelf else new_authors
        if shelf and key in marked_bundles and not WBEST.search(shelf.name):
            raise ValueError(
                f"合集带 [wbest]，请先给作者目录 {shelf.name} 加上标记：{marked_bundles[key]}"
            )
        if shelf is None:
            _, _, _, author = group[0]
            if key in marked_bundles:
                author += " [wbest]"
            if name_key(author) in occupied_shelves:
                raise ValueError(f"作者目标已被占用：{author}")
            shelf = target / author
            reserved = set()
        else:
            reserved = {name_key(path.name) for path in entries(shelf)}
        for path in bundle_files[key]:
            if name_key(path.name) in reserved:
                errors.append(
                    {"path": str(path.relative_to(root)), "reason": "作者目录已有同名文件"}
                )
            else:
                reserved.add(name_key(path.name))
                moves[path] = shelf / path.name

        author = author_parts(shelf.name)[0]
        canonical = canonical_author(author, aliases)
        known = aliases_for(canonical, aliases) | {credit for _, _, _, credit in group}
        named = []
        for source, base, dup, _ in group:
            name = work_name(base, author, known)
            named.append((source, name.base, dup or name.dup))
        counts[shelf.name] = len(named)
        moves.update(assign_names(named, shelf, reserved, root))

    return {
        "version": VERSION,
        "root": str(root),
        "moves": serialize_moves(root, moves),
        "remove_empty": [
            str(path.relative_to(root))
            for path in sorted(bundled)
            if all(child in moves for child in shell_contents(path))
        ],
        "new_authors": new_authors,
        "existing_authors": existing_authors,
        "author_variants": variants,
        "errors": errors,
    }


def write_json(path: Path, data: dict[str, Any], *, exclusive: bool = False) -> None:
    with path.open("x" if exclusive else "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        if exclusive:
            stream.flush()
            os.fsync(stream.fileno())


def exists(path: Path) -> bool:
    return path.exists(follow_symlinks=False)


def file_id(path: Path) -> list[int]:
    stat = path.lstat()
    return [stat.st_dev, stat.st_ino]


def checked_path(root: Path, value: Any) -> Path:
    path = root / relative(value)
    for component in (path, *path.parents):
        if component == root:
            break
        if component.is_symlink():
            raise ValueError(f"路径经过符号链接：{component}")
    return path


def operation_root(data: dict[str, Any]) -> Path:
    if data.get("version") != VERSION or not isinstance(data.get("root"), str):
        raise ValueError("版本不符或缺少总目录")
    root = Path(data["root"])
    if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
        raise ValueError(f"总目录不可用：{root}")
    return root


def move_item(source: Path, destination: Path) -> None:
    if exists(destination):
        raise FileExistsError(f"移动目标已被占用：{destination}")
    source.rename(destination)


def apply_plan(plan: dict[str, Any], log_path: Path) -> int:
    root = operation_root(plan)
    stage = root / f".organize-comics-{uuid.uuid4().hex}"
    if not isinstance(plan.get("moves"), list) or not isinstance(plan.get("remove_empty"), list):
        raise ValueError("计划缺少移动项或待删目录")
    staged = []
    sources: set[Path] = set()
    targets: set[Path] = set()
    for raw in plan["moves"]:
        move = require_object(raw, "移动项")
        source = checked_path(root, move.get("src"))
        target = checked_path(root, move.get("dest"))
        if not exists(source) or source in sources or source == target:
            raise ValueError(f"移动源不可用：{source}")
        staged.append((source, stage / str(len(staged)), target))
        sources.add(source)
        targets.add(target)
    if len({name_key(str(path)) for path in targets}) != len(staged):
        raise ValueError("计划有重复目标")
    if any(sources.intersection(path.parents) for path in sources):
        raise ValueError("移动源相互嵌套")
    if any(targets.intersection(path.parents) for path in targets):
        raise ValueError("移动目标相互嵌套")

    removals = {checked_path(root, value) for value in plan["remove_empty"]}
    if any(
        not path.is_dir()
        or path in sources
        or sources.intersection(path.parents)
        or any(child not in sources and child not in removals for child in shell_contents(path))
        for path in removals
    ):
        raise ValueError("待删目录不可用或含有计划外项目")

    # 逐层核对目标，允许计划即将移走的原目录和只改大小写的路径。
    parents: set[Path] = set()
    for target in sorted(targets):
        parent = root
        fresh = False  # 父目录将新建；不区分大小写的卷上，它此刻可能仍指向待删的原目录
        for index, part in enumerate(target.relative_to(root).parts):
            if not fresh and parent.is_dir() and parent not in sources:
                matching = [
                    path for path in entries(parent) if name_key(path.name) == name_key(part)
                ]
            else:
                matching = []
            remaining = [path for path in matching if path not in sources and path not in removals]
            intended = parent / part
            if index == len(target.relative_to(root).parts) - 1:
                if remaining:
                    raise ValueError(f"移动目标已被占用：{target}")
                break
            if remaining:
                if (
                    len(remaining) != 1
                    or not remaining[0].is_dir()
                    or nfc(remaining[0].name) != nfc(part)
                ):
                    raise ValueError(f"目标父目录已被占用：{intended}")
                parent = remaining[0]
            else:
                parents.add(intended)
                parent = intended
                fresh = True

    data = {
        "version": VERSION,
        "root": str(root),
        "stage": stage.name,
        "moves": [
            {
                "src": str(src.relative_to(root)),
                "temp": str(temp.relative_to(root)),
                "dest": str(dest.relative_to(root)),
                "id": file_id(src),
            }
            for src, temp, dest in staged
        ],
        "removed": [
            {
                "path": str(path.relative_to(root)),
                "mode": path.stat().st_mode & 0o7777,
                "ds_store": base64.b64encode((path / ".DS_Store").read_bytes()).decode()
                if (path / ".DS_Store").is_file()
                else None,
            }
            for path in sorted(removals)
        ],
        "created": [{"path": str(path.relative_to(root))} for path in sorted(parents)],
    }
    log_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(log_path, data, exclusive=True)
    try:
        if staged:
            stage.mkdir()
        for src, temp, _ in staged:
            move_item(src, temp)
        for path in sorted(removals, key=lambda item: (-len(item.parts), item)):
            junk = path / ".DS_Store"
            if junk.is_file() and not junk.is_symlink():
                junk.unlink()
            path.rmdir()
        for _, temp, dest in staged:
            dest.parent.mkdir(parents=True, exist_ok=True)
            move_item(temp, dest)
        if staged:
            stage.rmdir()
    except OSError as exc:
        print(f"整理中断，可用日志撤销：{exc}", file=sys.stderr)
        return 1
    print(f"已移动 {len(staged)} 项，日志写入 {log_path}")
    return 0


def spelled_exactly(path: Path, root: Path) -> bool:
    """路径各级的大小写与磁盘一致；不区分大小写的卷上，路径存在不代表名称相同。"""
    return all(
        any(nfc(child.name) == nfc(part.name) for child in entries(part.parent))
        for part in (path, *path.parents)
        if root in part.parents
    )


def undo(data: dict[str, Any]) -> int:
    root = operation_root(data)
    stage = checked_path(root, data["stage"])
    if stage.parent != root or not re.fullmatch(r"\.organize-comics-[a-f0-9]{32}", stage.name):
        raise ValueError("日志中的暂存目录不可用")
    restore: list[tuple[Path, Path, Path]] = []
    for raw in data["moves"]:
        src, temp, dest = (checked_path(root, raw[key]) for key in ("src", "temp", "dest"))
        if temp.parent != stage:
            raise ValueError("日志中的暂存项不可用")
        # 用文件系统标识区分名称互换，也能在不区分大小写的卷上识别原名。
        found = [
            path
            for path in (temp, src, dest)
            if exists(path) and file_id(path) == raw["id"] and spelled_exactly(path, root)
        ]
        if not found:
            # 撤销更晚的日志会重建空壳目录，标识随之改变，只能按路径认定。
            # 有暂存目录说明上次撤销中断，目录也可能停在暂存处或已回到原处。
            candidates = (temp, dest, src) if exists(stage) else (dest,)
            found = [path for path in candidates if path.is_dir() and spelled_exactly(path, root)]
        if not found:
            raise ValueError(f"找不到要还原的项目：{src}")
        if found[0] != src:
            restore.append((found[0], temp, src))

    created = [checked_path(root, raw["path"]) for raw in data["created"]]
    removed = [
        (
            checked_path(root, raw["path"]),
            raw["mode"],
            base64.b64decode(raw["ds_store"], validate=True)
            if raw["ds_store"] is not None
            else None,
        )
        for raw in data["removed"]
    ]
    try:
        if restore:
            stage.mkdir(exist_ok=True)
        for current, temp, _ in restore:
            if current != temp:
                move_item(current, temp)
        for path in sorted(created, key=lambda item: (-len(item.parts), item)):
            if exists(path) and spelled_exactly(path, root):
                path.rmdir()
        for path, mode, junk in sorted(removed):
            if not path.is_dir():
                path.mkdir(mode=mode)
                path.chmod(mode)
            if junk is not None and not exists(path / ".DS_Store"):
                with (path / ".DS_Store").open("xb") as stream:
                    stream.write(junk)
        for _, temp, src in restore:
            move_item(temp, src)
        if stage.is_dir():
            stage.rmdir()
    except OSError as exc:
        print(f"撤销中断：{exc}", file=sys.stderr)
        return 1
    print(f"已还原 {len(restore)} 项")
    return 0


def load_aliases(path: Path | None) -> dict[str, Any]:
    if path is None:
        config = os.environ.get("XDG_CONFIG_HOME")
        path = (
            Path(config) if config else Path.home() / ".config"
        ) / "organize-comics/authors.json"
        if not path.exists():
            return {}
    table = read_object(path)
    if any(
        not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases)
        for aliases in table.values()
    ):
        raise ValueError("别名表的值须为字符串列表")
    for name in table:
        author_component(name)
    return table


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="整理漫画库。")
    commands = parser.add_subparsers(dest="command", required=True, title="命令")
    for command, help_text in (("scan", "扫描并输出判断材料"), ("plan", "生成整理计划")):
        reader = commands.add_parser(command, help=help_text)
        reader.add_argument("root", type=Path, help="漫画库总目录")
        reader.add_argument("--layout", choices=("author", "flat"), required=True, help="目录布局")
        reader.add_argument("--aliases", type=Path, help="别名表 JSON")
        if command == "plan":
            reader.add_argument("--out", type=Path, required=True, help="计划输出路径")
            reader.add_argument("--decisions", type=Path, help="决策 JSON")
    gather = commands.add_parser("gather", help="生成将平铺作品归入作者库的计划")
    gather.add_argument("root", type=Path, help="各库的共同父目录")
    gather.add_argument(
        "--from", dest="sources", action="append", required=True, help="来源平铺库名"
    )
    gather.add_argument("--to", required=True, help="目标作者库名，不存在时由 apply 新建")
    gather.add_argument("--out", type=Path, required=True, help="计划输出路径")
    gather.add_argument("--exclude", action="append", default=[], help="排除的作者")
    gather.add_argument(
        "--bundle",
        nargs=2,
        action="append",
        default=[],
        metavar=("目录", "作者"),
        help="来源库中的作者合集（库名/目录名），子目录归入该作者",
    )
    gather.add_argument("--aliases", type=Path, help="别名表 JSON")
    apply = commands.add_parser("apply", help="校验并执行计划")
    apply.add_argument("plan", type=Path, help="计划 JSON")
    apply.add_argument("--log", type=Path, required=True, help="新建的日志路径")
    undo_cmd = commands.add_parser("undo", help="从日志还原")
    undo_cmd.add_argument("log", type=Path, help="日志 JSON")
    args = parser.parse_args(argv)
    try:
        if args.command == "apply":
            return apply_plan(read_object(args.plan), args.log)
        if args.command == "undo":
            return undo(read_object(args.log))
        root = args.root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"总目录不可用：{root}")
        aliases = load_aliases(args.aliases)
        if args.command == "scan":
            data = scan_flat(root, aliases) if args.layout == "flat" else scan(root, aliases)
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            if args.command == "gather":
                plan = build_gather_plan(
                    root, args.sources, args.to, aliases, args.exclude, args.bundle
                )
            else:
                decisions = read_object(args.decisions) if args.decisions else {}
                build = build_flat_plan if args.layout == "flat" else build_plan
                plan = build(root, aliases, decisions)
            write_json(args.out, plan)
            for move in plan["moves"]:
                print(f"{move['src']} → {move['dest']}")
            for field in (
                "foreign",
                "no_author",
                "language_unknown",
                "new_authors",
                "existing_authors",
                "author_variants",
                "errors",
            ):
                if field not in plan:
                    continue
                print(f"{field} = {json.dumps(plan[field], ensure_ascii=False)}")
        return 0
    except (KeyError, TypeError, ValueError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
