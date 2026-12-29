# GitHub 加速器

> 快速上手与项目结构见 [项目说明.md](项目说明.md)。开源许可：MIT；第三方说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

一个在 Windows 上帮助浏览器正常访问 GitHub 的小工具。提供一站式安装包（`GitHubAccelerator-Setup-<版本>.exe`）和单文件版（`GitHubAccelerator.exe`）两种形态，都不需要管理员权限。

## 安装、升级与卸载

发布文件在 `dist\` 目录：

| 文件 | 说明 |
| --- | --- |
| `GitHubAccelerator-Setup-3.7.2.exe` | **一站式安装包**（约 24MB）：双击后按向导选安装位置即可，默认装到 `%LOCALAPPDATA%\Programs\GitHubAccelerator`，不弹管理员权限确认；自动创建桌面、开始菜单快捷方式，并登记到「设置 → 应用 → 已安装的应用」 |
| `GitHubAccelerator.exe` | 单文件绿色版（约 12MB）：不想安装就直接双击运行，功能与安装版完全一致 |
| `SHA256SUMS.txt` | 上面两个文件的 SHA-256 校验和，可用 `certutil -hashfile <文件> SHA256` 核对 |

- 静默安装（脚本用）：`GitHubAccelerator-Setup-3.7.2.exe --silent [--dir 目录] [--no-desktop] [--run]`
- 升级：再运行一次新版安装包即可覆盖安装，已安装的版本会显示在安装向导里
- 卸载：在「设置 → 应用 → 已安装的应用」里找到「GitHub 加速器」点卸载，或用开始菜单里的「卸载 GitHub 加速器」；
  卸载会删除程序与快捷方式、清理卸载注册表项，并在系统代理或 Git 代理仍指向本程序时自动还原（按备份里记录的真实端口，还原 `--port` 指定的端口也没问题）。
  **只会删除程序自己写入的那几个文件**（主程序、README、CHANGELOG）；如果你把程序装在放有其它文件的目录里，该目录会被保留并提示你手动清理剩余文件。
- 两个 EXE 都写有完整的文件版本信息（右键 → 属性 → 详细信息 里可看到 v3.7.2、产品名、说明等），CHANGELOG 见 [CHANGELOG.md](CHANGELOG.md)
- **自动更新**：界面右上角「检查更新」会读 GitHub Releases 的最新版本；发现新版后下载安装包并校验 SHA256，确认后自动退出、静默安装并重启。启动时每 24 小时自动检查一次（可在设置里把 `auto_check_update` 设为 `false` 关闭）。
  仓库已配置为 `yueluo66/GitHubAccelerator`（`config.py` 的 `UPDATE_REPO`，可在设置里用 `update_repo` 覆盖）；Release 里需上传 `GitHubAccelerator-Setup-<版本>.exe` 与 `SHA256SUMS.txt`；命令行可用 `GitHubAccelerator.exe --check-update` 验证。

## 使用方法

1. 双击桌面快捷方式或 `GitHubAccelerator.exe`，程序启动后会自动测速，日志里会显示「github.com：N 条线路可用，最优 x.x.x.x」。
2. 点击 **开启加速**。状态变为绿色的「加速已开启」后，在浏览器里打开 <https://github.com> 即可。
3. 用完后点击 **关闭加速**；直接关闭窗口时默认**最小化到系统托盘**（加速保持运行），右键托盘图标可显示窗口、开关加速、
   **重新测速**（v2.0.0 起，测完用气泡提示最优线路）、在「握手拆分」子菜单里切换拆分策略（v2.1.0 起，
   当前策略打勾，切换后对新建连接立即生效、无需开关一次加速）或退出。
   不想用托盘，可取消勾选「关闭窗口时最小化到系统托盘」，恢复「关窗口即退出」。

其它按钮：

| 按钮 | 作用 |
| --- | --- |
| 重新测速 | 重新探测所有线路并重新比较下载速度（各域名并行，约半分钟），当访问变慢或失败时使用 |
| 连接诊断 | 通过本地代理依次访问 GitHub 官网、仓库页面、API 等，并显示结果与耗时，同时显示握手拆分实际生效的比例 |
| 复制 Git 配置 | 把 `git config --global http.proxy http://127.0.0.1:8787` 复制到剪贴板 |
| 打开日志目录 | 打开 `%APPDATA%\GitHubAccelerator`（运行日志 `app.log` 落盘在这里，崩溃后也能拿到） |
| 下载加速 | 主界面顶部的「下载加速」选项卡（就在主窗口里，不另开弹窗）：粘贴 GitHub 项目或文件链接，实测镜像与本工具线路后下载到本机 |

