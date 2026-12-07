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
from dataclasses import dataclass, replace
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
ARCHIVES = {".zip", ".rar", ".7z", ".cbz", ".cbr", ".cb7"}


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


def normalize_language(value: str, override: str | None = None) -> str:
    base, language = language_parts(value, override)
    return f"{base} [{language}]".strip() if language else base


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
        group = re.fullmatch(r"(.+?)\s*[（(]([^()（）]+)[）)]", label)
        if group and alias_key(group[1]) in keys:
            signature = "" if alias_key(group[2]) in keys else f"[{group[2].strip()}]"
            return f"[{author}] {value[:left]}{signature}{value[right:]}", False
    for _, _, label in labels:
        if any(alias_key(part) in keys for part in re.split(r"[()（）、,，&]", label)):
            return f"[{author}] {value}", False

    start = 0
    for left, right in spans:
        if value[start:left].strip():
            break
        if value[left] in "[【":
            if not force:
                return value, True
            break
        start = right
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
    name = clean_title(value)
    for suffix in ("wbest" if wbest else None, language):
        if suffix:
            name += f" [{suffix}]"
    return WorkName(name, dup[1].lower() if dup else None, foreign, language)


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
        {nfc(path): choice for path, choice in nested.items()},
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


def assign_names(
    group: list[tuple[Work, WorkName]], destination: Path, used: set[str], root: Path
) -> list[tuple[Work, str]]:
    def rank(item: tuple[Work, WorkName]) -> tuple[bool, bool, Path]:
        work, name = item
        source, target = str(work.source), str(destination / name.base)
        return name_key(source) != name_key(target), nfc(source) != nfc(target), work.source

    result = []
    duplicates = []
    for work, name in sorted(group, key=rank):
        key = name_key(name.base)
        if key in used:
            duplicates.append((work, name))
        else:
            used.add(key)
            result.append((work, name.base))

    pending = []
    for work, name in duplicates:
        previous = f"{name.base} [dup-{name.dup}]"
        if name.dup and name_key(previous) not in used:
            used.add(name_key(previous))
            result.append((work, previous))
        else:
            pending.append((work, name))
    for work, name in pending:
        candidate = duplicate_name(name.base, str(work.source.relative_to(root)), used)
        used.add(name_key(candidate))
        result.append((work, candidate))
    return result


