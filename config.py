"""配置与域名工具：应用标识、加速域名族、内置候选 IP、探测与测速参数。

主程序、routes.py、pipe.py 共用这些常量；放在独立模块里，子模块就不必反过来 import 主程序。
运行期会被界面 / 命令行修改的两项（SPLIT_ENABLED / SPLIT_STRATEGY）仍留在
github_accelerator.py 里，由它按需传给 routes 与 pipe。
"""
from __future__ import annotations

APP_NAME = "GitHub 加速器"
APP_ID = "GitHubAccelerator"
APP_VERSION = "3.7.2"
DEFAULT_PORT = 8787
# 本地端口被别的程序占用时，自动顺延尝试 DEFAULT_PORT+1 … DEFAULT_PORT+PORT_FALLBACK_TRIES。
# 实测最常撞车的是 8787 被上一次没退干净的实例或其它本地代理工具占着，
# 以前只能弹窗让用户自己换端口，现在自己找一个能用的一路跑下去。
PORT_FALLBACK_TRIES = 10
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GitHubAccelerator/" + APP_VERSION


# 加速的域名后缀：仅这些域名会走「取真实 IP + 握手拆分」逻辑。
# 除 GitHub 主域名族外，还包含 Codespaces（github.dev）、容器镜像（ghcr.io）、软件包（pkg.github.com）
# 与官方博客（github.blog）；这些域名没有内置候选 IP，线路完全来自加密 DNS 的实时结果。
ACCELERATED_SUFFIXES = ("github.com", "github.io", "githubusercontent.com", "githubassets.com",
                        "github.dev", "ghcr.io", "github.blog")

# 模型站域名：在全局代理模式下，本地代理遇到这些域名时优先用加密 DNS 的结果，
# 避免系统 DNS 污染把 huggingface.co 解析到错误地址。
MODEL_SUFFIXES = ("huggingface.co", "hf-mirror.com", "modelscope.cn",
                  "cdn-lfs.huggingface.co", "cdn-lfs-us-1.huggingface.co",
                  "cdn-lfs-eu-1.huggingface.co")
# 这些站点在 PAC 模式下始终直连，避免被 GitHub 代理或旧的手动代理规则误伤。
MODEL_DIRECT_SUFFIXES = ("hf-mirror.com", "modelscope.cn")

# 是否把 IPv6（AAAA）候选也纳入测速。开启后只影响「候选」：真的握手成功才会被线路表采用，
# 所在网络没有 IPv6 时这些候选会全部探测失败并自动剔除，不影响 IPv4 线路。
ENABLE_IPV6 = True

