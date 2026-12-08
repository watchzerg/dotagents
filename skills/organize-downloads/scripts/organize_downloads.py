#!/usr/bin/env python3
"""按整理阶段顺序模拟下载目录整理，并生成可撤销的净移动计划。"""

import argparse
import hashlib
import json
import re
import stat
import string
import sys
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

import rules
from execution import apply, undo

RAW_MEDIA = {
    "image": rules.DEFAULT_IMAGE_EXTENSIONS,
    "video": rules.DEFAULT_VIDEO_EXTENSIONS,
    "audio": rules.DEFAULT_MUSIC_EXTENSIONS,
    "archive": rules.DEFAULT_ARCHIVE_EXTENSIONS,
    "subtitle": rules.DEFAULT_SUBTITLE_EXTENSIONS,
}
JAV_MEDIA = {kind: RAW_MEDIA[kind] for kind in ("video", "image", "subtitle", "archive")}
FILE_ROUTES = {"image": "files_pic", "audio": "files_audio", "archive": "files_compressed"}
FOLDER_ROUTES = {
    "image": ("folders_pic", {"image"}),
    "audio": ("folders_audio", {"audio", "image"}),
    "archive": ("folders_compressed", {"archive", "image"}),
    "video": ("folders_video", {"video", "image", "subtitle"}),
}
VIDEO_BUCKETS = ("movie", "us_vr", "us", "jav_vr", "jav", "misc")
REASON_LABELS = {
    "junk_keyword": "命中垃圾关键字",
    "zero_bytes": "空文件",
    "system_file": "macOS 系统文件",
    "misc_extension": "命中删除扩展名",
    "small_misc": "体积较小的杂项",
    "small_video": "体积较小的视频",
    "image_without_serial": "图片无番号",
    "symlink": "符号链接",
    "special": "特殊文件",
    "contains_unsupported_entry": "目录包含符号链接或特殊文件",
    "basename_budget": "折叠后的目录名无法缩到长度上限",
}
OUTPUT_DEPTHS = {
    "jav": {"sorted": 4, "unsorted": 1, "archive": 1, "misc": 1, "pending_delete": 1},
    "raw": {
        **dict.fromkeys(
            (
                "files_misc",
                "folders_misc",
                "files_to_delete",
                "folders_to_delete",
                "pending_delete",
            ),
            1,
        ),
        **dict.fromkeys(FILE_ROUTES.values(), 1),
        **{folder: 1 for folder, _ in FOLDER_ROUTES.values()},
        **{f"files_video_{bucket}": 2 for bucket in VIDEO_BUCKETS},
    },
}


class Move(TypedDict):
    src: str
    dst: str
    kind: str
    size: int
    reason: str


class Skipped(TypedDict):
    path: str
    reason: str


class Plan(TypedDict):
    mode: str
    source: str
    target: str
    created: str
    snapshot: dict[str, list[int | str]]
    moves: list[Move]
    create_dirs: list[str]
    remove_dirs: list[str]
    skipped: list[Skipped]
    suffixed: list[str]
    reclassified: list[str]


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


@dataclass(eq=False)
class Node:
    name: str
    kind: str
    original: Path | None = None
    size: int = 0
    parent: Node | None = None
    children: dict[str, Node] = field(default_factory=dict)
    occupied: Counter[str] = field(default_factory=Counter)
    reason: str = ""
    suffixed: bool = False

    @property
    def path(self) -> Path:
        if self.parent is None:
            assert self.original is not None
            return self.original
        return self.parent.path / self.name

    def add(self, node: Node) -> None:
        self.children[node.name] = node
        self.occupied[name_key(node.name)] += 1
        node.parent = self

    def detach(self) -> None:
        assert self.parent is not None
        del self.parent.children[self.name]
        self.parent.occupied[name_key(self.name)] -= 1

    def entries(self) -> list[Node]:
        return sorted(self.children.values(), key=lambda node: node.name)

    def postorder(self) -> Iterator[Node]:
        entries = self.entries()
        # 旧版 os.walk 先遍历全部子目录，再处理当前目录的文件。
        for node in entries:
            if node.kind == "dir":
                yield from node.postorder()
        for node in entries:
            if node.kind != "dir":
                yield node
        yield self

    def bytes(self) -> int:
        if self.kind == "dir":
            return sum(child.bytes() for child in self.children.values())
        return self.size