**加速范围与线路**（主界面「线路加速」选项卡中部）：

| 选项 | 作用 |
| --- | --- |
| 仅加速 GitHub（推荐） | 只把系统代理的自动配置脚本（PAC）指向本机，脚本里只有 GitHub 域名走本机线路，其余流量直连或走你原有的代理。**本程序崩溃、被杀也不会影响其它网站** |
| 全局代理（兼容模式） | 传统做法：所有流量都走本机代理。个别不认 PAC 的程序需要它，但本程序异常退出时会导致全系统断网 |
| 线路锁定 | 从下拉框选一条线路后点「锁定此线路」，之后不再自动切换；点「自动择优」恢复。锁定的线路连接失败时仍会临时回退到备用线路，设置会被记住 |

**下载太慢时切到主界面的「下载加速」选项卡**：主窗口顶部有「线路加速」和「下载加速」两个选项卡，点「下载加速」即可看到下载面板，粘贴 GitHub 项目或文件链接后点「开始下载」（链接输入框右侧有「粘贴」按钮，一键粘贴剪贴板里的链接；在输入框里按回车等同于点「开始下载」；保存目录和上次的链接会自动记住，下次打开不用重新填），面板里有进度条、实时速度、各通道实测结果和「暂停下载」「继续下载」「打开文件夹」按钮（「打开文件夹」始终可点：下载过文件会在资源管理器里定位到刚下载的包，没有下载时打开「保存到」的目录）：

- 支持粘贴**项目主页**（`https://github.com/owner/repo` 或直接写 `owner/repo`，自动通过 API 查默认分支并下载源码 zip）、**Releases 页**（`/releases`、`/releases/tag/<标签>`，下载该版本附件，没有附件则下该标签源码包）、**release 附件 / archive 压缩包 / raw 文件**链接（`/blob/` 网页地址自动转 raw）。
- 下载通道：**动态线路池**（远端 `routes.json` + 本地缓存 + 内置 20 条三级兜底，详见下方「线路池」）、raw 文件另加 jsDelivr；release 附件还会同时尝试**高校开源镜像站的 GitHub Release 镜像**：清华 TUNA、中科大 USTC、北外 BFSU、南大 NJU（`/github-release/<owner>/<repo>/<tag|LatestRelease>/<文件>`，只收录部分热门项目，未收录会 404 自动跳过）；最后再把本工具代理直连作为候选。所有通道同时测速、按速度从快到慢依次尝试，一条失败自动换下一条重试，不需要你手动选或改链接；测速结果谁先测完谁先显示，状态栏会提示「通道实测中（x/N）」，单个通道超时 10 秒。只接入公开的开源加速镜像与高校官方镜像站，不包含来源不明或存在法律风险的服务。
- 下载进行中直接关闭主窗口会弹窗确认，确认后自动取消当前下载并退出（已下载的部分会保留，下次可续传）。
- 速度优化：先读前 64KB 测速选最快的通道；服务器支持分段（Range）且文件 ≥ 512KB 时按大小自动 **2 / 3 / 4 段并行下载**再合并（绕开单连接限速），不支持时退回单连接；`gh-proxy.com` 等镜像支持优选 IP，避开系统 DNS 给出的坏节点。
- 卡顿自愈（v1.9.0 起）：单条连接 10 秒没有新数据就从断点重连；某分片明显比同伴慢（不足平均 1/3）会被踢掉换连接；
  整体速度掉到本次峰值 45% 以下时全体重连（等于自动「暂停→继续」），冷却 40 秒、最多 3 次。
- 状态码分级换线（v1.9.0 起）：504、403、404、429、520~524 等说明「这条线路自己不可用」的状态码立刻换下一条并拉黑本轮；
  500/502/503 先在同一线路隔 0.7 秒补试一次再换；全部失败时给出「所有线路都超时」这类能指导下一步的说明。
- 批量下载（v1.9.0 起）：点「批量下载…」，一行一个 `owner/repo`，扫描 Release 后勾选，按「仓库/平台」自动归档
  （Windows / macOS / Linux / Android / 其他）；可只取最新版、可选包含 Pre-release、可填 Token 提高 API 额度。
  v2.0.0 起还能勾选「只看未下载」（保存目录里已有的文件自动隐藏）与「按版本分组」（按 `仓库 · 版本` 插入分组行）。