# 各域名族的候选 IP（DoH 结果会在此基础上补充；每个候选都会经过真实连接验证，失效的会被自动剔除）
# 候选来自 GitHub 官方公布的 IP 段（api.github.com/meta 的 web / git / api / shared_ingress），
# 并按「多轮实测成功率高」筛选过：2026-12-17 在开发网络下对官方段里 292 个地址各测 3 轮，
# 内置的老候选有 7 条成功率只有 1~2/3（网络一波动就没有可用线路），而官方段里有 21 条能稳定 3/3。
# 候选越多，「当下这一刻有可用且够快的线路」的概率越高——这比追求单条最快线路更重要，
# 因为实测同一 IP 相隔几分钟速度能差 8 倍，没有哪条线路是稳定的「最快」。
SEED_IPS = {
    "github.com": [
        # 首屏兜底优先用实测较快的几台（2026-12-18 本机日志：20.27.163.208 / 20.247.166.64 / 20.27.177.113）
        "20.27.163.208", "20.247.166.64", "20.27.177.113", "20.205.243.166", "140.82.112.3",
        "20.6.7.17", "140.82.116.3", "20.200.245.247",
        "140.82.121.3", "4.237.22.38", "140.82.116.4", "140.82.121.4", "140.82.112.4",
        "20.233.83.145", "140.82.113.4", "4.225.11.194", "140.82.114.4", "20.26.156.215", "20.87.245.0",
        "4.208.26.197",
        # 下面几台不一定是主站服务器，但分别是 API / 下载(codeload) / Gist 在各地使用的服务器；
        # 每个域名测速时会检查「是否正确提供该域名的内容」，用不上的会被自动剔除。
        "20.205.243.168", "20.27.177.116", "20.205.243.165", "20.247.166.65", "57.155.223.240", "57.155.223.241",
        # —— 以下来自官方 shared_ingress / web 段，多轮实测稳定可用的补充候选 ——
        "9.235.30.16", "9.235.30.32", "9.235.83.0", "9.235.100.0",
        "48.204.201.5", "4.249.131.164", "4.187.247.160", "4.232.238.192", "4.232.238.208",
        "20.215.35.192", "20.215.35.144", "20.215.35.160", "20.215.35.176",
        "172.194.218.192", "172.194.155.208", "135.235.149.144", "20.27.163.208",
        "20.26.68.64", "20.169.109.160", "20.207.73.82", "20.208.89.80", "20.208.91.0",
        "4.158.254.48", "4.159.197.192", "172.134.120.129", "172.182.252.133", "172.131.120.81",
        "20.64.190.225", "20.172.24.160", "20.217.135.5",
    ],
    # githubusercontent.com 一族（头像、raw 文件、发布包等）由 Fastly 承载。DNS 给出的 185.199.x.133 在部分网络
    # 整段不通，但同一批文件也可以从 Fastly 的其它共享节点取到（按握手域名路由，证书照常校验），这里多备一些。
    # Fastly 承载这一族的节点主机号都是 .133，分布在多个网段；下面按多轮实测（各 4 轮）的表现补齐，
    # 其中 146.75.64.133 / 151.101.48.133 / 167.82.84.133 稳定快于原有候选。
    "githubusercontent.com": [
        "185.199.108.133", "185.199.109.133", "185.199.110.133", "185.199.111.133",
        "167.82.8.133", "167.82.0.133", "199.232.192.133", "199.232.160.133", "167.82.4.133",
        "146.75.112.133", "146.75.60.133", "146.75.92.133", "199.232.64.133", "167.82.28.133",
        "23.235.37.133", "167.82.20.133", "104.156.85.133", "146.75.0.133", "146.75.76.133",
        "146.75.44.133", "146.75.28.133", "167.82.12.133", "199.232.28.133",
        # —— 以下是扫描 Fastly 各网段 .133 节点后，多轮实测稳定且更快的补充候选 ——
        "146.75.64.133", "146.75.40.133", "146.75.108.133",
        "151.101.48.133", "151.101.168.133", "151.101.180.133", "151.101.160.133",
        "151.101.132.133", "151.101.76.133",
        "167.82.84.133", "199.232.52.133", "199.232.48.133", "199.232.144.133",
        "199.232.196.133", "199.232.252.133",
    ],
    "githubassets.com": ["185.199.108.215", "185.199.109.215", "185.199.110.215", "185.199.111.215"],
    "github.io": ["185.199.108.153", "185.199.109.153", "185.199.110.153", "185.199.111.153"],
}

# 探测与测速时真实请求的路径。github.io 之外的这几个域名，真正的服务器对这些路径一定返回 200；
# 而「有响应但不是这个域名的服务器」会返回跳转或错误页，据此可以把它们剔除。
PROBE_PATHS = {
    "raw.githubusercontent.com": "/torvalds/linux/master/MAINTAINERS",
    "codeload.github.com": "/octocat/Hello-World/zip/refs/heads/master",
}


def probe_path(host: str) -> str:
    return PROBE_PATHS.get(host, "/")


# 给整族域名统一测速时使用的「域名 + 文件」
SPEED_REFERENCE = ("raw.githubusercontent.com", PROBE_PATHS["raw.githubusercontent.com"])
# 下载测速专用的文件路径：codeload 的探测文件（Hello-World）只有 1KB 左右，太短测不出速度，
# 会导致下载 ZIP 时只按响应延迟选线路（实测选到的线路只有十几 KB/s，而快的有几十 KB/s）。
# 测速只读取前几十 KB 就断开连接，不会真的下载整个压缩包。
SPEED_PATHS = {
    "codeload.github.com": "/torvalds/linux/zip/refs/heads/master",
}
SPEED_CACHE_TTL = 300     # 同一条线路的下载测速结果可以复用多久（秒）

# 加密 DNS 服务器（DoH, JSON 接口）的清单与并发查询逻辑在 doh.py 里：
# 多个源并发、单源超时收紧到 2.5 秒、结果缓存 5 分钟，并同时查询 AAAA 记录（IPv6 候选）。

