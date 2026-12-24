---
name: scan-media-integrity
description: "Scan MP4/MKV/TS videos under a directory for corrupted blocks (e.g. bad BitTorrent pieces) and record results in a JSONL file."
disable-model-invocation: true
---

# 扫描视频损坏块

用户要求执行即授权只读扫描。不修改、移动、删除、改名任何媒体文件；修复另行处理。

脚本为 `python3 "<skill-dir>/scripts/scan_media_integrity.py"`，`<skill-dir>` 是本 `SKILL.md` 所在目录的绝对路径。脚本只需 Python 3.14+ 标准库和 PATH 上的 `ffmpeg`；缺少时说明缺什么，不自动安装。

## 1. 运行前提醒（每次都做）

向用户逐条提出以下两点，等用户回应后再继续：

1. **扩展名普查尚未做**。问用户这次是否先普查。普查命令是 `census ROOT`，只读文件名和大小，按扩展名统计文件数与总大小，`*` 标出会被扫描的扩展名。用户同意就执行并转述结果，重点看白名单外有没有数量可观的扩展名。普查完成后，把结果和结论写进 `docs/skills/scan-media-integrity/design.md` 的"扩展名白名单"一节，并删掉本条提醒。
2. **白名单是否需要缩减**。已有结果文件时，先执行 `report <结果文件>`，看"probe cost by extension"中各扩展名的 `read`（读取字节数占文件大小的平均比例）与 `avg_time`。若超出设计文档"扩展名白名单"一节写的成本预期，向用户提议把该扩展名移出白名单。决定由用户做，不自行改脚本。

## 2. 扫描

1. 目标目录 `ROOT` 由用户给出。结果文件默认写在当前工作目录，名为 `scan-media-integrity-<ROOT 目录名>.jsonl`，可用 `--out` 指定，但不能放在 `ROOT` 内。一个结果文件只对应一个 `ROOT`，记录的是相对 `ROOT` 的路径。
2. 执行 `scan ROOT`。抽查间隔默认 1 MiB，`--interval-kib` 可调，没有理由时不改。
3. 进度写在 stderr，每个文件一行，含判定、耗时和预计剩余时间。大目录要跑数小时，放在后台运行并定期查看进度。
4. 中断后重跑同一命令即续扫：大小、mtime、扫描器版本都没变的文件跳过，判定为 `error` 的文件重扫。

## 3. 汇报

完成后执行 `report <结果文件>`，用中文向用户汇报：

- 各判定的数量；
- 每个非 `ok` 文件的路径、判定与原因；
- 有零填充区间（`zero`）时单独指出：多半是下载没完成的 piece，不是写进了别的数据。

判定含义：

| 判定 | 含义 |
|---|---|
| `ok` | 抽查全部通过 |
| `corrupt` | 抽查发现可疑区间，定点解码确认有错 |
| `suspect` | 抽查发现可疑区间，但定点解码没报错，可能是误报，需人工查看 |
| `unreadable` | 索引或文件头损坏，无法定点解码 |
| `truncated` | 文件比索引声明的数据终点短 |
| `unsupported` | 扩展名在白名单内，但容器或编码不支持 |
| `error` | 读取出错或 ffmpeg 超时，下次运行会重扫 |

原因中带 `container-level check only` 的 `ok`，表示该 MKV 的视频不是 H.264/HEVC，只做了容器层检查。
