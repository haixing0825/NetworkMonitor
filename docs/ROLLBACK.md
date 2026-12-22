# 网哨 回退指南（升级前备份恢复）

网哨在升级时，如果发现旧版本留下的配置或数据库需要迁移，会先自动做一份经过校验的“升级前备份”，再开始迁移。本文说明如何用这份备份退回升级前的状态。

## 1. 何时需要回退

- 升级到新版本后，发现数据或功能不符合预期，想退回原来的版本继续使用；
- 升级中途失败，想确认数据回到升级之前的样子。

升级失败时，网哨不会改动原有数据；只有在你确实想放弃升级后写入的新数据时，才需要回退。

升级被中断（例如断电或强制结束进程）后，再次启动网哨会按 `data/upgrade-state.json` 中的升级记录从中断处继续，不需要回退。只有当启动提示“上次升级没有完成，无法继续”时，才按提示中给出的备份目录执行第 3 步的恢复命令。

如果启动时提示“数据来自更新版本的网哨”，说明数据比当前程序更新（例如用旧版程序打开了更新版本写过的数据）。这种情况的处理办法是安装对应的新版本，而不是执行本文的恢复。

## 2. 先完全退出网哨

恢复会覆盖升级后写入的数据，所以网哨必须完全退出，包括系统托盘（Windows 右下角、Linux 通知区）里的图标。网哨仍在运行时，恢复命令会提示“请先退出网哨”并直接结束，不会改动任何文件。

## 3. 执行恢复命令

按安装方式选择命令（在命令行中执行）：

| 安装方式 | 命令 |
| --- | --- |
| Windows 安装版 | 在安装目录运行 `NetworkMonitor.exe --restore-pre-upgrade` |
| Windows 便携版 | 在 `NetworkMonitor-portable.exe` 所在目录运行 `NetworkMonitor-portable.exe --restore-pre-upgrade` |
| Linux / 麒麟 .deb | `network-monitor --restore-pre-upgrade` |

Windows 版本没有控制台窗口，命令行不会等待它结束，结果会以对话框弹出（成功为提示框，失败为错误框）；Linux 版同时输出到终端。

不带目录时，会选用最近一份真正的“升级前”备份（备份里的数据库版本低于当前版本）。要指定某一份备份，把备份目录写在后面，可以是绝对路径或相对路径，例如 Windows 便携版：

```
NetworkMonitor-portable.exe --restore-pre-upgrade data\backups\pre-upgrade-4.2.0-20261221-093000
```

相对路径相对于你执行命令时所在的目录，建议直接使用绝对路径。Linux 的 .deb 安装在 `/opt/network-monitor`（只读）时，数据目录在 `~/.local/share/NetworkMonitor`，例如：

```
network-monitor --restore-pre-upgrade ~/.local/share/NetworkMonitor/data/backups/pre-upgrade-4.2.0-20261221-093000
```

命令会先核对备份清单中每个文件的 sha256，任何一个对不上就停止，当前数据保持原样。校验通过后：

- 配置文件（`config/*.json`）和数据库（`data/monitor.db`）被备份中的版本覆盖；
- 升级后遗留的 `monitor.db-wal`、`monitor.db-shm` 被清除；
- 备份里没有的配置文件不会被删除；
- 备份目录本身保留不动；
- 中断的升级留下的升级记录 `data/upgrade-state.json` 被删除，之后启动当前版本会从头重新执行升级。

成功后会显示：

```
已恢复到升级前的数据（<备份目录>）。
请安装 v4.1.1 后再启动；若直接启动当前版本，会重新执行升级。
```

其中版本号取自备份清单里记录的升级前版本。

退出码：0 表示成功；1 表示网哨仍在运行或没有找到备份；3 表示备份校验失败或恢复失败（原因和建议会输出到终端或对话框）。恢复中途因磁盘或权限出错时，部分文件可能已经恢复，直接重新执行恢复命令即可。

## 4. 从 GitHub Release 安装旧版本

到项目的 GitHub Release 页面下载上一步提示的版本（例如 v4.1.1），按该版本的安装方式安装（便携版直接替换 `NetworkMonitor-portable.exe`，保留 `config` 与 `data` 文件夹），然后启动。

## 5. 注意：单独装回旧版不算回退成功

单独装回旧版程序不算回退成功。

升级后的数据库和配置已经是新格式。旧版本不保证能正确读取新格式的数据：在没有恢复升级前数据的情况下运行旧版本属于不受支持的用法，可能出现异常行为或数据损坏，不能视为回退。必须先执行第 3 步恢复升级前的数据，再安装旧版本，回退才算完成。反过来，恢复数据后直接启动当前新版本，则会重新执行一次升级。

## 6. 备份所在目录

备份保存在网哨数据目录下：

```
data/backups/pre-upgrade-<升级后版本>-<时间>/
├── manifest.json     # 版本、创建时间、每个文件的大小与 sha256
├── monitor.db        # 升级前的数据库
└── config/*.json     # 升级前的配置
```

数据目录就是网哨程序所在目录（Windows 安装版为安装目录，便携版为 `NetworkMonitor-portable.exe` 所在目录）；Linux 下如果程序目录不可写（例如 .deb 安装在 `/opt/network-monitor`），则为 `~/.local/share/NetworkMonitor`（设置了 `XDG_DATA_HOME` 时为 `$XDG_DATA_HOME/NetworkMonitor`）。目录名以 `.partial` 结尾的是未完成的备份，会在下次升级开始前自动清理，不能用于恢复。

### 可以删除哪些备份

每次升级都会多一份完整的数据库备份，网哨不会自动删除它们。确认已不需要回退到某个版本后，可以手动删除对应的 `data/backups/pre-upgrade-*` 目录来释放空间；升级因磁盘空间不足而停止时，提示中会列出这些备份及其大小。被标注“本次升级会直接使用它，请保留”的那一份是上次中断的升级留下的、与当前数据一致的备份，删除它会让下次升级需要更多空间。无论如何都不要删除 `data/monitor.db` 和 `config` 目录。

## 7. Windows 便携版的用法

便携版是单个 `NetworkMonitor-portable.exe`，首次运行会在它旁边创建 `config` 与 `data` 文件夹。

1. 右键托盘图标选择退出，确认任务管理器中没有 `NetworkMonitor-portable.exe`；
2. 在该目录的地址栏输入 `cmd` 回车，打开命令行；
3. 执行 `NetworkMonitor-portable.exe --restore-pre-upgrade`，或在后面指定备份目录；
4. 弹出“已恢复到升级前的数据”对话框后，用 GitHub Release 中对应版本的 `NetworkMonitor-portable.exe` 替换现有文件（保留 `config` 与 `data` 文件夹），再启动。
