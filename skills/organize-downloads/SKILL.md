---
name: organize-downloads
description: "Organize downloads with the JAV or Raw pipeline and a reversible plan."
disable-model-invocation: true
---

1. 确认模式、来源目录和目标目录。缺哪项就问用户，模式不猜。`raw` 给混杂下载分类。`jav` 按番号归档，文件名没有番号时用所在目录名的番号，会把小于 200 MiB 的视频和没有番号的图片列为待删除，不适合混杂目录。两个目录必须已存在且在同一个盘或同一个 SMB 共享内。
2. 用 Python 3.14+ 运行脚本。将 `<脚本>` 替换为本 skill 下 `scripts/organize_downloads.py` 的绝对路径，计划放会话临时目录，每次用新文件名。

   ```sh
   python3 "<脚本>" plan "<模式>" "<来源>" "<目标>" --out "<计划>"
   ```

3. 通读摘要和计划 JSON 的 `moves`（`snapshot` 只供脚本复核，不用读），然后请用户确认，确认前不执行。给用户看：计划路径、各目标目录的数量与体积、待删除的原因统计、重名加后缀的项、`files_misc` 中重新分类的遗留文件和跳过项。单独指出可疑的待删除项（体积大、有番号、像未完成的下载）和 `reason` 为 `serial:` 但明显误认的番号。用户想排除某项时，请用户将它移出来源目录；番号误认时，请用户改好文件名。然后重新生成计划供确认。保留脚本生成的原始计划 JSON。
4. 在 `${XDG_STATE_HOME:-$HOME/.local/state}/organize-downloads/` 下用 `<时间>-<模式>.json` 作日志名，执行 `python3 "<脚本>" apply "<计划>" --log "<日志>"`。目录变化时重新生成计划并请用户确认。执行中断时报告日志和失败原因，由用户决定是否撤销。
5. 核对：退出码为 0，`moves` 的每个 `dst` 都存在，来源中只剩计划里的跳过项（清空的子目录会删除，来源目录本身保留）。报告移动数量、日志路径、撤销命令 `python3 "<脚本>" undo "<日志>"` 和本批次的待删除位置 `<目标>/pending_delete/<批次时间>/`。请用户检查后自行清空待删除目录，清空后对应日志无法撤销。