- 一键复制 SHA256（v2.0.0 起）：下载完成后点「复制 SHA256」，把「文件名 + 摘要」整段复制到剪贴板。
- 固定下载线路（v2.0.0 起）：点通道区右侧「线路池…」查看每条线路的**成功率 / 平均速度 / 连续失败次数**，
  可点选「固定选中线路」；固定后只实测这一条（连上直接开下），它不可用时自动回落自动择优并在日志说明。
- 整轮网络失败自动重试（v2.0.0 起）：所有通道都没给出 HTTP 应答（超时 / 连接被重置 / DNS 失败）时，
  等 1 秒把整轮再试一次；有 HTTP 应答（403/404/504…）则不重试，避免白等。
- 分卷合并（v1.9.0 起）：识别 `*.part001` / `*.part002` 分卷并整组下载，全部到齐后按卷号合并；
  合并后用仓库根目录的 `SHA256SUMS.txt` / `SHA256SUMS` 核对，不符即删除报错。只贴一个分卷链接也会把同组其它卷找出来。
  v3.0.0 起若仓库还提供 `SHA256SUMS.parts.txt`，会先逐卷核对，只重下摘要不符的坏卷。
- 断点续传：取消或中断后已下载的部分会保留，再次下载同一文件时从断点继续（单连接与分段并行都支持）；通道出错产生的脏数据会被清理，不会被误续传。下载完成后会计算并在状态栏列出文件 SHA256，release 附件若带 GitHub 官方摘要会自动校验（校验不过或读不出内容都会删文件报错）。
- 断了自动续（v2.5.0 起）：整轮都没成功、但磁盘上已经攒下可续传的部分时，会自动从断点再续一次，不用再手动点「开始下载」。
- 内容不对换镜像（v2.5.0 起）：下完按「记录大小 + 官方 SHA256」核对，对不上就删掉文件、给这条线路记一次失败，
  换下一条线路重下一次（只一次）——镜像返回错误页/登录页/半截内容时不再整个任务判失败。
- 续传的安全检查（v1.7.1 起）：续传前会核对服务器返回的字节区间起点，起点对不上就放弃续传、重新完整下载；
  请求带 `If-Range`，源文件在两次下载之间更新过会自动从头下，不会把新旧内容拼在一起；下载结束时校验总长度，被截断会报错并自动换下一个通道；
  单连接（`<文件>.part`）与分段（`<文件>.<i>.part`）两套临时文件由 `<文件>.part.meta` 统一记录地址与模式，换地址或换下载方式会清掉旧临时文件；上次单连接下了一半时，这次仍用单连接把断点续完。
- 通道列表按「可用（快→慢）→ 不可用」排序，并标注每个源的类型（第三方镜像 / 高校镜像 / jsDelivr / 自定义 / 本工具直连）；正在使用的通道高亮「▶ 正在使用」，状态栏显示当前通道、平均速度与预计剩余时间，上次成功的通道前有 ★。
- 点通道区右侧的「自定义镜像…」可添加你自己的加速前缀（每行一个，如 `https://ghproxy.cc/`），保存后与内置镜像一起参与测速择优；与内置源重复会自动跳过。只填你信任的公开镜像。
- 镜像服务器是第三方，只适合公开下载链接，请自行判断是否使用。命令行下仍可用 `--mirror <链接>` 只测速并输出最快的链接。

**导出运行日志**：在主界面「线路加速」选项卡的运行日志右上角点「导出日志」，选择保存位置（默认桌面，文件名 `GitHub加速器日志-日期-时间.txt`）即可把全部运行日志一键导出为文本文件（UTF-8 带 BOM，记事本可直接打开）；旁边还有「清空日志」按钮（只清空界面显示，不影响导出前的内容）。
运行日志同时会落盘到 `%APPDATA%\GitHubAccelerator\app.log`（1MB 自动轮转、保留 3 份，未捕获异常记录完整 traceback），程序崩溃后也能拿到；点「打开日志目录」可直接打开该文件夹。