PREWARM_HOSTS = (
    "github.com", "github.githubassets.com", "api.github.com", "avatars.githubusercontent.com",
    "raw.githubusercontent.com", "codeload.github.com", "objects.githubusercontent.com", "camo.githubusercontent.com",
)
# 曾被实测「按握手域名（SNI）直接重置」的站点。换 IP 无效，但这是特定网络环境下的现象，
# 别的网络里可能完全正常，所以不再写死为「不可用」，改为运行时探测：
# 真的连不上时才给出说明（见 Routes.sni_blocked_reason）。
SNI_SUSPECT_HOSTS = {
    "gist.github.com": "当前网络按域名阻断了 gist.github.com 的加密连接（握手阶段即被重置），换 IP 无效。"
                       "gist 的内容仍可通过 API（api.github.com/gists）或 raw 文件（gist.githubusercontent.com）读取。",
}
DIAG_URLS = (
    ("GitHub 官网", "https://github.com/"),
    ("仓库页面", "https://github.com/torvalds/linux"),
    ("API 接口", "https://api.github.com/zen"),
    ("ZIP 下载", "https://github.com/octocat/Hello-World/archive/refs/heads/master.zip"),
    ("头像图片", "https://avatars.githubusercontent.com/u/1024025?v=4"),
    ("raw 文件", "https://raw.githubusercontent.com/octocat/Hello-World/master/README"),
    ("静态资源 CDN", "https://pages.github.com/"),
)