def build_plan(root: Path, aliases: dict[str, Any], decisions: dict[str, Any]) -> dict[str, Any]:
    renames, nested, choices = validate_decisions(decisions)
    authors = {path.name: path for path in visible_dirs(root)}
    collections = {name for name in authors if COLLECTION.search(name)}
    ordinary = authors.keys() - collections
    unknown_authors = renames.keys() - {nfc(name) for name in ordinary}
    if unknown_authors:
        raise ValueError(f"作者决策不可用：{sorted(unknown_authors)}")

    def identity(value: str) -> tuple[str, bool]:
        base, marked = author_parts(value)
        if not base or COLLECTION.search(base) or len(value.encode()) > 255:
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
    work_groups: dict[Path, list[tuple[Work, WorkName]]] = defaultdict(list)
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
        known = aliases_for(author, aliases) | aliases_for(old_author, aliases)
        if work.author == original:
            known.add(old_author)
        name = work_name(work.title.name, author, known, **choices.get(nfc(path), {}))
        if name.foreign:
            foreign.append(path)
        if not name.language:
            unknown.append(path)
        work_groups[target].append((work, name))

    retained: set[Path] = set()
    while True:
        assignments = [
            (target, work, name)
            for target, group in work_groups.items()
            for work, name in assign_names(group, target, set(reserved[target]), root)
        ]
        oversized = [(work, name) for _, work, name in assignments if len(name.encode()) > 255]
        if not oversized:
            break
        skipped = {work.source for work, _ in oversized}
        for work, _ in oversized:
            retained.add(work.title)
            errors.append(
                {"path": str(work.title.relative_to(root)), "reason": "作品名超过 255 字节"}
            )
            for target in work_groups:
                if name_key(str(work.title.parent)) == name_key(str(target)):
                    reserved[target].add(name_key(work.title.name))
        for target, group in work_groups.items():
            work_groups[target] = [
                (work, name) for work, name in group if work.source not in skipped
            ]

    # 遇到超长作品时，保留该作品原路径。若作者只改大小写，也保留作者目录的原拼写。
    retained_authors = {path.relative_to(root).parts[0] for path in retained}
    original_spelling = {
        destination(name): authors[name]
        for name in retained_authors
        if name_key(name) == name_key(destination(name).name)
    }
    for source, dest in list(moves.items()):
        if dest.parent in original_spelling:
            target = original_spelling[dest.parent] / dest.name
            if nfc(str(source)) == nfc(str(target)):
                del moves[source]
            else:
                moves[source] = target
    for target, work, name in assignments:
        dest = original_spelling.get(target, target) / name
        if nfc(str(work.source)) != nfc(str(dest)):
            moves[work.source] = dest

    renamed = {
        authors[name]: destination(name)
        for name in sorted(ordinary - blocked)
        if nfc(name) != nfc(destination(name).name) and destination(name) not in original_spelling
    }
    occupied = (set(authors.values()) - renamed.keys()) | {
        dest if dest.parent == root else dest.parent for dest in moves.values()
    }
    for source, target in renamed.items():
        if not entries(source) and target not in occupied:
            moves[source] = target
            occupied.add(target)
        else:
            shells.add(source)

    removals: set[Path] = set()
    for shell in sorted(shells, key=lambda path: (-len(path.parts), path)):
        if shell.relative_to(root).parts[0] in blocked or shell in retained:
            continue
        if all(child in moves or child in removals for child in shell_contents(shell)):
            removals.add(shell)

    return {
        "version": VERSION,
        "root": str(root),
        "moves": [
            {"src": str(src.relative_to(root)), "dest": str(dest.relative_to(root))}
            for src, dest in sorted(moves.items())
        ],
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
    labels: Counter[str],
    titles: dict[str, list[str]],
) -> None:
    """收集两种布局共用的材料：语言线索、标签、同名标题、压缩包和嵌套。"""
    path = str(work.relative_to(root))
    if not language:
        key = (
            "translation_clues"
            if re.search(r"翻[译訳譯]|汉化|漢化|translat", work.name, re.IGNORECASE)
            else "language_unknown"
        )
        result[key].append(path)
    spans = top_spans(work.name)
    labels.update(work.name[left:right] for left, right in spans if work.name[left] in "[【")
    title = name_key(" ".join(remove_spans(work.name, spans).split()))
    if title:
        titles[title].append(path)
    children = visible_dirs(work)
    files = [child for child in entries(work) if visible(child) and child.is_file()]
    if files and not children and all(file.suffix.lower() in ARCHIVES for file in files):
        result["archives_only"].append(path)
    pending = [work] if children else []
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
        "archives_only": [],
        "similar_titles": [],
    }
    for directory in visible_dirs(root):
        if COLLECTION.search(directory.name):
            continue
        author = author_parts(directory.name)[0]
        known = aliases_for(author, aliases)
        labels: Counter[str] = Counter()
        titles: dict[str, list[str]] = defaultdict(list)
        for work in visible_dirs(directory):
            name = work_name(work.name, author, known)
            if name.foreign:
                result["foreign"].append(str(work.relative_to(root)))
            inspect_work(work, root, name.language, result, labels, titles)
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
            return nfc(name)
    return author_name(tag)


