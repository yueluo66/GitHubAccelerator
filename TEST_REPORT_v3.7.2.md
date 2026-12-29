# GitHub 加速器 v3.7.2 报告（HF 镜像集成）

- 报告日期：2026-12-29
- 被测版本：v3.7.2（`config.py` / `installer.py` 一致）
- 测试方式：`.venv` 内源码运行（Python 3.13.12，纯标准库 + tkinter，Windows）
- 结论：**302 项自动化测试全部通过**；HF 镜像已接入界面、PAC 和模型下载。

## 1. 集成内容

| 集成点 | 实现 |
| --- | --- |
| 主界面 | 新增「打开 HF 镜像」按钮，直接打开 `https://hf-mirror.com` |
| PAC | `hf-mirror.com`、`modelscope.cn` 始终 `DIRECT`，不受旧手动代理规则影响 |
| 模型下载 | 默认 `hf-mirror.com` 优先于 HF 官方；`--model-download` / `--model-repo` 自动使用 |
| Python | 支持 `HF_ENDPOINT=https://hf-mirror.com`，供 transformers / huggingface_hub 使用 |
| 诊断 | `--model-check` 可分别查看 DNS、直连、本地代理结果 |

## 2. 测试结果

```
Ran 302 tests in 28.516s

OK
```

- 用例数：302（v3.7.1 的 299 + `test_v39.py` 3 项）
- 覆盖率：**49.1%**
- 新增测试：HF 镜像 PAC 直连、ModelScope 直连、默认镜像优先级。

## 3. 实测

- HF 官方：系统 DNS 解析到错误地址，直连超时；DoH 其他 IP 的 TLS 握手也被重置。
- HF 镜像：直连 HTTP 200，API 与模型文件下载正常。
- ModelScope：直连 HTTP 200。
- `--selftest-gui`：退出码 0。
- `--doctor`：没有发现明显问题。
- 安装包内嵌 `model_sources.example.json`、`model_gateway.example.json`、README、CHANGELOG 均已确认存在。

## 4. 产物

| 产物 | 大小 | SHA256 |
| --- | ---: | --- |
| dist/GitHubAccelerator.exe | 12,968,701 B | `bda8f8e527b2852f7def9a56da0cc824d720508005a0ecb17404a6d13a513a5e` |
| dist/GitHubAccelerator-Setup-3.7.2.exe | 24,235,350 B | `fd458f4237845e7a31774dadf13ca69216fd28519bb871d8ea17c36cba809ceb` |

与 `dist/SHA256SUMS.txt` 一致。

## 5. 使用

```bat
:: 主界面点「打开 HF 镜像」，或手动打开
start https://hf-mirror.com

:: Python 下载使用镜像
set HF_ENDPOINT=https://hf-mirror.com

:: 下载整个 HF 仓库
GitHubAccelerator.exe --model-repo Qwen/Qwen2.5-7B-Instruct --repo-type model --revision main --model-out "D:\models"
```

说明：当前网络无法恢复 HF 官网的 TLS 连接；本版集成的是可用镜像访问，不是把官网“伪装”成可访问。