ROUTE_TTL = 600          # 线路连通性测速结果的有效期（秒），过期后重新探测全部候选
# 实测同一条线路两次测量能差 8 倍（105 KB/s ↔ 13 KB/s），线路质量随时段剧烈波动，
# 所以复测与巡检都按「分钟级」收紧：以前 300 秒才复测一次，往往已经在用一条明显变慢的线路。
RERANK_INTERVAL = 30     # 同一域名两次「下载速度复测」之间的最小间隔（秒）
RERANK_IDLE_INTERVAL = 120  # 真实浏览正常时，主动复测下载速度的间隔（秒）。限速是按单条连接计的（实测同一 IP 并发 4 条连接能到 4 倍），测速走单独的连接，基本不和正在浏览的连接抢带宽
RERANK_LINES = 8         # 复测下载速度时检查当前排名靠前的多少条线路
RECHECK_LINES = 4        # 第一遍测完后，再测一次取较好值的线路数
MAINTAIN_INTERVAL = 10   # 后台巡检周期（秒）：检查线路是否过期、是否掉速需要复测
SPEED_SAMPLE_BYTES = 96 * 1024    # 完整测速时每个线路最多下载的数据量
SPEED_SAMPLE_SECONDS = 4.0        # 完整测速时每个线路最多花费的时间（秒）
# 首次把全部候选线路过一遍时先用短样本快速分出快慢，只有最好的几条再做完整测速（精度留给它们）。
SPEED_FIRST_BYTES = 48 * 1024
SPEED_FIRST_SECONDS = 2.0
PROBE_CACHE_TTL = 180    # 同族域名共享的连通性探测结果有效期（秒）
SHARED_PROBE_FAMILY = "githubusercontent.com"   # 这一族由同一批 Fastly 节点承载，证书覆盖 *.githubusercontent.com
SHARED_PROBE_HOST = "raw.githubusercontent.com"  # 用一个带真实文件路径的域名统一探测（结果更可靠）
PROBE_SLOTS = 32         # 同时进行的网络探测上限（所有域名共享），避免同时发起上百个握手
PROBE_WORKERS = 24       # 单个域名探测候选线路时的并发数（越大预热越快，但会抢带宽）
PROBE_PATH_WAIT = 5.0    # 某域名首次测速时最多等 5 秒（先对 DNS 线路做快速测速），超时再用种子 IP 兜底
SWITCH_MARGIN = 0.2      # 新线路的评分要比当前首选低这个比例以上才切换（滞回，避免测量噪声导致来回切换）
RACE_LINES = 3           # 建立上游连接时最多依次尝试几条线路（阶梯式并行建连）
RACE_DELAY = 0.25        # 首选线路连了这么久还没连上，才并行发起下一条（避免干等，又不抢走最优线路）
# 估算「打开该族域名的一个页面需要多少秒」时假设的传输量。按实测校准：主站 HTML 文档 43–93KB，
# 静态资源 CDN 在仓库页面一次要传约 290KB（HTTP/2 复用同一条连接），raw/图片大小不一。
PAGE_BYTES_BY_FAMILY = {
    "github.com": 64 * 1024,
    "githubassets.com": 288 * 1024,
    "githubusercontent.com": 128 * 1024,
    "github.io": 96 * 1024,
}
PAGE_BYTES_DEFAULT = 64 * 1024
# 被动测速：统计真实代理连接上的下载速度，不产生额外流量
LIVE_WINDOW = 240        # 被动观测样本的有效期（秒）
LIVE_SAMPLES = 8         # 保留最近多少个样本
LIVE_MIN_SAMPLES = 3     # 至少几个样本才判断「突然掉速」（线路波动大，门槛太高会错过切换时机）
LIVE_DROP_RATIO = 0.55   # 最近 2 个样本的中位数低于之前样本中位数的这个比例，认为线路突然变慢，提前复测
METER_GAP = 1.5          # 相邻两段数据间隔超过该值视为一次停顿/请求间隙，不计入传输耗时（秒）
METER_MIN_BYTES = 16 * 1024   # 一次连接至少要观测到这么多数据才计算速度
METER_MIN_ACTIVE = 0.12  # 一次连接里真正在传输的时间至少这么长才计算速度（秒）
FAILED_RETRY_INTERVAL = 60   # 某个域名一无所获后，再次尝试测速的间隔（秒）
COOLDOWN = 180           # 某个 IP 出现连接失败后的停用时间（秒）
# 同一条线路连续失败的次数达到 COOLDOWN_STRIKES 后，停用时间按 2 的倍数延长，最长 COOLDOWN_MAX。
# 内置候选里有的地址在当前网络里整段不通，每 3 分钟再试一次既浪费一次握手，又可能被并行建连捡回去。
COOLDOWN_STRIKES = 2
COOLDOWN_MAX = 1800
# IPv6 线路的评分不比 IPv4 差超过这个比例时优先用 IPv6：实测 IPv6 出口常常更顺（不挤 IPv4 网关），
# 但只有「实测差不多快」时才该偏向它，明显更慢时仍然用 IPv4。
IPV6_PREFERENCE = 0.05
PROBE_TIMEOUT = 5.0      # 单个 IP 的探测超时（秒）
CONNECT_TIMEOUT = 4.0    # 代理连接上游的超时（秒）。配合并行建连，单条线路建连慢不会拖住整个请求
SPLIT_DELAY = 0.0        # 拆分后两段之间的等待（秒）。转发两端都设了 TCP_NODELAY，两次 send 本身就是两个 TCP 报文，无需等待
# 加速开启期间巡检系统代理的间隔（秒）。别的代理软件（或用户手动改）会把系统代理改走，
# 以前只有「关了再开」才能恢复，现在每隔这么久检查一次并自动恢复。
PROXY_WATCH_INTERVAL = 20
PROXY_WATCH_MAX_FIX = 3  # 同一次「开启加速」期间最多自动恢复几次，避免和别的软件来回抢设置

# 自动更新：GitHub 仓库（owner/repo）。留空 = 关闭在线检查。
# 推送到 GitHub 后把这里改成「你的用户名/GitHubAccelerator」，也可以在设置里用 update_repo 覆盖。
UPDATE_REPO = "yueluo66/GitHubAccelerator"
UPDATE_API = "https://api.github.com/repos/{repo}/releases/latest"
UPDATE_CHECK_INTERVAL = 24 * 3600   # 启动时自动检查更新的最短间隔（秒）

def is_accelerated(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in ACCELERATED_SUFFIXES)


def is_model_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == s or host.endswith("." + s) for s in MODEL_SUFFIXES)


def family_of(host: str) -> str:
    """域名所属的「族」：同一族的主机由同一批服务器承载，测速结果可以互相参考。"""
    host = host.lower().rstrip(".")
    for suffix in SEED_IPS:
        if host == suffix or host.endswith("." + suffix):
            return suffix
    return host


def seed_ips_for(host: str) -> list[str]:
    return list(SEED_IPS.get(family_of(host), []))