def flat_name(
    value: str, aliases: dict[str, Any], *, lang: str | None = None, title: str | None = None
) -> tuple[WorkName, str | None]:
    """平铺布局的成品名与作者；title 是模型修正后的名称，代替原名参与命名，原有标记保留。"""
    value = nfc(value)
    dup = DUP.search(value)
    wbest = bool(WBEST.search(value) or (title and WBEST.search(title)))
    value = author_parts(DUP.sub("", nfc(title) if title else value))[0]
    if converted := PDF_DIR.fullmatch(value) or NUMBERED_PDF.fullmatch(value):
        value = converted[1]
    value, language = language_parts(value, lang)
    author = None
    span = leading_tag(value)
    if span and (tag := " ".join(value[span[0] + 1 : span[1] - 1].split())):
        author = canonical_author(tag, aliases)
        value = f"[{author}] {value[: span[0]]}{value[span[1] :]}"
    name = clean_title(value)
    for suffix in ("wbest" if wbest else None, language):
        if suffix:
            name += f" [{suffix}]"
    return WorkName(name.strip(), dup[1].lower() if dup else None, author is None, language), author


def flat_works(root: Path) -> list[Path]:
    return [path for path in visible_dirs(root) if not COLLECTION.search(path.name)]


def signature(author: str) -> str:
    """`社团 (作者)` 取作者，用于发现同一作者的不同写法。"""
    group = re.fullmatch(r".+?\s*[（(]([^()（）]+)[）)]", author)
    return alias_key(group[1] if group else author)


