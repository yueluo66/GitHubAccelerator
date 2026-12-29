# GitHub 加速器 v3.7.0 报告（模型源与统一 API）

- 报告日期：2026-12-29
- 被测版本：v3.7.0（`config.py` / `installer.py` 一致）
- 测试方式：`.venv` 内源码运行（Python 3.13.12，纯标准库 + tkinter，Windows）
- 结论：**294 项自动化测试全部通过**；模型源配置、模型下载、OpenAI 兼容网关已可运行。

## 1. 新增功能

| 功能 | 实现 |
| --- | --- |
| 模型源配置 | `model_sources.py` + `model_sources.example.json`：HF 官方、`hf-mirror.com`、自建镜像、ModelScope 直链、本地目录 |
| 模型/数据集下载 | `model_download.py`：HF 单文件、整仓库、镜像回退、Range 分段、断点续传 |
| OpenAI 兼容网关 | `model_gateway.py` + `--serve`：`/v1/models`、`/v1/chat/completions`、`/v1/completions`、`/v1/embeddings`，按 `provider/model` 路由 |
| CLI | `--model-download`、`--model-repo`、`--repo-type`、`--revision`、`--model-out`、`--model-sources`、`--serve`、`--gateway-config`、`--gateway-port` |

## 2. 测试结果

```
Ran 294 tests in 26.626s

OK
```

- 用例数：294（v3.6.0 的 287 + `test_v37.py` 7 项）
- 新增测试：HF URL 改写、来源优先级、非 HF URL 不改写、ModelScope 模板、下载来源回退、网关路由与模型列表、未知来源拒绝。
- 覆盖率：**48.9%**（`model_gateway.py` 63.0%、`model_sources.py` 65.0%、`model_download.py` 32.3%）。

## 3. 实测

- 本地 HTTP 文件下载：`--model-download` 成功，文件 11,000 字节，退出码 0。
- 打包 EXE 网关：`--serve --gateway-port 8896` 启动后 `GET /v1/models` 返回 200，列出 `local/qwen2.5:7b`。
- `--selftest-gui`：退出码 0。
- `--doctor`：没有发现明显问题。

## 4. 产物

| 产物 | 大小 | SHA256 |
| --- | ---: | --- |
| dist/GitHubAccelerator.exe | 12,944,617 B | `981602d56f02671a03215ff9552aecfc49e1d99f9549f8394317713b927180e4` |
| dist/GitHubAccelerator-Setup-3.7.0.exe | 24,208,876 B | `491eec2d24d54f837827c6d46885959e3e559acc87a1e0c290148a44e1b0f14a` |

与 `dist/SHA256SUMS.txt` 一致。

## 5. 使用示例

```bat
:: 下载单个模型文件
GitHubAccelerator.exe --model-download "https://huggingface.co/Qwen/Qwen2.5-7B-Instruct/resolve/main/config.json" --model-out "D:\models"

:: 下载整个 HF 仓库
GitHubAccelerator.exe --model-repo Qwen/Qwen2.5-7B-Instruct --repo-type model --revision main --model-out "D:\models"

:: 启动 OpenAI 兼容网关
GitHubAccelerator.exe --serve --gateway-port 8080
```

配置文件：

- `%APPDATA%\GitHubAccelerator\model_sources.json`
- `%APPDATA%\GitHubAccelerator\model_gateway.json`

示例：项目根目录 `model_sources.example.json`、`model_gateway.example.json`。

## 6. 限制

- HF/ModelScope 主要是模型仓库；只有提供 OpenAI 兼容端点时才能作为网关上游，不能把下载地址当推理 API。
- ModelScope 目前支持直接文件 URL/模板，整仓库列目录需按其官方 API 另行适配。
- 网关默认只监听 `127.0.0.1`；设置 `GATEWAY_API_KEY` 后必须带 Bearer Token。
- 真实 HF/ModelScope 下载速度取决于镜像、网络和文件缓存；本次未用真实大模型做全量下载压测。
- 旧版 `dist\_old\GitHubAccelerator-3.6.0-running.exe` 仍被运行中的旧进程占用，退出旧实例后可删除。