def validate_roots(mode: str, source: Path, target: Path) -> None:
    if not source.is_dir() or not target.is_dir():
        raise ValueError("Source and target must be existing directories.")
    if any(source.samefile(parent) for parent in (target, *target.parents)):
        raise ValueError("Target must be outside source.")
    if source.is_relative_to(target):
        first = source.relative_to(target).parts[0]
        if name_key(first) in OUTPUT_DEPTHS[mode]:
            raise ValueError("Source must be outside the output directories.")
    if any(source.is_relative_to((target / name).resolve()) for name in OUTPUT_DEPTHS[mode]):
        raise ValueError("Source must be outside the output directories.")
    if source.stat().st_dev != target.stat().st_dev:
        raise ValueError("Source and target must be on the same filesystem.")


class Tree:
    def __init__(self, mode: str, source: Path, target: Path) -> None:
        validate_roots(mode, source, target)
        self.source = Node(source.name, "dir", source)
        self.target = Node(target.name, "dir", target)
        self.snapshot: dict[str, list[int | str]] = {}
        self.original_nodes: list[Node] = []
        self.created_dirs: list[Node] = []
        self.removed: list[Path] = []
        self.skipped: list[Skipped] = []
        self.scan(self.source, None)
        depths = OUTPUT_DEPTHS[mode]
        # 目标只读到可能参与占用检查的目录层级。
        for path in sorted(target.iterdir()):
            key = name_key(path.name)
            if key in depths:
                self.scan_entry(self.target, path, depths[key])

    def scan(self, root: Node, depth: int | None) -> None:
        path = root.path
        info = path.stat()
        self.snapshot[str(path)] = ["dir", info.st_size, info.st_mtime_ns, info.st_dev]
        for child in sorted(path.iterdir()):
            self.scan_entry(root, child, depth)

    def scan_entry(self, parent: Node, path: Path, depth: int | None) -> None:
        path.name.encode()
        info = path.lstat()
        kind = (
            "dir"
            if stat.S_ISDIR(info.st_mode)
            else "file"
            if stat.S_ISREG(info.st_mode)
            else "symlink"
            if stat.S_ISLNK(info.st_mode)
            else "special"
        )
        node = Node(path.name, kind, path, info.st_size)
        parent.add(node)
        self.original_nodes.append(node)
        self.snapshot[str(path)] = [kind, info.st_size, info.st_mtime_ns, info.st_dev]
        if kind in {"symlink", "special"}:
            self.skip(node, kind)
        if kind == "dir" and (depth is None or depth > 0):
            self.scan(node, None if depth is None else depth - 1)

    def skip(self, node: Node, reason: str) -> None:
        self.skipped.append({"path": str(node.path), "reason": reason})

    def output(self, relative: Path, *, exact: bool = False) -> Node:
        current = self.target
        for name in relative.parts:
            child = current.children.get(name)
            if child is None and not exact and current.occupied[name_key(name)]:
                child = next(
                    node for node in current.entries() if name_key(node.name) == name_key(name)
                )
            if child is None:
                child = Node(name, "dir")
                current.add(child)
                self.created_dirs.append(child)
            if child.kind != "dir":
                raise ValueError(f"Output directory unavailable: {child.path}")
            current = child
        return current

    def move(
        self, node: Node, parent: Node, name: str, reason: str, *, exact: bool = False
    ) -> None:
        assert node.original is not None
        if exact:
            if name in parent.children:
                raise ValueError(f"Quarantine path occupied: {parent.path / name}")
        elif parent.occupied[name_key(name)]:
            stem_room = rules.MAX_FILENAME_BYTES - len("-jfk-xxxx")
            stem, suffix = rules.split_for_budget(name, stem_room)
            match = re.match(r"^(.+)-jfk-[a-z0-9]{4}$", stem)
            if match:
                stem = match[1]
            stem = rules.truncate_utf8_to_max_bytes(stem, stem_room - len(suffix.encode()))
            attempt = 0
            while True:
                digest = hashlib.sha256(f"{node.original}\0{attempt}".encode()).digest()
                letters = "".join(string.ascii_lowercase[value % 26] for value in digest[:4])
                name = f"{stem}-jfk-{letters}{suffix}"
                if not parent.occupied[name_key(name)]:
                    break
                attempt += 1
            node.suffixed = True
        node.detach()
        node.name = name
        node.reason = reason
        parent.add(node)

    def remove(self, node: Node) -> None:
        assert node.original is not None and not node.children
        self.removed.append(node.original)
        node.reason = ""
        node.detach()

    def quarantine(self, node: Node, batch: Path, reason: str) -> None:
        assert node.original is not None
        relative = node.original.relative_to(self.source.path)
        self.move(
            node,
            self.output(batch / relative.parent, exact=True),
            relative.name,
            reason,
            exact=True,
        )

    def net_moves(self) -> list[Move]:
        moves: list[Move] = []
        for node in self.original_nodes:
            assert node.original is not None
            if not node.reason or node.path == node.original:
                continue
            assert node.parent is not None
            if node.name == node.original.name and node.parent.original == node.original.parent:
                continue
            moves.append(
                {
                    "src": str(node.original),
                    "dst": str(node.path),
                    "kind": node.kind,
                    "size": node.bytes(),
                    "reason": node.reason,
                }
            )
        # 子项先移出，整目录移动时才会携带模拟中仍留下的内容。
        return sorted(moves, key=lambda move: -len(Path(move["src"]).parts))


