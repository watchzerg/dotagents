"""校验、执行和撤销整理计划。"""

import json
import os
import stat
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

_COUNT_WIDTH = 20


@dataclass(frozen=True)
class Action:
    operation: str
    path: Path
    destination: Path | None = None
    size: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "path": str(self.path),
            "destination": str(self.destination) if self.destination is not None else None,
            "size": self.size,
        }


def _read(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return data


def _absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Expected an absolute path: {path}")
    return path


def _without_links(path: Path) -> None:
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise ValueError(f"Path traverses a symbolic link: {part}")


def _size(path: Path) -> int:
    # 不用设备号和 inode：SMB 共享重新挂载后会变，撤销就认不出原来的文件。目录记为 -1。
    info = path.lstat()
    return info.st_size if stat.S_ISREG(info.st_mode) else -1


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


def _rename(source: Path, destination: Path) -> None:
    _without_links(source)
    _without_links(destination.parent)
    if os.path.lexists(destination):
        raise FileExistsError(f"Destination already exists: {destination}")
    source.rename(destination)


def _apply_actions(plan: dict[str, Any], source: Path, target: Path) -> list[Action]:
    actions: list[Action] = []
    new_dirs: set[Path] = set()
    existing_names: dict[Path, set[str]] = {}
    device = target.stat().st_dev

    def reserve(path: Path) -> None:
        # 在待删批次目录下保留原路径，含区分大小写的卷上原本共存的名称。
        parts = path.relative_to(target).parts
        exact = len(parts) > 2 and _name_key(parts[0]) == "pending_delete"
        key_for = str if exact else _name_key
        if path.parent not in existing_names:
            if path.parent not in new_dirs and path.parent.stat().st_dev != device:
                raise ValueError(f"Destination is on a different filesystem: {path}")
            existing_names[path.parent] = (
                set()
                if path.parent in new_dirs
                else {key_for(p.name) for p in path.parent.iterdir()}
            )
        names = existing_names[path.parent]
        key = key_for(path.name)
        if key in names or os.path.lexists(path):
            raise FileExistsError(f"Destination already exists: {path}")
        names.add(key)

    def target_path(value: str) -> Path:
        path = _absolute(value)
        if not path.is_relative_to(target) or path == target or path.is_relative_to(source):
            raise ValueError(f"Destination is outside the output area: {path}")
        _without_links(path.parent)
        return path

    for value in plan["create_dirs"]:
        path = target_path(value)
        reserve(path)
        new_dirs.add(path)
        actions.append(Action("mkdir", path))

    # 清理后的子目录必须在祖先目录整体移走前移除。其余空目录在移动结束后移除。
    removals: dict[Path, Action] = {}
    for value in plan["remove_dirs"]:
        path = _absolute(value)
        _without_links(path)
        if (
            source not in path.parents
            or not path.is_dir()
            or path in removals
            or path.stat().st_dev != device
        ):
            raise ValueError(f"Cannot remove this directory: {path}")
        removals[path] = Action("rmdir", path)

    sources: set[Path] = set()
    moves: list[Action] = []
    for item in plan["moves"]:
        path = _absolute(item["src"])
        destination = target_path(item["dst"])
        _without_links(path)
        in_legacy_misc = (
            plan["mode"] == "raw"
            and path.parent.parent == target
            and _name_key(path.parent.name) == "files_misc"
        )
        if source not in path.parents and not in_legacy_misc:
            raise ValueError(f"Move source is outside the input area: {path}")
        info = path.lstat()
        expected_kind = (
            "file" if stat.S_ISREG(info.st_mode) else "dir" if stat.S_ISDIR(info.st_mode) else None
        )
        if (
            expected_kind is None
            or item["kind"] != expected_kind
            or path in sources
            or info.st_dev != device
        ):
            raise ValueError(f"Cannot move this source: {path}")
        sources.add(path)
        reserve(destination)
        moves.append(Action("rename", path, destination, _size(path)))

    before_move: dict[Path, list[Action]] = {}
    after_moves: list[Action] = []
    for path, removal in removals.items():
        ancestor = next((part for part in path.parents if part in sources), None)
        if ancestor is None:
            after_moves.append(removal)
        else:
            before_move.setdefault(ancestor, []).append(removal)

    for move in moves:
        actions.extend(before_move.get(move.path, ()))
        actions.append(move)
    actions.extend(after_moves)
    return actions


def _encode_count(count: int) -> bytes:
    # 固定长度的 JSON 字段允许就地更新进度，无需生成额外日志文件。
    return f"{count:0{_COUNT_WIDTH}d}".encode()


def _progress_offset(stream: BinaryIO, field: str, count: int) -> int:
    marker = f'"{field}":"'.encode()
    stream.seek(0)
    header = stream.read(128)
    offset = header.index(marker) + len(marker)
    if header[offset : offset + _COUNT_WIDTH] != _encode_count(count):
        raise ValueError("Invalid progress in the log.")
    return offset


def _run(
    stream: BinaryIO,
    actions: list[Action],
    field: str,
    completed: int = 0,
    *,
    state_changed: bool = False,
) -> int:
    offset = _progress_offset(stream, field, completed)
    start = completed
    try:
        for action in actions:
            match action.operation:
                case "rename":
                    assert action.destination is not None
                    if action.size != _size(action.path):
                        raise ValueError(f"Move source changed: {action.path}")
                    _rename(action.path, action.destination)
                case "mkdir":
                    _without_links(action.path.parent)
                    action.path.mkdir()
                case "rmdir":
                    _without_links(action.path)
                    action.path.rmdir()
                case "clean":
                    _without_links(action.path)
                    if action.path.is_dir() and not any(action.path.iterdir()):
                        action.path.rmdir()
            completed += 1
            stream.seek(offset)
            stream.write(_encode_count(completed))
            stream.flush()
    except (OSError, ValueError, KeyboardInterrupt) as exc:
        print(f"Execution stopped. Progress is recorded in the log: {exc}", file=sys.stderr)
        return 1 if state_changed or completed != start else 2
    return 0


def apply(
    plan_path: Path,
    log_path: Path,
    scan_snapshot: Callable[[str, Path, Path], Any],
) -> int:
    if os.path.lexists(log_path):
        raise FileExistsError(f"Log already exists: {log_path}")
    plan = _read(plan_path)
    source, target = (_absolute(plan[key]) for key in ("source", "target"))
    if scan_snapshot(plan["mode"], source, target) != plan["snapshot"]:
        raise ValueError("Directory contents changed. Generate a new plan.")

    actions = _apply_actions(plan, source, target)
    log_location = log_path.resolve()
    if log_location.is_relative_to(source) or any(
        log_location.is_relative_to(path)
        for action in actions
        for path in (action.path, action.destination)
        if path is not None
    ):
        raise ValueError(f"The log must be outside affected paths: {log_location}")

    journal = {
        "applied": _encode_count(0).decode(),
        "undone": _encode_count(0).decode(),
        "actions": [action.to_json() for action in actions],
    }
    encoded = json.dumps(journal, ensure_ascii=False, separators=(",", ":")).encode()
    missing_parents = [path for path in log_location.parents if not os.path.lexists(path)]
    log_created = False
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("x+b") as stream:
            log_created = True
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
            status = _run(stream, actions, "applied", state_changed=True)
    except OSError as exc:
        if not log_created and not any(os.path.lexists(path) for path in missing_parents):
            raise
        print(f"Could not finish writing the execution log: {exc}", file=sys.stderr)
        return 1
    if status == 0:
        print(f"已移动 {len(plan['moves'])} 项，日志写入 {log_location}")
    return status


def _undo_actions(actions: list[Action]) -> list[Action]:
    result: list[Action] = []
    for action in reversed(actions):
        match action.operation:
            case "mkdir":
                result.append(Action("clean", action.path))
            case "rmdir":
                result.append(Action("mkdir", action.path))
            case "rename":
                assert action.destination is not None
                result.append(Action("rename", action.destination, action.path, action.size))
    return result


def _verify_undo(actions: list[Action]) -> None:
    # 逆序校验时，路径可能位于将恢复的目录内。将这类路径映射到当前目录核对。
    restored: dict[Path, Path | None] = {}

    def physical(path: Path) -> Path | None:
        for parent in (path, *path.parents):
            if parent in restored:
                current = restored[parent]
                return current / path.relative_to(parent) if current is not None else None
        return path

    for action in actions:
        path = action.path
        _without_links(path)
        if action.operation == "clean":
            if os.path.lexists(path) and not path.is_dir():
                raise ValueError(f"Cannot clean up this directory: {path}")
            continue
        if action.operation == "rename":
            if not os.path.lexists(path) or _size(path) != action.size:
                raise ValueError(f"Moved entry is missing or has been replaced: {path}")
            assert action.destination is not None
            destination = action.destination
        else:
            destination = path

        _without_links(destination)
        parent = destination.parent
        current_parent = physical(parent)
        if (
            current_parent is None
            and parent not in restored
            or current_parent is not None
            and not current_parent.is_dir()
        ):
            raise ValueError(f"Restore destination parent is unavailable: {parent}")
        mapped = physical(destination)
        if mapped is not None:
            _without_links(mapped)
            if os.path.lexists(mapped):
                raise FileExistsError(f"Restore destination already exists: {destination}")
        restored[destination] = path if action.operation == "rename" else None


def _done(action: Action) -> bool:
    if action.operation == "rename":
        assert action.destination is not None
        return not os.path.lexists(action.path) and os.path.lexists(action.destination)
    return os.path.lexists(action.path) == (action.operation == "mkdir")


def undo(log_path: Path) -> int:
    data = _read(log_path)
    actions = [
        Action(
            item["operation"],
            _absolute(item["path"]),
            _absolute(item["destination"]) if item["destination"] is not None else None,
            item["size"],
        )
        for item in data["actions"]
    ]
    applied, undone = int(data["applied"]), int(data["undone"])
    if not 0 <= undone <= applied <= len(actions):
        raise ValueError("Invalid progress in the log.")
    recorded = applied
    # 操作已完成但进度没来得及写入就中断时，补记这一步。
    if undone == 0 and applied < len(actions) and _done(actions[applied]):
        applied += 1
    remaining = _undo_actions(actions[:applied])[undone:]
    _verify_undo(remaining)
    with log_path.open("r+b") as stream:
        if applied != recorded:
            stream.seek(_progress_offset(stream, "applied", recorded))
            stream.write(_encode_count(applied))
            stream.flush()
        status = _run(stream, remaining, "undone", undone)
    if status == 0:
        print(f"已还原 {sum(action.operation == 'rename' for action in remaining)} 项")
    return status