**让 Git 命令行也走加速**：Git 不读取 Windows 系统代理（也不读 PAC），但本工具会在开启加速时**自动**为 Git 配置代理，关闭加速或退出程序时**自动还原**；首次接管前会备份你原有的 Git 代理设置，还原时恢复原值。
默认（仅加速 GitHub 模式）只写按 URL 限定的几项（`http.https://github.com.proxy` 等），clone GitLab 或自建仓库不会被迫走本机代理；全局代理模式下才写 `http.proxy` / `https.proxy`。
如果只想手动设置，仍可点「复制 Git 配置」后粘贴执行；想立即清除可点「还原 Git 配置」或执行 `git config --global --unset http.proxy`。
`git@github.com:...` 形式的 SSH 地址不经过本工具，请改用 `https://github.com/...` 形式的地址。

## 它做了什么

访问 GitHub 困难通常有两个原因：域名解析被污染（解析到错误的 IP），以及连接在握手阶段被干扰。本工具在本地做了三件事：

1. **本地代理**：在 `127.0.0.1:8787` 启动一个代理（仅本机可访问）。开启加速时默认把系统代理的**自动配置脚本（PAC）**指向本机，脚本里只有 GitHub 域名走这个代理；浏览器和 Edge、Chrome 都默认跟随系统代理。选「全局代理」时才是把所有流量都指向本机。
2. **找最快的线路**：对 GitHub 相关域名，通过加密 DNS（腾讯 DNSPod、阿里 AliDNS、Cloudflare 共 5 个源并发，
   v2.0.0 起单源超时收紧到 2.5 秒、凑够 6 个地址即返回、结果缓存 5 分钟；同时查询 IPv4 与 IPv6 记录）
   和内置的候选地址拿到一批 IP，逐个做真实连接测试（IPv6 地址同样要真实握手成功才会被采用）。测试分三步：
   - **内容校验**：请求一个该域名必须能正确返回的地址。有些服务器「有响应」却并不提供这个域名的服务（例如主站服务器对下载请求只返回跳转），这类地址会被剔除。
   - **比较打开页面的快慢**：经每条线路真实下载一次页面，估算「打开一个页面需要多少秒」＝首字节时间 ＋ 页面传输量 ÷ 单连接速度。页面传输量按域名族的实测典型值估算（主站文档约 64KB，静态资源约 288KB，raw/图片约 128KB），这样资源多的站点会优先选带宽高的线路。浏览器访问一个网站通常只用一两条连接，所以单连接的实际速度远比延迟重要——晚高峰时不同线路能相差十倍以上。首轮用较小样本快速比较全部线路，再对最好的几条做完整测速，取较好的一次。
   - **持续复测**：同时统计真实浏览连接上的下载速度（不产生额外流量），如果当前线路突然掉速，一分钟内就会复测并切换到更快的线路；线路正常时每 5 分钟主动复测一次排名靠前的线路。新线路要比当前线路的估算耗时低 20% 以上才切换，避免被单次测量的波动带着来回跳。测不出下载速度的小接口类线路（如 API）只按响应延迟排序，不做定时的下载复测。某条线路出错时也会自动切换。每 10 分钟的连通性复检只重新探测线路是否可达，沿用已有速度排序，不再把所有线路重新下载一遍。

   测速分两步生效：几秒内先给出可用的线路，下载速度的比较在后台继续，不需要等它结束。候选分两批探测——先探加密 DNS 给出的几个地址（探到一条就发布一条），再探内置候选池；IPv6 记录与第一批探测并行查询，不挡在探测之前。IPv6 线路的评分在排序时按 5% 折让，所以「IPv6 比 IPv4 慢不到 5%」时优先走 IPv6，慢得更多时仍按真实快慢排。连续失败的线路跳过时间按倍数延长（3 → 6 → 12 → 24 分钟，上限 30 分钟），一旦在新一轮探测里连通就立即解除。启动时各域名并行预热（不同域名族同时测；`githubusercontent.com` 一族共用同一批 CDN 节点的探测和测速结果），约半分钟完成；`--selftest` 的结果 JSON 里有 `metrics.first_line_seconds`，就是「首个可用线路用时」。
3. **握手拆分转发**：转发浏览器发往 GitHub 的 TLS 握手数据时，把第一条握手记录拆成多条。握手记录的切分方式不在加密校验范围内，所以浏览器和 GitHub 服务器都认为是正常连接，而基于握手内容判断的连接干扰则识别不出来。
   v1.9.0 起可在「加速范围与线路 → 握手拆分」里选切法：**经典**（切第一个字节）、**按 SNI 域名边界切分**、**多段切分**（SNI 前后各一刀）；命令行对应 `--split-strategy classic|sni|multi`。