def scan_snapshot(mode: str, source: Path, target: Path) -> dict[str, list[int | str]]:
    return Tree(mode, source, target).snapshot


def media_kind(suffix: str, extensions: dict[str, frozenset[str]]) -> str | None:
    return next((kind for kind, values in extensions.items() if suffix.lower() in values), None)


def junk_keyword(stem: str) -> str | None:
    return rules.first_matching_keyword(stem, rules.DEFAULT_JUNK_KEYWORDS_EXPANDED)


def is_system_file(name: str) -> bool:
    return name == ".DS_Store" or name.startswith("._")


def jav_route(
    path: Path, size: int, directory_serial: rules.SerialId | None
) -> tuple[Path | None, str]:
    if is_system_file(path.name):
        return None, "system_file"
    keyword = junk_keyword(path.stem)
    if keyword is not None and size < rules.DEFAULT_JUNK_CLEANUP_MAX_BYTES:
        return None, f"junk_keyword:{keyword}"
    if size == 0:
        return None, "zero_bytes"
    kind = media_kind(path.suffix, JAV_MEDIA)
    basename = rules.normalize_move_basename(path.name)
    if kind is None:
        if path.suffix.lower() in rules.DEFAULT_MISC_FILE_DELETE_EXTENSIONS:
            return None, "misc_extension"
        if size <= rules.JAV_MISC_MAX_SIZE:
            return None, "small_misc"
        return Path("misc") / basename, "misc"
    if kind == "archive":
        return Path("archive") / basename, "archive"
    if kind == "video" and size < rules.JAV_VIDEO_SMALL_DELETE_BYTES:
        return None, "small_video"
    filename, serial = rules.generate_jav_filename(path.name, directory_serial)
    if serial is not None:
        return Path("sorted") / rules.generate_sorted_dir(serial) / filename, f"serial:{serial}"
    if kind == "image":
        return None, "image_without_serial"
    return Path("unsorted") / basename, "no_serial"


def run_jav(tree: Tree, batch: Path) -> None:
    for node in tree.source.postorder():
        if node.kind == "file":
            directories = []
            parent = node.parent
            while parent is not None and parent is not tree.source:
                directories.append(parent.name)
                parent = parent.parent
            serial = rules.directory_serial_id(directories)
            route, reason = jav_route(Path(node.name), node.size, serial)
            if route is None:
                tree.quarantine(node, batch, reason)
            else:
                tree.move(node, tree.output(route.parent), route.name, reason)
        elif node.kind == "dir" and node is not tree.source and not node.children:
            tree.remove(node)


def raw_clean(tree: Tree, root: Node, batch: Path) -> None:
    for node in root.postorder():
        if node.kind == "dir":
            if not node.children:
                tree.remove(node)
            continue
        path = Path(node.name)
        keyword = junk_keyword(path.stem)
        if is_system_file(node.name):
            tree.quarantine(node, batch, "system_file")
        elif path.suffix.lower() in rules.DEFAULT_MISC_FILE_DELETE_EXTENSIONS:
            tree.quarantine(node, batch, "misc_extension")
        elif keyword is not None and node.size < rules.DEFAULT_JUNK_CLEANUP_MAX_BYTES:
            tree.quarantine(node, batch, f"junk_keyword:{keyword}")
        elif node.size == 0:
            tree.quarantine(node, batch, "zero_bytes")


def raw_collapse(tree: Tree, root: Node) -> Node:
    chain = [root]
    while len(chain[-1].children) == 1:
        child = next(iter(chain[-1].children.values()))
        if child.kind != "dir":
            break
        chain.append(child)
    if len(chain) == 1:
        return root
    name = rules.merge_chain_segments_to_basename([node.name for node in chain])
    if name is None:
        tree.skip(root, "basename_budget")
        return root
    leaf = chain[-1]
    tree.move(leaf, tree.source, name, "collapse")
    for node in reversed(chain[:-1]):
        tree.remove(node)
    return leaf


