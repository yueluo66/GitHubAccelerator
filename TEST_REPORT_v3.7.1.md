# GitHub 加速器 v3.7.1 报告（HF 访问优化）

- 报告日期：2026-12-29
- 被测版本：v3.7.1（`config.py` / `installer.py` 一致）
- 测试方式：`.venv` 内源码运行（Python 3.13.12，纯标准库 + tkinter，Windows）
- 结论：**299 项自动化测试全部通过**；新增 HF/ModelScope 访问诊断与 DNS 优化。

## 1. 本版优化

| 优化 | 作用 |
| --- | --- |
| `--model-check` | 分别测试 HF 官方、`hf-mirror.com`、ModelScope 的 DNS、直连和本地代理，输出问题类型 |
| `HF_ENDPOINT` 支持 | 配置文件缺失时读取环境变量；配置存在时也会补充环境变量指定的镜像 |
| 模型域名 DoH 优先 | 全局代理模式下，`huggingface.co`、`hf-mirror.com`、`modelscope.cn` 及 CDN 域名优先用加密 DNS，减少污染 |
| 文档 | README/项目说明增加 HF 排查命令与镜像配置说明 |

## 2. 测试结果

```
Ran 299 tests in 30.015s

OK
```

- 用例数：299（v3.7.0 的 294 + `test_v38.py` 5 项）
- 新增测试：模型域名识别、DoH 优先、`HF_ENDPOINT` 合并/去重、诊断渲染。
- 覆盖率：**49.1%**（`model_sources.py` 78.2%、`model_gateway.py` 63.0%、`model_check.py` 40.9%）。

## 3. 实测

- 打包 EXE `--model-check --out <json>`：退出码 0，约 14.7 秒，生成 JSON。
- 直连结果：HF 镜像 HTTP 206、ModelScope HTTP 200；本地代理未启动时按预期连接失败。
- `--selftest-gui`：退出码 0。
- `--doctor`：没有发现明显问题。

## 4. 产物

| 产物 | 大小 | SHA256 |
| --- | ---: | --- |
| dist/GitHubAccelerator.exe | 12,951,092 B | `9185623f8589388642a15de058c6ee68ef09befe2ea85c4f5327367f22048fa8` |
| dist/GitHubAccelerator-Setup-3.7.1.exe | 24,216,001 B | `58a511fd0813cbb56ea81a817e66c7538ac531f540acdaa6539b6354f249c67e` |

与 `dist/SHA256SUMS.txt` 一致。

## 5. 使用

```bat
:: 诊断 HF/ModelScope 访问
GitHubAccelerator.exe --model-check --port 8787

:: Python 下载使用镜像
set HF_ENDPOINT=https://hf-mirror.com
```

如果直连成功而本地代理失败，说明代理规则/线路有问题；两者都失败，优先检查 DNS/网络；HF 官方失败而镜像成功，直接使用镜像或设置 `HF_ENDPOINT`。

## 6. 限制

- `--model-check` 的本地代理测试需要加速器正在运行，否则该列会显示连接失败。
- 全局代理模式才会让模型域名经过本地代理；PAC 模式下 HF/ModelScope 按原有代理或直连走。
- HF/ModelScope 只有提供 OpenAI 兼容端点时才能作为网关上游，模型仓库地址不是推理 API。