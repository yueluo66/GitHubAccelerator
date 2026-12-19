# GitHub 加速器 v3.6.0 更新报告（程序自动更新）

- 报告日期：2026-12-19
- 被测版本：v3.6.0
- 测试方式：`.venv` 内源码运行（Python 3.13.12，Windows）
- 结论：**286 项自动化测试全部通过**；`--selftest-gui` 退出码 0；EXE / 安装包已重建。

## 1. 新增能力

| 模块 | 内容 |
| --- | --- |
| `updater.py` | 查询 GitHub Releases 最新版本、语义版本比较、挑选安装包（优先 Setup，退回便携 EXE） |
| 下载校验 | 流式下载到 `%TEMP%\GitHubAcceleratorUpdate`，校验大小 + SHA256（资产 `digest` 或 `SHA256SUMS.txt`） |
| 安装 | PowerShell 引导脚本等待主进程退出 → 安装版走 `Setup --silent --dir <安装目录> --run`，便携版替换 EXE 后重启 |
| GUI | 右上角「检查更新」按钮；启动 3 秒后按 24 小时节流自动检查（`auto_check_update` 可关） |
| CLI | `--check-update [--update-repo owner/repo] [--out json]`，有更新退出码 2，失败 1，最新 0 |
| 配置 | `config.py` 新增 `APP_ID` / `UPDATE_REPO` / `UPDATE_API` / `UPDATE_CHECK_INTERVAL`；设置新增 `auto_check_update` / `update_repo` / `last_update_check` |

## 2. 启用方式

1. 项目推送到 GitHub 后，把 `config.py` 的 `UPDATE_REPO` 改成 `你的用户名/GitHubAccelerator`（或在设置里写 `update_repo`）。
2. Release 上传 `GitHubAccelerator-Setup-<版本>.exe`、`GitHubAccelerator.exe`、`SHA256SUMS.txt`，标签用 `vX.Y.Z`。
3. 验证：`GitHubAccelerator.exe --check-update`（当前未配置仓库时退出码 1，提示未配置）。

## 3. 测试结果

```
Ran 286 tests in 23.647s
OK
```

新增 `tests/test_v36.py`（8 项，本地 HTTP 服务，无外网依赖）：版本比较与预发布后缀、资产选择优先级、
SHA256SUMS 解析与校验、本地下载与进度回调、截断/坏哈希拒绝并清理临时文件、自动检查节流、
PowerShell 引导脚本内容、安装版路径判定。

## 4. 产物

| 文件 | 大小 | SHA256 |
| --- | --- | --- |
| `dist\GitHubAccelerator.exe` | 12,739,058 B | `4991fea1121fdb76aaa812740957ffb342ee1f306b05547ea2156777e5005944` |
| `dist\GitHubAccelerator-Setup-3.6.0.exe` | 24,002,840 B | `17da80dd7317aca578bc0bd2be80bddacc4d2589978154002941b862199ce7d4` |
| `dist\SHA256SUMS.txt` | 188 B | — |

## 5. 仍未完成

- 代码签名
- GUI 点击级自动化（目前只有启动/退出冒烟）
- 真实网络镜像回归
- 20 MB/s 速度目标（当前网络不可达）