def raw_flatten_routes(files: list[Node]) -> list[str] | None:
    kinds = [media_kind(Path(node.name).suffix, RAW_MEDIA) for node in files]
    unique = set(kinds)
    companions = {"video", "subtitle", "image"}
    if 1 <= len(files) <= 5 and None not in unique:
        if (
            len(unique) == 1
            or (len(unique) == 2 and "image" in unique)
            or ("video" in unique and unique <= companions)
        ):
            return ["files_misc"] * len(files)
    if len(files) <= 5 or not unique <= companions:
        return None
    routes = []
    main_videos = 0
    for node, kind in zip(files, kinds, strict=True):
        if kind == "video" and node.size >= rules.DEFAULT_RAW_MAIN_VIDEO_MIN_BYTES:
            main_videos += 1
            routes.append("files_misc")
        elif node.size >= rules.DEFAULT_RAW_MAIN_VIDEO_DIR_SMALL_FILE_MAX_BYTES:
            return None
        else:
            routes.append("files_misc" if kind == "subtitle" else "files_to_delete")
    return routes if 1 <= main_videos <= 5 else None


def flattened_name(directory: str, name: str) -> str:
    """拆目录时在文件名前加目录名，但不让目录名改变文件自己的番号。"""
    path = Path(name)
    # 下载包常用下划线代替空格，视为同名。
    if path.stem.replace("_", " ") == directory.replace("_", " "):
        return name
    joined = f"{directory} {path.stem}"
    own = rules.recognize_serial_id(path.stem)
    if own is not None and rules.recognize_serial_id(joined) != own:
        return name
    return joined + path.suffix


def raw_classify_dir(tree: Tree, root: Node) -> None:
    entries = root.entries()
    if all(node.kind == "file" for node in entries):
        routes = raw_flatten_routes(entries)
        if routes is not None:
            for node, folder in zip(entries, routes, strict=True):
                name = flattened_name(root.name, node.name)
                tree.move(
                    node, tree.output(Path(folder)), rules.normalize_move_basename(name), "flatten"
                )
            tree.remove(root)
            return
    kinds = {
        media_kind(Path(node.name).suffix, RAW_MEDIA)
        for node in root.postorder()
        if node.kind == "file"
    }
    folder = next(
        (
            route
            for kind, (route, allowed) in FOLDER_ROUTES.items()
            if kind in kinds and kinds <= allowed
        ),
        "folders_misc",
    )
    tree.move(root, tree.output(Path(folder)), root.name, "whole_directory")


def run_raw(tree: Tree, batch: Path) -> list[str]:
    misc = Path("files_misc")
    for node in tree.source.entries():
        if node.kind == "file" and is_system_file(node.name):
            tree.quarantine(node, batch, "system_file")
        elif node.kind == "file":
            tree.move(
                node, tree.output(misc), rules.normalize_move_basename(node.name), "raw_input"
            )
    for root in tree.source.entries():
        if root.kind != "dir":
            continue
        if any(node.kind in {"symlink", "special"} for node in root.postorder()):
            tree.skip(root, "contains_unsupported_entry")
            continue
        if keyword := junk_keyword(root.name):
            tree.move(
                root, tree.output(Path("folders_to_delete")), root.name, f"junk_keyword:{keyword}"
            )
            continue
        raw_clean(tree, root, batch)
        if root.children:
            raw_classify_dir(tree, raw_collapse(tree, root))

    reclassified = []
    files_misc = tree.target.children.get("files_misc")
    if files_misc is None and tree.target.occupied[name_key("files_misc")]:
        files_misc = tree.output(misc)
    if files_misc is None or files_misc.kind != "dir":
        return reclassified
    for node in files_misc.entries():
        if node.kind != "file":
            continue
        assert node.original is not None
        # 拼接的目录名可能以 `._` 开头，所以看原始文件名。
        if is_system_file(node.original.name):
            continue
        path = Path(node.name)
        keyword = junk_keyword(path.stem)
        kind = media_kind(path.suffix, RAW_MEDIA)
        if keyword is not None:
            route, reason = Path("files_to_delete"), f"junk_keyword:{keyword}"
        elif kind in {"video", "subtitle"}:
            bucket, subdir, serial = rules.classify_video_bucket_and_subdir(
                path.stem, node.original.stem
            )
            route = Path(f"files_video_{bucket}")
            if subdir is not None:
                route /= subdir
            reason = f"serial:{serial}" if serial else bucket
        elif kind is not None:
            route, reason = Path(FILE_ROUTES[kind]), kind
        else:
            continue
        if node.original.parent == files_misc.original:
            reclassified.append(str(node.original))
        tree.move(node, tree.output(route), rules.normalize_move_basename(node.name), reason)
    return reclassified