流量全程不被解密：本工具不安装证书，不修改加密内容，浏览时的流量不经过任何第三方服务器。只有 GitHub 相关域名（`github.com`、`github.io`、`githubusercontent.com`、`githubassets.com`、`github.dev`、`ghcr.io`、`github.blog`）会经过上述处理，其它网站的流量由代理原样直连。只有你主动使用「下载加速」选项卡时，工具才会把下载请求发给第三方镜像。

## 模型源与统一 API（v3.7.0 起）

### 1. 配置模型源

默认配置文件：`%APPDATA%\GitHubAccelerator\model_sources.json`，可复制项目根目录的
`model_sources.example.json` 修改。支持 Hugging Face 官方、`hf-mirror.com`、自建镜像、
ModelScope 直链和本地模型目录。

```json
{
  "sources": [
    {"id": "hf-mirror", "type": "huggingface", "base_url": "https://hf-mirror.com",
     "enabled": true, "priority": 5},
    {"id": "hf-official", "type": "huggingface", "base_url": "https://huggingface.co",
     "enabled": true, "priority": 10, "token_env": "HF_TOKEN"},
    {"id": "modelscope", "type": "modelscope", "base_url": "https://modelscope.cn",
     "enabled": true, "priority": 30,
     "resolve_template": "https://modelscope.cn/models/{repo}/resolve/master/{path}"}
  ]
}
```

`priority` 越小越优先；镜像失败会自动尝试下一个来源。Token 只从环境变量读取，
不要写进 JSON，也不要把官方 Token 发给不可信镜像。

### 2. 下载模型/数据集

```bat
:: 单个文件（HF resolve、hf-mirror 或 ModelScope 直链）
GitHubAccelerator.exe --model-download ^
  "https://huggingface.co/Qwen/Qwen2.5-7B-Instruct/resolve/main/config.json" ^
  --model-out "D:\models"

:: 整个 Hugging Face 仓库
GitHubAccelerator.exe --model-repo Qwen/Qwen2.5-7B-Instruct --repo-type model --revision main --model-out "D:\models"

:: 数据集
GitHubAccelerator.exe --model-repo owner/dataset --repo-type dataset --revision main --model-out "D:\datasets"
```

下载复用现有分段/断点续传：支持 Range 时并行分段，多个镜像可共同提供分片；不支持 Range 时
退回单连接。已有完整文件会跳过，`.part` 文件可续传。

### 3. 启动 OpenAI 兼容网关

```bat
GitHubAccelerator.exe --serve --gateway-port 8080
```

默认配置：`%APPDATA%\GitHubAccelerator\model_gateway.json`，示例见
`model_gateway.example.json`。请求使用 `provider/model` 路由：

```text
POST http://127.0.0.1:8080/v1/chat/completions
{"model": "local/qwen2.5:7b", "messages": [{"role": "user", "content": "你好"}]}
```

- `local/...`：转发到本地 OpenAI 兼容服务（Ollama、llama.cpp、vLLM 等）
- `openai/...`：转发到 OpenAI API
- `hf/...`、`modelscope/...`：只有对方提供 OpenAI 兼容端点时才配置；模型仓库本身不是推理 API

网关默认只监听 `127.0.0.1`；设置环境变量 `GATEWAY_API_KEY` 后，请求需带
`Authorization: Bearer <key>`。不要把网关直接暴露到公网。

### 4. Hugging Face 访问排查

开启加速后如果 HF 打不开，先运行：

```bat
GitHubAccelerator.exe --model-check --port 8787
```

它会分别显示 HF 官方、`hf-mirror.com`、ModelScope 的 DNS、直连和本地代理结果：
直连成功而本地代理失败，说明代理规则/线路有问题；两者都失败，优先检查 DNS/网络；
HF 官方失败而镜像成功，直接使用镜像。Python 下载可设置：

```powershell
$env:HF_ENDPOINT = "https://hf-mirror.com"
```

全局代理模式下，本地代理遇到 `huggingface.co`、`hf-mirror.com`、`modelscope.cn`
及其 CDN 域名时会优先使用加密 DNS，减少系统 DNS 污染导致的错误解析。