def scan_flat(root: Path, aliases: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "authors": {},
        "author_variants": [],
        "no_author": [],
        "nested": {},
        "language_unknown": [],
        "translation_clues": [],
        "archives_only": [],
        "similar_titles": [],
    }
    authors: Counter[str] = Counter()
    labels: Counter[str] = Counter()
    titles: dict[str, list[str]] = defaultdict(list)
    for work in flat_works(root):
        name, author = flat_name(work.name, aliases)
        if author is None:
            result["no_author"].append(work.name)
        else:
            authors[author] += 1
        inspect_work(work, root, name.language, result, labels, titles)
    people: dict[str, list[str]] = defaultdict(list)
    for author in sorted(authors):
        people[signature(author)].append(author)
    result["author_variants"] = [names for names in people.values() if len(names) > 1]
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
    works = flat_works(root)
    missing = choices.keys() - {nfc(work.name) for work in works}
    if missing:
        raise ValueError(f"作品决策不可用：{sorted(missing)}")

    reserved = {name_key(path.name) for path in entries(root) if path not in set(works)}
    group: list[tuple[Work, WorkName]] = []
    no_author, unknown = [], []
    for work in works:
        name, author = flat_name(work.name, aliases, **choices.get(nfc(work.name), {}))
        if author is None:
            no_author.append(work.name)
        if not name.language:
            unknown.append(work.name)
        group.append((Work(work, work, ""), name))

    errors: list[dict[str, str]] = []
    while True:
        assigned = assign_names(group, root, set(reserved), root)
        # 名称为空或以点开头会变成无效或隐藏目录，与超长一样保留原名。
        rejected = {
            work.source: "作品名超过 255 字节" if len(name.encode()) > 255 else "整理后的名称不可用"
            for work, name in assigned
            if len(name.encode()) > 255 or not name or name.startswith((".", " "))
        }
        if not rejected:
            break
        for source, reason in sorted(rejected.items()):
            errors.append({"path": source.name, "reason": reason})
            reserved.add(name_key(source.name))
        group = [(work, name) for work, name in group if work.source not in rejected]

    return {
        "version": VERSION,
        "root": str(root),
        "moves": [
            {"src": work.source.name, "dest": name}
            for work, name in sorted(assigned, key=lambda item: item[0].source)
            if nfc(work.source.name) != nfc(name)
        ],
        "remove_empty": [],
        "no_author": no_author,
        "language_unknown": unknown,
        "errors": errors,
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

    groups: dict[str, list[tuple[Work, WorkName]]] = defaultdict(list)
    source_authors: set[str] = set()
    # 作者合集：子目录逐个归入该作者，不受数量门槛限制，移空后删除原目录。
    available = {
        nfc(str(path.relative_to(root))): path
        for library in libraries[:-1]
        for path in flat_works(library)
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
                groups[alias_key(author)].append(
                    (Work(child, child, author), WorkName(nfc(child.name), None, False, None))
                )
            else:
                bundle_files[alias_key(author)].append(child)
    bundle_keys = set(groups)

    for library in sorted(libraries[:-1]):
        for path in flat_works(library):
            if path in bundled:
                continue
            name, author = flat_name(path.name, aliases)
            if author is not None:
                groups[alias_key(author)].append((Work(path, path, author), name))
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
    for shelf in flat_works(target) if target.is_dir() else []:
        author = canonical_author(author_parts(shelf.name)[0], aliases)
        key = alias_key(author)
        if key in shelves:
            raise ValueError(
                f"同一作者有多个书架，请先整理作者库：{shelves[key].name}、{shelf.name}"
            )
        shelves[key] = shelf
        shelf_authors.add(author)

    people: dict[str, set[str]] = defaultdict(set)
    active_signatures = {
        signature(author) for author in source_authors if alias_key(author) not in excluded
    }
    for author in source_authors | shelf_authors:
        people[signature(author)].add(author)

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
            author = group[0][0].author + (" [wbest]" if key in marked_bundles else "")
            try:
                author_component(author)
                if len(author.encode()) > 255 or COLLECTION.search(author):
                    raise ValueError(f"无效的作者目录名：{author}")
                if name_key(author) in occupied_shelves:
                    raise ValueError(f"作者目标已被占用：{author}")
            except ValueError as exc:
                errors.extend(
                    {"path": str(work.source.relative_to(root)), "reason": str(exc)}
                    for work, _ in group
                )
                continue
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
        known = aliases_for(canonical, aliases) | {work.author for work, _ in group}
        named = []
        for work, flat in group:
            name = work_name(flat.base, author, known)
            named.append((work, replace(name, dup=flat.dup or name.dup)))
        while True:
            assigned = assign_names(named, shelf, set(reserved), root)
            rejected = {
                work.source: "作品名超过 255 字节"
                if len(name.encode()) > 255
                else "整理后的名称不可用"
                for work, name in assigned
                if len(name.encode()) > 255 or not name or name.startswith((".", " "))
            }
            if not rejected:
                break
            errors.extend(
                {"path": str(path.relative_to(root)), "reason": reason}
                for path, reason in sorted(rejected.items())
            )
            named = [(work, name) for work, name in named if work.source not in rejected]
        if assigned:
            counts[shelf.name] = len(assigned)
            moves.update((work.source, shelf / name) for work, name in assigned)

    return {
        "version": VERSION,
        "root": str(root),
        "moves": [
            {"src": str(source.relative_to(root)), "dest": str(dest.relative_to(root))}
            for source, dest in sorted(moves.items())
        ],
        "remove_empty": [
            str(path.relative_to(root))
            for path in sorted(bundled)
            if all(child in moves for child in shell_contents(path))
        ],
        "new_authors": new_authors,
        "existing_authors": existing_authors,
        "author_variants": sorted(
            sorted(names)
            for key, names in people.items()
            if len(names) > 1 and key in active_signatures
        ),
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
    parents: dict[Path, Path | None] = {}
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
                if any(path.is_file() for path in matching if path not in sources):
                    raise ValueError(f"目标父目录不可用：{intended}")
                parents[intended] = matching[0] if len(matching) == 1 else None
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
        "created": [
            {
                "path": str(path.relative_to(root)),
                "original": file_id(original) if original else None,
            }
            for path, original in sorted(parents.items())
        ],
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
        for path in (temp, src, dest):
            if not exists(path) or file_id(path) != raw["id"]:
                continue
            if path == src and any(
                not any(nfc(child.name) == nfc(part.name) for child in entries(part.parent))
                for part in (src, *src.parents)
                if part != root and root in part.parents
            ):
                continue
            if path != src:
                restore.append((path, temp, src))
            break
        else:
            raise ValueError(f"找不到要还原的项目：{src}")

    created = [(checked_path(root, raw["path"]), raw["original"]) for raw in data["created"]]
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
        for path, original in sorted(created, key=lambda item: (-len(item[0].parts), item[0])):
            if exists(path) and file_id(path) != original:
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