def build_plan(mode: str, source: Path, target: Path) -> Plan:
    tree = Tree(mode, source, target)
    created = datetime.now(UTC)
    batch = Path("pending_delete") / created.strftime("%Y%m%dT%H%M%S%fZ")
    reclassified = []
    if mode == "jav":
        run_jav(tree, batch)
    else:
        reclassified = run_raw(tree, batch)
    moves = tree.net_moves()
    return {
        "mode": mode,
        "source": str(source),
        "target": str(target),
        "created": created.isoformat(),
        "snapshot": tree.snapshot,
        "moves": moves,
        "create_dirs": [str(node.path) for node in tree.created_dirs],
        "remove_dirs": [
            str(path) for path in sorted(tree.removed, key=lambda path: -len(path.parts))
        ],
        "skipped": tree.skipped,
        "suffixed": sorted(
            str(node.path) for node in tree.original_nodes if node.suffixed and node.reason
        ),
        "reclassified": reclassified,
    }


def print_summary(plan: Plan) -> None:
    counts: Counter[str] = Counter()
    sizes: Counter[str] = Counter()
    deleted: list[Move] = []
    target = Path(plan["target"])
    for move in plan["moves"]:
        folder = Path(move["dst"]).relative_to(target).parts[0]
        counts[folder] += 1
        sizes[folder] += move["size"]
        if name_key(folder) == "pending_delete":
            deleted.append(move)
    print(f"整理计划（{plan['mode']}）\n来源 {plan['source']}\n目标 {target}")
    for folder in sorted(counts):
        print(f"  {folder}  {counts[folder]} 项，{sizes[folder]:,} 字节")
    reasons = Counter(move["reason"] for move in deleted)
    print(f"待删除共 {len(deleted)} 项，以下按原因统计。")
    for reason, count in sorted(reasons.items()):
        code, _, detail = reason.partition(":")
        label = REASON_LABELS[code]
        if detail:
            label += f" {detail!r}"
        print(f"  {label}  {count} 项")
    print("体积最大的待删除项（最多 20 项）")
    for move in sorted(deleted, key=lambda move: -move["size"])[:20]:
        print(f"  {move['size']:,} 字节  {move['src']}")
    print(f"添加过 -jfk- 后缀的项（{len(plan['suffixed'])} 项）")
    for path in plan["suffixed"]:
        print(f"  {path}")
    print(f"files_misc 中重新分类的遗留文件（{len(plan['reclassified'])} 项）")
    for path in plan["reclassified"]:
        print(f"  {path}")
    print(f"跳过项（{len(plan['skipped'])} 项）")
    for item in plan["skipped"]:
        print(f"  {item['path']}  {REASON_LABELS[item['reason']]}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan_cmd = commands.add_parser("plan")
    plan_cmd.add_argument("mode", choices=OUTPUT_DEPTHS)
    plan_cmd.add_argument("source", type=Path)
    plan_cmd.add_argument("target", type=Path)
    plan_cmd.add_argument("--out", type=Path, required=True)
    apply_cmd = commands.add_parser("apply")
    apply_cmd.add_argument("plan", type=Path)
    apply_cmd.add_argument("--log", type=Path, required=True)
    undo_cmd = commands.add_parser("undo")
    undo_cmd.add_argument("log", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "apply":
            return apply(args.plan, args.log, scan_snapshot)
        if args.command == "undo":
            return undo(args.log)
        source, target = (
            path.expanduser().resolve(strict=True) for path in (args.source, args.target)
        )
        output = args.out.expanduser().resolve()
        if output.is_relative_to(source) or any(
            output.is_relative_to(target / folder) for folder in OUTPUT_DEPTHS[args.mode]
        ):
            raise ValueError("Plan path must be outside source and output directories.")
        plan = build_plan(args.mode, source, target)
        with output.open("x", encoding="utf-8") as file:
            json.dump(plan, file, indent=2, ensure_ascii=False)
            file.write("\n")
        print_summary(plan)
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