主界面「打开 HF 镜像」按钮可直接打开 `https://hf-mirror.com`；PAC 模式下
`hf-mirror.com` 和 `modelscope.cn` 始终直连，不受旧手动代理规则影响。模型下载默认优先镜像。

## 已知限制

- **`gist.github.com` 在部分网络下无法访问（不是 IP 问题）**。开发时的网络环境里，只要 TLS 握手时域名填的是 `gist.github.com`，连接就会立刻被重置——同一批 GitHub IP 换成 `github.com`、`api.github.com` 等域名就能握手成功。这是按域名（SNI）的拦截，换 IP 没有用。现在程序不再写死这个结论，而是**运行时探测**：候选线路全部握手失败时才判定为被阻断并给出说明；在没有这种封锁的网络里可以正常访问。gist 的 API（`api.github.com/gists`）和 raw 文件（`gist.githubusercontent.com`）不受影响。
- **`*.githubusercontent.com` 依赖备用 CDN 节点**。头像、raw 文件、发布包下载所在的这一族域名，其 DNS 解析到的地址在部分网络整段不通，本工具会改用同样承载这些文件的其它 CDN 节点（连接时照常校验该域名的证书，内容不会被替换）；如果这些节点也不通，表现为网页上的头像和原始文件加载失败。
- **网络环境会变化**。不同地区、不同运营商、不同时间的拦截情况差别很大，本工具不保证在所有网络下都有效。如果提示「暂未找到可用线路」，可以稍后点「重新测速」。
- **速度取决于本地到海外的线路**。实测限速是按单条连接计的（同一 IP 并发 4 条连接能到 4 倍），而浏览器访问一个网站通常只用一两条连接，所以打开页面的速度有上限（开发时晚高峰单连接约 10–75 KB/s，最近一次实测只有 8–20 KB/s）。本工具能做的是在可用线路里选最快的，并随线路质量变化自动切换，不能突破线路本身的上限。下载文件时可以用「下载加速」窗口走第三方镜像站；镜像速度同样随网络时段波动（开发时某次实测 gh-proxy.com 约 10–20KB/s、`gh.monlor.com` 约 27KB/s，`ghfast.top` 在该网络解析不到——这些都只是某次实测，实际以工具每次的自动测速结果为准），服务器支持分段时会用 2/3/4 段并行提高总带宽；镜像域名解析异常时可配置 `mirror_ips.json` 使用优选 IP。
- **线路池是外部数据**。线路表来自开源项目 release-downloader 维护的 `routes.json`（Apache-2.0），
  镜像站集体换域名/跑路只影响这份数据，客户端 12 小时自动更新一次；拉不到时用上次缓存，再不行用内置 20 条。
  只想用固定几条线路时，在 exe 同目录放 `routes.txt`（一行一条 `名称|https://前缀/`）即可，与线路池一起去重；
  `routes.example.txt` 是可复制的模板，自建反代填 `我的反代|https://你的域名/` 即可接入。
- **线路质量随时段剧烈波动**。实测同一 IP 相隔几分钟两次测量能差 8 倍（105 KB/s ↔ 13 KB/s），所以工具会持续复测（默认 2 分钟一次，检测到掉速 30 秒内复测）并自动切换；手动锁定线路后不再自动切换。
- **本地代理异常退出时的影响取决于模式**。默认的「仅加速 GitHub」模式下，本程序被强制结束时 PAC 取不到，系统会退回原有代理设置，最坏只是 GitHub 变慢；重新打开本工具会自动修复。
  选了「全局代理」时，系统代理整体指向本机，本程序被强杀而未还原会导致浏览器暂时无法上网——所以请尽量用「关闭加速」或托盘菜单的「退出」来停用，不要强杀进程。
- **系统代理被别的软件改掉会自己恢复**。加速期间每 20 秒检查一次系统代理是否还是本程序写的那份设置，被改就记一条警告并恢复（同一次开启最多恢复 3 次；之后再被改会提示改用「全局代理」或关闭冲突的代理软件）。
- **测速样本失效时会降级**。静态资源地址拿不到、或测速样本没有返回可下载内容时，程序会退回「只按响应延迟排序」，并在「线路状态」和日志里写明原因（不再静默降级）。
- **仅在 Windows 10/11 上测试过**，系统代理功能依赖 Windows 注册表。

## 常见问题

**双击后提示端口被占用**
说明加速器已经打开了，不要重复运行。端口 `8787` 被占用时会自动顺延到 `8788…8797`（日志里会写明实际端口），
只有这一段端口全被占用才会提示；也可以在命令行里用 `GitHubAccelerator.exe --port 8788` 指定其它端口。

**怎么判断是哪一环出了问题**
在命令行里运行 `GitHubAccelerator.exe --doctor`：逐项报告端口占用、系统代理当前值、PAC 是否可获取、直连 `github.com` 的证书握手、各加密 DNS 源的耗时、各域名族解析到的地址，以及设置/日志文件位置；有问题的项标为 `[故障]`，加 `--out result.json` 还能把结果存成一份 JSON。

**关闭加速后浏览器无法上网**
本工具异常退出（例如被强制结束）时，系统代理可能没来得及还原。重新打开本工具会自动修复，或者在 Windows「设置 → 网络和 Internet → 代理」里手动关闭「使用代理服务器」/ 清空「使用设置脚本」的地址。默认的「仅加速 GitHub」模式下一般不会出现这种情况。

**握手拆分到底有没有生效**
点「连接诊断」，末尾会显示「握手拆分 N/M 次生效（x%）」。拆分对部分网络并非必要，可以用 `GitHubAccelerator.exe --no-split` 关掉做对照。
如果经典切法打不开，可在「加速范围与线路」里换「按 SNI 域名边界切分」或「多段切分」——不同网络下有效的切法不一样。

**杀毒软件报警**
EXE 由 PyInstaller 打包且没有数字签名，部分安全软件可能误报。这是打包方式的通病：可以用 `dist\SHA256SUMS.txt` 核对文件完整性、用 `build.bat` 从源码重新构建比对，或在安全软件里把本程序加入信任。请只从可信来源获取本程序。

**开启后访问非 GitHub 网站变慢**
不应该出现这种情况，其它网站是由代理直连的。如果确实遇到，请点「连接诊断」并把日志反馈给开发者。

**日志里「打开页面约 x 秒」是什么**
测速时经该线路实际下载页面估算出的时间（首字节时间 ＋ 典型页面传输量 ÷ 单连接速度），可以据此了解当前网络到 GitHub 的线路质量。不同域名族的页面大小假设不同（主站约 64KB、静态资源约 288KB、raw/图片约 128KB）。这个数明显偏大（例如超过 5 秒）说明当前时段线路本身较差，并非工具故障。

## 说明

本工具用于个人学习和开发时访问 GitHub。请遵守所在地区法律法规以及所在单位的网络管理规定，不要用于其它用途或对外分发。

## 从源码构建

程序源码是 `github_accelerator.py`（主程序：代理转发、PAC/系统代理、Git 代理、下载镜像、命令行入口）、
`downloader_ui.py`（主界面「下载加速」选项卡、链接解析与按测速顺序换线路的编排）、
`mirrors.py`（下载镜像与线路池：内置表/远端 routes.json/本地缓存/routes.txt、成功率统计、单条线路测速）、
`transfer.py`（断点续传元数据、单连接与分段并行下载，不依赖界面）、`verify.py`（SHA256、分卷合并、SHA256SUMS 核对）、
`tray.py`（系统托盘，纯 ctypes）、
`gui.py`（tkinter 主界面）、`routes.py`（线路表：探测、测速、排序、后台巡检）、`pipe.py`（双向转发与被动测速）、
`config.py`（应用标识与网络参数）、`handshake.py`（ClientHello 解析与握手拆分策略）、`doh.py`（多源加密 DNS 与缓存）、
`doctor.py`（`--doctor` 自检：只读检查端口/系统代理/PAC/证书/加密 DNS/路径），
运行只依赖 Python 标准库；打包需要 PyInstaller（`build.bat` 会自动装到 `.venv`）。安装 Python 3.10 及以上版本（勾选 tcl/tk 组件）后，在项目目录执行：

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install pyinstaller
.venv\Scripts\python.exe make_release.py
```

`make_release.py` 会读取 `config.py` 里的版本号并核对 `installer.py` 的版本号一致，然后一次产出：

- `version_info.txt` / `version_info_setup.txt`：Windows 版本信息资源（文件版本、产品版本、说明、产品名等，写进两个 EXE 的属性里）
- `assets\app.ico`：应用图标（由 `tools\make_icon.py` 用标准库绘制，无需 Pillow）
- `dist\GitHubAccelerator.exe`：带图标和版本信息的单文件程序
- `dist\GitHubAccelerator-Setup-<版本>.exe`：一站式安装包（内嵌程序、README、CHANGELOG）
- `dist\SHA256SUMS.txt`：校验和

只构建单文件程序也可以双击 `build.bat`（输出 `dist\GitHubAccelerator.exe`，版本信息取自 `version_info.txt`）。发版前记得同步更新 `config.py` 的 `APP_VERSION`、`installer.py` 的 `APP_VERSION` 和 `CHANGELOG.md`。

`installer.py` 是安装向导（tkinter）：欢迎页 → 选择目录/桌面快捷方式/安装后运行 → 安装进度 → 完成；同时支持 `--silent` 静默安装。`tools` 目录是开发时用的诊断脚本（页面加载模拟、多轮计时、线路测速等），运行程序不需要它们。

命令行参数：`--port <端口>` 指定端口；`--headless` 只启动代理而不修改系统代理；`--selftest --out <文件>` 运行一次诊断并把结果写入 JSON；`--doctor [--out <文件>]` 只读自检（端口占用、系统代理、PAC、证书握手、各 DoH 源耗时、线路快照、设置与日志路径，文本输出，给 `--out` 时另写一份 JSON）；`--mirror <链接>` 实测下载镜像速度并输出最快的下载链接；`--diagnose <链接>` 真实链路诊断（本机到国内镜像带宽 + 各下载通道速度，可配 `--out` 写 JSON）；`--selftest-gui` 无窗口创建一次界面与本地代理，1.2 秒后自动退出（GUI 冒烟）；`--no-split` 关闭 TLS 握手拆分（对照排查用）；`--split-strategy classic|sni|multi` 指定握手拆分策略；`--uninstall [--silent]` 卸载本程序（安装版写入系统卸载项的命令）。

回归测试（纯标准库，不需要联网）：`python tests/test_download_resume.py`（续传与内容校验）、`python tests/test_v18.py`（PAC、代理范围、线路锁定、非阻塞转发等）、`python tests/test_v19.py`（线路池、状态码换线、分卷合并、握手拆分策略等）、`python tests/test_v20.py`（整轮重试、固定线路、DoH 缓存与 IPv6 候选等）、`python tests/test_v21.py`（托盘切换握手拆分策略）、`python tests/test_v22.py`（端口被占用自动顺延、本程序 PAC 的归属判定、旧端口残留清理、系统代理巡检）、`python tests/test_v23.py`（DNS 候选先探先发布、失败线路延长跳过、IPv6 优先、首个可用线路指标）、`python tests/test_v24.py`（`--doctor` 自检的端口/系统代理/PAC/加密 DNS/输出与退出码）、`python tests/test_v25.py`（下载中断自动续传、校验失败换镜像重下、拆分后模块的导出面与无界面依赖）、`python tests/test_v26.py`（续传失败改走全新下载、断点是否损坏的判定、分卷组校验失败整组换线路重下）、`python tests/test_v27.py`（安装程序的 payload/快捷方式/卸载注册表/静默安装、发版脚本的版本一致性与版本资源生成）、`python tests/test_v28.py`（下载通道错误文案、连续失败线路跳过、不可用通道折叠）、`python tests/test_v29.py`（镜像优选 IP、IP 透传、2/3/4 段自适应）、`python tests/test_v30.py`（分卷逐卷校验、线路冷却退避）、`python tests/test_v31.py`（多镜像分片、IP 池轮换、线路池多订阅源）、`python tests/test_v32.py`（GUI 冒烟：创建界面、启动代理、自动退出）、`python tests/test_v33.py`（下载历史、限速接口、链路诊断）、`python tests/test_v34.py`（首请求不阻塞、首屏等待上限）、`python tests/test_v35.py`（999MB 大文件 Range 优先与截断保护）、`python tests/test_v36.py`（自动更新：版本比较、SHA256 校验、下载与引导脚本）、`python tests/test_pipe.py`（真实 socket 跑双向转发、背压、半关闭与上游重置），或 `python -m unittest discover -s tests` 一次跑完。

覆盖率（纯标准库，不装 `coverage` 包）：`.venv\Scripts\python.exe tools\coverage_run.py --out coverage-report.txt`，报告含每个模块的可执行行数、已覆盖行数与未覆盖行号。
