"""GitHub 下载加速面板（第三方镜像 + 本工具线路），内嵌在主界面的「下载加速」选项卡里。

粘贴 GitHub 项目或文件链接即可下载：
  - 项目地址 https://github.com/owner/repo（或 owner/repo）→ 自动下载默认分支源码 zip；
  - Releases 页 /releases、/releases/tag/<tag> → 下载该版本附件（没有附件则下该 tag 源码包）；
  - release 附件 / archive 压缩包 / raw 文件 / /blob/ 网页文件地址。
第三方镜像与本工具代理直连会同时测速，按速度排序依次尝试；服务器支持 Range 且文件较大时自动多段并行下载。
线路表是动态的：从远端 routes.json 拉取（12 小时一次）、本地缓存、内置表三级兜底，
exe 同目录放 routes.txt 还能补充私有线路，镜像换域名不用等软件更新。
遇到 504/502 这类「线路自己挂了」的状态码会立刻换线并拉黑本轮，不再在死线路上反复重试。

v2.5.0 起按职责拆成四个模块，本模块保留界面、链接解析与下载编排：
  * mirrors.py —— 线路表、线路池缓存、历史成功率、单条线路测速；
  * transfer.py —— 断点续传状态机、单连接 / 分段下载（不依赖 tkinter）；
  * verify.py —— SHA256、分卷合并、按 SHA256SUMS 核对。
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import github_accelerator as ga
from mirrors import (BUILTIN_ROUTES, POOL_FILE, POOL_MAX_PROBE, POOL_TTL, ROUTE_DEAD_CODES, SKIP_STREAK,
                     STATS_FILE, _channel_kind, _fetch_pool, _http_status, _parse_pool, _pool_lock,
                     _pool_state, _prefix_of, _probe, _read_pool_cache, _write_pool_cache, custom_routes,
                     http_hint, note_route, pool_summary, preferred_ip, preferred_ips, route_health,
                     summarize_failures, university_candidates)
from transfer import (LARGE_FILE_BYTES, PARALLEL_MAX, PARALLEL_PARTS, RETRY_ROUND_DELAY,
                      DownloadCancelled, VerifyMismatch, _clear_meta, _download_parts, _download_stream,
                      _drop_file, _parse_content_range, _parts_for_size, _probe_range, _save_meta,
                      _verify_file_size, discard_resume, download_candidate, resume_leftover,
                      set_speed_limit)
from verify import (_merge_volumes, _parse_sha256sums, _sha256_of, fetch_parts_sha256sums,
                    fetch_sha256sums, part_mismatches, verify_against_sums)

# 上面这些名字以前就定义在本模块，拆分后照样从这里导出：界面、批处理与测试都不用改。
# 其中 download_candidate / _probe / _load_ui_config 仍是打桩点——下面调用它们时用的是
# 本模块的全局名，所以「打在本模块上的桩」一定生效（不会被拆出去的实现绕过）。

# 线路表本身（内置表、远端 routes.json、本地缓存、routes.txt）在 mirrors.py；
# 这里只决定「什么时候拉、拉不到退到哪一级」——这取决于界面的使用节奏，属于本层的事。
_pool_fetching = False                # 只在 refresh_routes 与 warm_pool_async 之间共享


def refresh_routes(force: bool = False) -> dict:
    """刷新线路池：缓存还新鲜就不发请求；过期了先用旧缓存，后台再拉；拉不到退缓存、最后退内置表。

    界面启动时会后台预热一次，所以下载时通常已经拿到远端线路，不会卡在「拉线路表」上。
    """
    global _pool_fetching
    cached = _read_pool_cache()
    cached_routes = _parse_pool(cached)
    fetched = float(cached.get("fetched") or 0)
    fresh = bool(cached_routes) and (time.time() - fetched) < POOL_TTL
    if fresh and not force:
        with _pool_lock:
            _pool_state.update(routes=cached_routes, source="cache",
                               fetched=fetched, updated=str(cached.get("updated") or ""))
            return dict(_pool_state)
    if not force and _pool_fetching:          # 已有线程在拉：先用手头的，不等它
        with _pool_lock:
            if _pool_state["routes"]:
                return dict(_pool_state)
        return {"routes": list(BUILTIN_ROUTES), "source": "builtin", "fetched": 0.0, "updated": ""}
    if not force and cached_routes:           # 有旧缓存：先给用户用，后台刷新
        with _pool_lock:
            _pool_state.update(routes=cached_routes, source="cache",
                               fetched=fetched, updated=str(cached.get("updated") or ""))
            snapshot = dict(_pool_state)
        threading.Thread(target=refresh_routes, kwargs={"force": True}, daemon=True,
                         name="routes-refresh").start()
        return snapshot

    _pool_fetching = True
    try:
        routes, updated = _fetch_pool()
        if routes:
            _write_pool_cache(routes, updated)
            with _pool_lock:
                _pool_state.update(routes=routes, source="remote",
                                   fetched=time.time(), updated=updated)
                return dict(_pool_state)
        if cached_routes:
            with _pool_lock:
                _pool_state.update(routes=cached_routes, source="cache",
                                   fetched=fetched, updated=str(cached.get("updated") or ""))
                return dict(_pool_state)
        with _pool_lock:
            _pool_state.update(routes=[], source="builtin", fetched=time.time(), updated="")
            return dict(_pool_state)
    finally:
        _pool_fetching = False


def warm_pool_async() -> None:
    """后台预热线路池（界面创建时调用一次），避免第一次下载卡在拉线路上。"""
    if _pool_fetching:
        return
    threading.Thread(target=refresh_routes, kwargs={"force": False}, daemon=True,
                     name="routes-warm").start()


def all_routes(force: bool = False) -> list[tuple[str, str]]:
    """生效线路 = 线路池（远端/缓存/内置）+ 用户自定义 routes.txt（按前缀去重）。"""
    state = refresh_routes(force)
    routes = state["routes"] or list(BUILTIN_ROUTES)
    out = list(routes)
    for name, prefix in custom_routes():
        if not any(existing == prefix for _n, existing in out):
            out.append((name, prefix))
    return out



def _api_get(path: str, port: int, timeout: float = 12.0, token: str = "") -> dict:
    """通过本工具本地代理访问 api.github.com（走加速线路，不用直连）。token 可提高每小时额度。"""
    proxy = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    headers = {"User-Agent": "GitHubAccelerator", "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    req = urllib.request.Request("https://api.github.com" + path, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _repo_zip_items(owner: str, repo: str, port: int, token: str = "") -> list[dict]:
    branches = []
    try:
        info = _api_get(f"/repos/{owner}/{repo}", port, token=token)
        branch = info.get("default_branch")
        if branch:
            branches.append(branch)
    except Exception:  # noqa: BLE001
        pass
    if not branches:                  # 查不到仓库信息（限流/失败）时按 main → master 依次尝试
        branches = ["main", "master"]
    return [{"name": f"{repo}-{b}.zip",
             "url": f"https://github.com/{owner}/{repo}/archive/refs/heads/{b}.zip",
             "size": 0, "sha256": None, "repo": f"{owner}/{repo}"}
            for b in branches]


VOLUME_RE = re.compile(r"^(?P<base>.+)\.part(?P<num>\d{3,})$", re.I)


def _volume_parts(name: str):
    """识别分卷文件名：ComfyUI-aki-v3.2.7z.part001 → (ComfyUI-aki-v3.2.7z, 1)。"""
    match = VOLUME_RE.match(name or "")
    if not match:
        return None
    return match.group("base"), int(match.group("num"))


def _annotate_volumes(items: list[dict]) -> list[dict]:
    """给同一批附件标注分卷关系并按「组名 + 卷号」排好，合并时顺序不会乱。"""
    for idx, item in enumerate(items):
        found = _volume_parts(item.get("name") or "")
        if found:
            item["group"], item["part"] = found
    indexed = list(enumerate(items))
    indexed.sort(key=lambda pair: (pair[1].get("group") or "", pair[1].get("part") or 0, pair[0]))
    return [item for _i, item in indexed]


def _release_items(owner: str, repo: str, tag: str | None, port: int, token: str = "") -> list[dict]:
    path = (f"/repos/{owner}/{repo}/releases/tags/{urllib.parse.quote(tag)}" if tag
            else f"/repos/{owner}/{repo}/releases/latest")
    try:
        data = _api_get(path, port, token=token)
    except Exception:  # noqa: BLE001
        data = None
    items = []
    if isinstance(data, dict):
        ref = str(data.get("tag_name") or tag or "")
        for asset in data.get("assets") or []:
            url = asset.get("browser_download_url")
            if url:
                digest = (asset.get("digest") or "").strip()      # GitHub API 对附件提供 "sha256:..." 摘要
                sha = digest.split(":", 1)[1] if digest.lower().startswith("sha256:") else None
                items.append({"name": asset.get("name") or "asset", "url": url,
                              "size": int(asset.get("size") or 0), "sha256": sha,
                              "repo": f"{owner}/{repo}", "ref": ref})
        if not items and data.get("tag_name"):
            t = data["tag_name"]
            items.append({"name": f"{repo}-{t}.zip",
                          "url": f"https://github.com/{owner}/{repo}/archive/refs/tags/{urllib.parse.quote(t)}.zip",
                          "size": 0, "sha256": None, "repo": f"{owner}/{repo}", "ref": t})
    return _annotate_volumes(items) or _repo_zip_items(owner, repo, port, token)


def _all_release_items(owner: str, repo: str, port: int, token: str = "",
                       include_pre: bool = False, pages: int = 1) -> list[dict]:
    """批量扫描用：一次取多个版本的附件（默认只要正式版）。"""
    out: list[dict] = []
    for page in range(1, max(1, pages) + 1):
        try:
            data = _api_get(f"/repos/{owner}/{repo}/releases?per_page=30&page={page}", port, token=token)
        except Exception:  # noqa: BLE001
            break
        if not isinstance(data, list):
            break
        for release in data:
            if not include_pre and (release.get("prerelease") or release.get("draft")):
                continue
            ref = str(release.get("tag_name") or "")
            for asset in release.get("assets") or []:
                url = asset.get("browser_download_url")
                if not url:
                    continue
                digest = (asset.get("digest") or "").strip()
                sha = digest.split(":", 1)[1] if digest.lower().startswith("sha256:") else None
                out.append({"name": asset.get("name") or "asset", "url": url,
                            "size": int(asset.get("size") or 0), "sha256": sha,
                            "repo": f"{owner}/{repo}", "ref": ref,
                            "tag": ref or "最新版", "prerelease": bool(release.get("prerelease"))})
        if len(data) < 30:
            break
    return _annotate_volumes(out)


def resolve_input(text: str, port: int, token: str = "") -> list[dict]:
    """把用户粘贴的内容解析成要下载的文件列表：[{"name", "url", "size"}, ...]。

    贴的是分卷（*.part001/002…）时，会通过 API 把同一组里的其它卷一起找出来按卷号排序，
    这样「只贴一个分卷链接」也能下全并自动合并。
    """
    raw = (text or "").strip()
    if not raw:
        return []
    if re.match(r"^[\w.-]+/[\w.-]+/?$", raw):
        raw = "https://github.com/" + raw.rstrip("/")
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw.lstrip("/")
    parts = urllib.parse.urlsplit(raw)
    host = (parts.hostname or "").lower()
    if host in ("raw.githubusercontent.com", "codeload.github.com", "objects.githubusercontent.com",
                "gist.githubusercontent.com", "release-assets.githubusercontent.com"):
        name = urllib.parse.unquote(parts.path.rstrip("/").split("/")[-1]) or "download"
        return [{"name": name, "url": raw, "size": 0, "sha256": None}]
    if host not in ("github.com", "www.github.com"):
        raise ValueError("只支持 GitHub 链接（github.com、raw.githubusercontent.com 等）")
    seg = [s for s in parts.path.split("/") if s]
    if len(seg) < 2:
        raise ValueError("链接里缺少 owner/repo，例如 https://github.com/owner/repo")
    owner = seg[0]
    repo = seg[1][:-4] if seg[1].endswith(".git") else seg[1]
    rest = seg[2:]
    if rest:
        if rest[0] == "archive":
            return [{"name": urllib.parse.unquote(seg[-1]), "url": raw, "size": 0, "sha256": None,
                     "repo": f"{owner}/{repo}"}]
        if rest[0] == "releases":
            if len(rest) >= 3 and rest[1] == "download":          # /releases/download/<tag>/<file>
                tag = rest[2]
                name = urllib.parse.unquote(rest[3] if len(rest) > 3 else seg[-1])
                found = _volume_parts(name)
                if found:                                        # 分卷：把同组其它卷一并取回来
                    group = [it for it in _release_items(owner, repo, tag, port, token)
                             if it.get("group") == found[0]]
                    if len(group) > 1:
                        return group
                return [{"name": name, "url": raw, "size": 0, "sha256": None,
                         "repo": f"{owner}/{repo}", "ref": tag}]
            tag = rest[2] if len(rest) >= 3 and rest[1] == "tag" else None
            return _release_items(owner, repo, tag, port, token)
        if rest[0] == "blob" and len(rest) >= 3:
            return resolve_input(ga._blob_to_raw(raw), port, token)
        if rest[0] == "raw" and len(rest) >= 3:
            return resolve_input(f"https://raw.githubusercontent.com/{owner}/{repo}/" + "/".join(rest[2:]),
                                 port, token)
        if rest[0] not in ("tree",):
            raise ValueError("这个 GitHub 页面没有可直接下载的文件；请粘贴项目主页、Releases 页或具体附件/文件链接")
    return _repo_zip_items(owner, repo, port, token)



def rank_channels(url: str, port: int, emit, extra_prefixes=None, routes=None) -> list[dict]:
    """并发实测各通道（线路池 + 高校镜像 + 自定义 + 原始地址走本工具代理），返回按速度排序的可用通道。

    线路池可能有 20 条以上，全测太慢：先按历史成功率/速度排出前 POOL_MAX_PROBE 条再实测，
    历史连挂两次的线路沉到最后（其它线路都不行时仍会用到）。
    """
    candidates = ga.download_candidates(url, extra_prefixes=extra_prefixes,
                                        routes=routes if routes is not None else all_routes())
    if not candidates:
        return []
    # 展示顺序：第三方镜像/自定义 → 高校镜像 → 本工具线路（原始地址），原地址放最后更直观
    others = [(n, l) for n, l in candidates if n != "原始地址"]
    originals = [(n, l) for n, l in candidates if n == "原始地址"]
    indexed = list(enumerate(others))      # 历史分相同时保持线路池原有顺序，不按字母乱排
    health_cache: dict[str, dict] = {}

    def health_of(pair: tuple[str, str]) -> dict:
        prefix = _prefix_of(pair[1], url)
        if prefix not in health_cache:
            health_cache[prefix] = route_health(prefix)
        return health_cache[prefix]

    indexed.sort(key=lambda pair: (-health_of(pair[1])["score"],
                                   health_of(pair[1])["streak"],
                                   pair[0]))
    others = [pair for _idx, pair in indexed]
    healthy = [pair for pair in others if not health_of(pair)["cooling"]]
    if healthy and len(healthy) < len(others):
        emit(("print", f"已跳过 {len(others) - len(healthy)} 条处于冷却期的线路（指数退避，最长 30 分钟），"
                       "本次不再逐个等它们超时…"))
        others = healthy
    if len(others) > POOL_MAX_PROBE:
        emit(("print", f"{pool_summary()}，先实测历史表现最好的 {POOL_MAX_PROBE} 条线路…"))
    ordered = others[:POOL_MAX_PROBE] + university_candidates(url) + originals
    local_proxy = f"http://127.0.0.1:{port}"
    probes = [(name, link, local_proxy if name == "原始地址" else None,
               [] if name == "原始地址" else preferred_ips(_prefix_of(link, url)))
              for name, link in ordered]

    def run_round(pairs: list[tuple[str, str, str | None, list[str]]]) -> list[dict]:
        """并发实测给定的一批通道，边测边往界面上贴结果，返回明细。

        并发上限 12：线路池 + 自定义镜像加多了也不至于一次性开几十个连接。
        """
        rows = []
        with ThreadPoolExecutor(max_workers=max(1, min(len(pairs), 12))) as pool:
            futures = {pool.submit(_probe, link, proxy, ips=ips): (name, link, proxy, ips)
                       for name, link, proxy, ips in pairs}
            for done, future in enumerate(as_completed(futures), 1):
                name, link, proxy, ips = futures[future]
                try:
                    res = future.result()
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "speed": 0.0, "ip": "",
                           "error": f"{type(exc).__name__}: {str(exc)[:50]}"}
                kind = _channel_kind(name)
                prefix = _prefix_of(link, url)
                note_route(prefix, bool(res["ok"]), float(res["speed"] or 0.0))
                hist = route_health(prefix)
                rows.append({"name": name, "kind": kind, "url": link, "proxy": proxy, "prefix": prefix,
                             "ip": str(res.get("ip") or ""), "ips": list(ips or []), "ok": res["ok"],
                             "speed": res["speed"], "health": hist})
                # 谁先测完谁先显示，不用等最慢的通道超时
                if res["ok"]:
                    emit(("mirror_row", name, kind, f"{res['speed']:.1f} KB/s"))
                    emit(("print", f"通道实测中（{done}/{len(pairs)}）：{name} 可用（{res['speed']:.1f} KB/s）…"))
                else:
                    emit(("mirror_row", name, kind, f"不可用（{res['error']}）"))
                    emit(("print", f"通道实测中（{done}/{len(pairs)}）：{name} 不可用，继续等其它通道…"))
        return rows

    def finish(rows: list[dict]) -> list[dict]:
        usable = sorted([r for r in rows if r["ok"]],
                        key=lambda r: (-r["speed"], -r["health"]["score"]))
        # 镜像和原始地址都测不通时，仍然把原始地址（本工具代理）留作最后再试一次
        fallback = [r for r in rows if not r["ok"] and r["name"] == "原始地址"]
        # 测速结束后按「可用(快→慢) + 不可用」重排，避免「先测完先显示」造成的乱序
        all_sorted = usable + [r for r in rows if not r["ok"]]
        emit(("print", f"通道测速完成：{len(usable)} 条可用、{len(rows) - len(usable)} 条不可用"
                       "（不可用通道最多显示 3 条，其余折叠）…"))
        emit(("mirror_reorder", [(r["name"], r["kind"], (f"{r['speed']:.1f} KB/s" if r["ok"] else "不可用"))
                                 for r in all_sorted]))
        return usable + fallback

    # 用户在线路池面板里固定的线路：只测它（连上了就直接用，省掉整轮测速时间）；
    # 它不可用时回落到自动择优，并把「固定线路失效」明确说出来，不让用户以为测速坏了。
    lock = str(_load_ui_config().get("lock_prefix") or "")
    if lock:
        fixed = [p for p in probes if _prefix_of(p[1], url) == lock]
        if fixed:
            emit(("print", f"已固定线路 {fixed[0][0]}，本次只实测这一条…"))
            rows = run_round(fixed)
            if any(r["ok"] for r in rows):
                return finish(rows)
            emit(("print", f"固定线路 {fixed[0][0]} 本次不可用，已回落到自动择优…"))
    return finish(run_round(probes))


def _try_round(ranked: list[dict], dest: str, emit, cancel: threading.Event,
               label: str) -> tuple[dict | None, list[tuple[str, str]], bool, set[int]]:
    """按测速顺序尝试一轮。返回 (成功的通道, 失败明细, 本轮是否全是网络类失败, 出现过的状态码)。

    网络类失败 = 没有任何一条线路给出 HTTP 应答（超时 / 连接被重置 / DNS 失败）；
    这类失败往往是瞬时抖动，换一轮可能全好，所以调用方会整轮再来一次。
    状态码集合只用来区分「线路活着但拒绝/挂了」和「续传请求被拒（416）」，不看具体是哪条线路。
    """
    dead: set[str] = set()
    failures: list[tuple[str, str]] = []
    statuses: set[int] = set()
    network_only = True
    for cand in ranked:
        if cand["url"] in dead:
            continue
        status = None
        for attempt in (0, 1):
            if cancel.is_set():
                raise DownloadCancelled()
            emit(("using", cand["name"]))
            emit(("print", f"{label}通过 {cand['name']} 下载 {os.path.basename(dest)} …"))
            try:
                best_speed = float(cand.get("speed") or 0.0)
                peers = [p for p in ranked
                         if p is not cand and p.get("url") != cand["url"] and p.get("ok")
                         and float(p.get("speed") or 0.0) >= best_speed * 0.25]
                chosen = dict(cand, peers=peers[:2]) if peers else cand
                download_candidate(chosen, dest, emit, cancel)
                note_route(str(cand.get("prefix") or ""), True)
                return cand, failures, network_only, statuses
            except DownloadCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                status = _http_status(exc)
                detail = f"HTTP {status}（{http_hint(status)}）" if status else str(exc)
                failures.append((cand["name"], detail))
                if status is not None:
                    statuses.add(status)
                    network_only = False       # 有 HTTP 应答：说明网络是通的，重试也没用
                note_route(str(cand.get("prefix") or ""), False)
                emit(("mirror_row", cand["name"], cand.get("kind") or _channel_kind(cand["name"]),
                      f"下载中断：{detail}"))
                _drop_file(dest)
                if status in ROUTE_DEAD_CODES:
                    # 500/502/503 先在同一线路补试一次（多为瞬时抖动）；504 和 4xx 立刻换线，
                    # 在网关上重试只是继续白等。
                    if status in (500, 502, 503) and attempt == 0:
                        time.sleep(0.7)
                        continue
                    dead.add(cand["url"])                          # 这条线路本轮不再用
                break
    return None, failures, network_only, statuses


def _resume_may_be_broken(statuses: set[int], network_only: bool) -> bool:
    """续传轮失败是不是「断点本身坏了」的信号。

    416 表示服务端认为请求的范围不成立（文件被换过、分片大小对不上），换掉断点才有意义；
    完全没有 HTTP 应答（连接被重置/超时）同样可能是旧字节接不上。反过来，线路明确回了
    403/404/5xx，说明问题在线路侧，扔掉用户攒下的大半截数据只会白费——那种情况留着重试。
    """
    return 416 in statuses or (network_only and not statuses)


def download_with_failover(ranked: list[dict], dest: str, emit, cancel: threading.Event,
                           label: str = "") -> tuple[dict, list[tuple[str, str]]]:
    """按测速顺序依次尝试各通道；线路级失败（504/5xx/403…）立刻换下一条并拉黑本轮。

    5xx 在同一条线路上补试一次（隔 0.7 秒）再换，避免一次抖动就把整条线路判死。
    整轮都是网络类失败（连一个 HTTP 应答都没收到）时，稍等一秒自动整轮重试一次——
    断网重连、Wi-Fi 切换这类抖动下，用户不用再手动点一次「开始下载」。
    两轮都不成但磁盘上已经攒下可续传的数据时，再从断点自动续传一次（v2.5.0）：
    大文件下到一大半才断的情况，重来一次只补剩下的部分，而不是从头再下。
    返回 (成功使用的通道, 失败明细)；全部失败时抛 RuntimeError，并带上能指导下一步的说明。
    """
    all_failures: list[tuple[str, str]] = []
    for round_no in (0, 1):
        if round_no:
            emit(("print", f"{label}所有通道都没有回应（网络类失败），1 秒后整轮重试一次…"))
            deadline = time.time() + RETRY_ROUND_DELAY
            while time.time() < deadline:
                if cancel.is_set():
                    raise DownloadCancelled()
                time.sleep(0.1)
        used, failures, network_only, _statuses = _try_round(ranked, dest, emit, cancel, label)
        all_failures += failures
        if used is not None:
            return used, all_failures
        if not network_only or not failures:
            break                       # 有线路给出了 HTTP 应答（或没有可试的线路）：重试没意义

    leftover = resume_leftover(dest)     # 上次中断留下多少字节（单连接 .part + 各分段）
    if leftover > 0 and ranked:
        emit(("print", f"{label}本次没下完，但已保存 {_fmt_size(leftover)}，"
                       "正在从断点自动续传一次（已下载的部分不会重下）…"))
        used, failures, network_only, statuses = _try_round(ranked, dest, emit, cancel, label)
        all_failures += failures
        if used is not None:
            return used, all_failures
        if _resume_may_be_broken(statuses, network_only):
            # 断点本身可能已经坏了（镜像换了文件、Range 语义不一致）：再拿旧字节去接只会一直错，
            # 清掉断点按全新下载再来一轮，代价只是这一轮，不是全部白下。
            emit(("print", f"{label}断点续传仍然失败，已丢弃已保存的断点数据，改为从头下载一次…"))
            discard_resume(dest)
            used, failures, _n, _s = _try_round(ranked, dest, emit, cancel, label)
            all_failures += failures
            if used is not None:
                return used, all_failures
        else:
            kept = resume_leftover(dest)
            if kept > 0:
                # 线路明确回了 HTTP 应答（拒绝/网关挂了）：问题不在断点，扔掉用户攒下的大半截只会白费
                emit(("print", f"{label}本次失败来自线路侧，已保存的 {_fmt_size(kept)} 仍然保留，"
                               "稍后重试可以从断点继续，不用从头下…"))
    raise RuntimeError(summarize_failures(all_failures))


def classify_asset(name: str) -> str:
    """按文件名判断平台，用于批量下载时归档到 仓库/平台/ 子目录（参考 release-downloader 的归类规则）。"""
    low = (name or "").lower()
    if low.endswith((".apk", ".aab", ".apks")):
        return "Android"
    if low.endswith((".dmg", ".pkg")) or low.endswith(".app.zip"):
        return "macOS"
    if low.endswith((".deb", ".rpm", ".appimage", ".flatpak", ".snap")):
        return "Linux"
    if low.endswith((".exe", ".msi", ".msix", ".msixbundle")):
        return "Windows"
    for key, label in (("windows", "Windows"), ("win64", "Windows"), ("win32", "Windows"),
                       ("macos", "macOS"), ("darwin", "macOS"), ("osx", "macOS"),
                       ("linux", "Linux"), ("android", "Android")):
        if key in low:
            return label
    return "其他"


def _verify_downloaded(dest: str, item: dict) -> str:
    """按「记录大小 + 官方 SHA256」核对刚下完的文件并返回摘要；对不上就删文件并抛 VerifyMismatch。"""
    _verify_file_size(dest, int(item.get("size") or 0))   # 有确切大小时先按大小兜底（防镜像返回错误页/半截）
    try:
        actual = _sha256_of(dest)
    except OSError:
        actual = ""
    expected = str(item.get("sha256") or "")
    if expected and not actual:
        _drop_file(dest)
        raise VerifyMismatch("下载完成后读不出文件内容，无法核对官方 SHA256，已删除该文件")
    if expected and actual.lower() != expected.lower():
        _drop_file(dest)
        raise VerifyMismatch(f"SHA256 校验失败（期望 {expected[:12]}…，实际 {actual[:12]}…），已删除该文件")
    return actual


def _download_verified(ranked: list[dict], dest: str, item: dict, emit, cancel: threading.Event,
                       label: str) -> tuple[dict, str]:
    """下载并按大小 / 官方 SHA256 核对；对不上就判这条线路本次失败，换下一条线路重下一次。

    镜像返回错误页、登录页或半截内容时，字节数和摘要一定对不上，这在第三方镜像上并不罕见。
    以前这种情况整个任务直接失败，用户得自己再点一次「开始下载」；现在自动换线重来一次（v2.5.0）。
    只重来一次：如果每条线路都给错内容，多半是上游文件真的被替换了，多试无益。
    返回 (成功使用的通道, SHA256)。
    """
    remaining = list(ranked)
    retried = False
    while True:
        cand, _failures = download_with_failover(remaining, dest, emit, cancel, label)
        try:
            return cand, _verify_downloaded(dest, item)
        except VerifyMismatch as exc:
            others = [c for c in remaining if c.get("url") != cand.get("url")]
            if retried or not others:
                raise                       # 已经换过一次，或没有别的线路可换：如实报错，别再空转
            emit(("print", f"{label}{exc}"))
            emit(("print", f"{label}换一条线路重下一次（本次不再使用 {cand.get('name') or '这条线路'}）…"))
            note_route(str(cand.get("prefix") or ""), False)   # 给错内容算这条线路一次失败，下次排序沉底
            remaining, retried = others, True


def _prefer_ranged_for_large(ranked: list[dict], size: int, emit) -> list[dict]:
    """大文件优先把支持 Range 的线路排到前面；没有支持的线路时明确提示 1GB 截断风险。"""
    if size < LARGE_FILE_BYTES:
        return ranked
    if len(ranked) < 2:
        emit(("print", "大文件只有一条候选线路，无法优先选分段线路；"
                       "单连接可能被镜像 1GB 限制截断，建议在 routes.txt 里补充自建反代。"))
        return ranked
    ranged, rest = [], []
    for cand in ranked[:4]:
        ok, total, _validator = _probe_range(str(cand["url"]), cand.get("proxy"),
                                             ip=cand.get("ip"), timeout=8.0)
        if ok and total >= LARGE_FILE_BYTES:
            ranged.append(cand)
        else:
            rest.append(cand)
    if ranged:
        emit(("print", f"大文件优先使用支持分段的 {len(ranged)} 条线路…"))
        return ranged + [c for c in ranked if c not in ranged]
    emit(("print", "没有线路支持分段；单连接可能被镜像 1GB 限制截断，建议换镜像或自建反代…"))
    return ranked


def _fetch_one(item: dict, folder: str, emit, cancel: threading.Event, port: int, extra: list,
               label: str = "", exclude: set[str] | None = None) -> dict:
    """下载单个文件：测速 → 失败换线路 → 按大小与官方 SHA256 核对，返回一条下载记录。

    exclude 里的通道本次不参与测速（分卷组校验失败后重下时，用来避开刚给过错误内容的那条线路）。
    """
    os.makedirs(folder, exist_ok=True)
    emit(("file_start",))
    emit(("print", f"{label}正在实测各下载通道速度…（{item.get('name') or '文件'}）"))
    emit(("mirror_clear",))
    ranked = rank_channels(item["url"], port, emit, extra_prefixes=extra)
    if exclude:
        ranked = [c for c in ranked if str(c.get("url") or "") not in exclude]
    if not ranked:
        raise RuntimeError(f"{item.get('name') or '文件'} 没有可用的下载通道"
                           + ("（给过错误内容的线路已排除）" if exclude else ""))
    item_size = int(item.get("size") or 0)
    for cand in ranked:
        cand["size"] = item_size
    ranked = _prefer_ranged_for_large(ranked, item_size, emit)
    dest = _unique_path(folder, item.get("name") or "download")
    cand, actual = _download_verified(ranked, dest, item, emit, cancel, label)
    if item.get("sha256"):
        emit(("print", f"{label}已通过 SHA256 校验（与 GitHub 官方摘要一致）：{actual}"))
    elif actual:
        emit(("print", f"{label}文件 SHA256：{actual}"))
    if cand.get("name"):
        emit(("last_good", cand["name"]))
        _save_ui_config(last_good_channel=cand["name"])
    return {"path": dest, "digest": actual, "item": item, "cand": cand}


def download_items(items: list[dict], out_dir: str, emit, cancel: threading.Event, port: int,
                   subfolder_of=None) -> tuple[list[str], list[str]]:
    """下载一批文件：逐项测速、失败换线、校验大小与官方摘要，最后合并分卷并按 SHA256SUMS 核对。

    subfolder_of(item) 返回相对子目录（批量下载按 仓库/平台 归档时用），为空则直接放在 out_dir。
    分卷组合并后若 SHA256SUMS 对不上（某卷是镜像的错误页 / 旧版本文件），整组作废、
    避开各自的坏线路重新下一次，而不是直接把错误内容交给用户（v2.5.0 增强）。
    返回 (成品路径列表, SHA256 列表)；中途取消抛 DownloadCancelled。
    """
    cfg = _load_ui_config()
    extra = cfg.get("custom_mirrors") or []
    set_speed_limit(float(cfg.get("speed_limit_kbps") or 0))
    if any(not str(item.get("sha256") or "") for item in items):
        emit(("print", "提示：部分文件没有官方 SHA256，本次只能按大小校验；第三方镜像内容请自行确认来源。"))
    records: list[dict] = []
    groups: dict[str, list[dict]] = {}
    for idx, item in enumerate(items, 1):
        if cancel.is_set():
            raise DownloadCancelled()
        label = f"[{idx}/{len(items)}] " if len(items) > 1 else ""
        folder = out_dir
        if subfolder_of is not None:
            sub = subfolder_of(item)
            if sub:
                folder = os.path.join(out_dir, sub)
        record = _fetch_one(item, folder, emit, cancel, port, extra, label)
        records.append(record)
        if item.get("group") and int(item.get("part") or 0) > 0:
            groups.setdefault(str(item["group"]), []).append(record)

    # 分卷：同一组全部下完后按卷号合并，再用仓库里的 SHA256SUMS 核对
    for group, recs in groups.items():
        if len(recs) < 2:
            emit(("print", f"{group} 只下载了 1 个分卷，未合并；需要合并请把同组的其它分卷一起选上。"))
            continue
        recs.sort(key=lambda r: int(r["item"].get("part") or 0))
        original = list(recs)
        sample = recs[0]["item"]
        sums = fetch_sha256sums(str(sample.get("repo") or ""), str(sample.get("ref") or ""), port)
        part_sums = fetch_parts_sha256sums(str(sample.get("repo") or ""), str(sample.get("ref") or ""), port)
        if part_sums:
            files = [(r["path"], str(r["item"].get("name") or os.path.basename(r["path"]))) for r in recs]
            bad_names = part_mismatches(files, part_sums)
            if bad_names:
                emit(("print", f"{group} 逐卷校验发现 {len(bad_names)} 个坏卷：{', '.join(bad_names)}，只重下这些卷…"))
                bad_recs = [r for r in recs
                            if str(r["item"].get("name") or os.path.basename(r["path"])) in bad_names]
                for rec in bad_recs:
                    _drop_file(rec["path"])
                    note_route(str((rec.get("cand") or {}).get("prefix") or ""), False)
                    if rec in records:
                        records.remove(rec)
                try:
                    replacements = [_fetch_one(rec["item"], os.path.dirname(rec["path"]), emit, cancel,
                                               port, extra, f"{group} ",
                                               {str((rec.get("cand") or {}).get("url") or "")} - {""})
                                    for rec in bad_recs]
                except RuntimeError as retry_exc:
                    raise RuntimeError(f"逐卷校验失败（{', '.join(bad_names)}）；"
                                       f"重下坏卷未能开始：{retry_exc}") from retry_exc
                recs = [r for r in recs if r not in bad_recs] + replacements
                recs.sort(key=lambda r: int(r["item"].get("part") or 0))
                original = list(recs)
        for attempt in (0, 1):
            folder = os.path.dirname(recs[0]["path"])
            final = _unique_path(folder, group)
            _merge_volumes([r["path"] for r in recs], final, emit)
            try:
                digest = verify_against_sums(final, sums, emit) or _sha256_of(final)
                break
            except RuntimeError as exc:
                if attempt:
                    raise                  # 换过线路还是不对：多半是上游文件被替换了，如实报错
                # 哪一卷坏了无法从合并结果里判断，只能整组作废，避免拿坏卷重拼出同样的错
                emit(("print", f"{group} 校验未通过：{exc}"))
                emit(("print", f"{group} 已作废这一组分卷，避开各自的线路重新下载整组…"))
                for rec in recs:
                    _drop_file(rec["path"])
                for rec in original:
                    note_route(str((rec.get("cand") or {}).get("prefix") or ""), False)
                    if rec in records:
                        records.remove(rec)
                try:
                    recs = [_fetch_one(rec["item"], os.path.dirname(rec["path"]), emit, cancel, port,
                                       extra, f"{group} ",
                                       {str((rec.get("cand") or {}).get("url") or "")} - {""})
                            for rec in recs]
                except RuntimeError as retry_exc:
                    # 重下压根没开始（避开的线路就是全部线路）：把真正的校验结论带上，别让用户只看到「没有通道」
                    raise RuntimeError(f"{exc}；换线路重下未能开始：{retry_exc}") from exc
        for rec in original:
            if rec in records:
                records.remove(rec)
        records.append({"path": final, "digest": digest, "item": sample})

    saved = [r["path"] for r in records]
    digests = [r["digest"] for r in records]
    _append_history(saved, digests, out_dir)
    return saved, digests


def _unique_path(folder: str, name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip().rstrip(".") or "download"
    base, ext = os.path.splitext(name)
    path = os.path.join(folder, name)
    n = 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({n}){ext}")
        n += 1
    return path



def _config_file() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "GitHubAccelerator", "ui_config.json")


def _history_file() -> str:
    return os.path.join(os.path.dirname(_config_file()), "download_history.json")


def _load_history() -> list[dict]:
    try:
        with open(_history_file(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _append_history(saved: list[str], digests: list[str], out_dir: str) -> None:
    """把本次下载记录到 %APPDATA%\\GitHubAccelerator\\download_history.json（最多保留 50 条）。"""
    if not saved:
        return
    rows = _load_history()
    rows.insert(0, {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "dir": out_dir,
        "files": [{"name": os.path.basename(p), "path": p, "sha256": d}
                  for p, d in zip(saved, digests)],
    })
    try:
        os.makedirs(os.path.dirname(_history_file()), exist_ok=True)
        with open(_history_file(), "w", encoding="utf-8") as fh:
            json.dump(rows[:50], fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _load_ui_config() -> dict:
    """读取上次使用的保存目录/链接（%APPDATA%\\GitHubAccelerator\\ui_config.json）。"""
    try:
        with open(_config_file(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_ui_config(**updates) -> None:
    data = _load_ui_config()
    data.update(updates)
    try:
        path = _config_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        pass

def _fmt_size(n: float) -> str:
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{int(n)} B"


def _collapse_unavailable(rows: list[tuple[str, str, str]],
                          max_unavailable: int = 3) -> tuple[list[tuple[str, str, str]], int]:
    """测速结果里不可用通道太多时只保留前几条，返回 (要显示的行, 折叠掉的数量)。"""
    available = [row for row in rows if "不可用" not in row[2]]
    unavailable = [row for row in rows if "不可用" in row[2]]
    return available + unavailable[:max_unavailable], max(0, len(unavailable) - max_unavailable)


def build_download_panel(parent, port: int):
    """在主界面的「下载加速」选项卡里创建下载面板（不是独立弹窗），返回该面板的 Frame。"""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    owner = parent.winfo_toplevel()
    scale = max(1.0, parent.winfo_fpixels("1i") / 96.0)
    pad = int(10 * scale)
    wrap = int(660 * scale)
    warm_pool_async()                            # 后台预热线路池，第一次下载不用干等
    outer = ttk.Frame(parent, padding=pad)
    outer.columnconfigure(0, weight=1)
    outer.rowconfigure(6, weight=1)             # 通道列表占据剩余高度，按钮栏始终在底部

    ttk.Label(outer, text="粘贴 GitHub 项目或文件链接", font=("Microsoft YaHei UI", 12, "bold")).grid(
        row=0, column=0, sticky="w")
    ttk.Label(outer, wraplength=wrap, justify="left", text=(
        "支持项目主页（自动下默认分支源码 zip）、Releases 页或 /releases/tag/<标签>（下附件）、"
        "release 附件 / archive 压缩包 / raw 文件链接，也可以直接粘贴 owner/repo。"
    )).grid(row=1, column=0, sticky="ew", pady=(2, int(8 * scale)))

    saved_cfg = _load_ui_config()
    url_var = tk.StringVar(value=str(saved_cfg.get("last_url") or ""))
    url_row = ttk.Frame(outer)
    url_row.grid(row=2, column=0, sticky="ew")
    url_row.columnconfigure(0, weight=1)
    url_entry = ttk.Entry(url_row, textvariable=url_var)
    url_entry.grid(row=0, column=0, sticky="ew")

    def paste_url() -> None:
        try:
            text = owner.clipboard_get().strip()
        except tk.TclError:
            status_var.set("剪贴板里没有文本内容，请先复制 GitHub 链接。")
            return
        if not text:
            status_var.set("剪贴板是空的，请先复制 GitHub 链接。")
            return
        url_var.set(text)
        url_entry.icursor("end")
        url_entry.focus_set()

    ttk.Button(url_row, text="粘贴", width=8, command=paste_url).grid(row=0, column=1, padx=(8, 0))
    ttk.Label(outer, wraplength=wrap, justify="left", foreground="#57606a", text=(
        "例如：https://github.com/BUZAI946/python-video-notes-90    或    https://github.com/cli/cli/releases"
    )).grid(row=3, column=0, sticky="ew", pady=(4, int(10 * scale)))

    default_save_dir = str(saved_cfg.get("last_dir") or "") or os.path.join(os.path.expanduser("~"), "Downloads")
    dir_var = tk.StringVar(value=default_save_dir)
    dir_row = ttk.Frame(outer)
    dir_row.grid(row=4, column=0, sticky="ew")
    dir_row.columnconfigure(1, weight=1)
    ttk.Label(dir_row, text="保存到：").grid(row=0, column=0, sticky="w")
    ttk.Entry(dir_row, textvariable=dir_var).grid(row=0, column=1, sticky="ew", padx=(4, 6))

    def browse() -> None:
        chosen = filedialog.askdirectory(parent=owner, initialdir=dir_var.get() or os.path.expanduser("~"),
                                         title="选择保存文件夹")
        if chosen:
            dir_var.set(os.path.normpath(chosen))

    ttk.Button(dir_row, text="浏览…", width=8, command=browse).grid(row=0, column=2)

    def edit_mirrors() -> None:
        top = tk.Toplevel(owner)
        top.title("自定义下载镜像")
        top.transient(owner)
        top.resizable(False, False)
        ttk.Label(top, wraplength=int(460 * scale), justify="left", text=(
            "每行一个加速前缀（会拼在 GitHub 链接前面），例如 https://ghproxy.cc/ 。"
            "只填你信任的公开镜像；保存后下次下载时参与测速。"
        )).pack(anchor="w", padx=12, pady=(12, 4))
        txt = tk.Text(top, width=58, height=8, wrap="none")
        txt.pack(padx=12, pady=4)
        txt.insert("1.0", "\n".join(_load_ui_config().get("custom_mirrors") or []))
        row = ttk.Frame(top)
        row.pack(fill="x", padx=12, pady=(4, 12))

        def save_mirrors() -> None:
            lines = [ln.strip() for ln in txt.get("1.0", "end").splitlines() if ln.strip()]
            _save_ui_config(custom_mirrors=lines)
            top.destroy()
            status_var.set(f"已保存 {len(lines)} 个自定义镜像，下次下载时参与测速。")

        ttk.Button(row, text="保存", command=save_mirrors).pack(side="right")
        ttk.Button(row, text="取消", command=top.destroy).pack(side="right", padx=(0, 8))

    ch_head = ttk.Frame(outer)
    ch_head.grid(row=5, column=0, sticky="ew", pady=(int(10 * scale), 4))
    ttk.Label(ch_head, text="下载通道实测（线路池 + 高校镜像 + 自定义 + 本工具线路，自动挑最快，失败自动换下一条）").pack(side="left")
    btn_pool = ttk.Button(ch_head, text="线路池…", width=9)
    btn_pool.pack(side="right")
    btn_custom = ttk.Button(ch_head, text="自定义镜像…", width=12)
    btn_custom.pack(side="right", padx=(0, 6))

    tree_frame = ttk.Frame(outer)
    tree_frame.grid(row=6, column=0, sticky="nsew")
    tree_frame.columnconfigure(0, weight=1)
    tree_frame.rowconfigure(0, weight=1)
    tree = ttk.Treeview(tree_frame, columns=("channel", "kind", "status"), show="headings", height=5)
    tree.heading("channel", text="通道")
    tree.heading("kind", text="类型")
    tree.heading("status", text="实测速度 / 状态")
    tree.column("channel", width=int(180 * scale), anchor="w", stretch=False)
    tree.column("kind", width=int(90 * scale), anchor="w", stretch=False)
    tree.column("status", width=int(390 * scale), anchor="w", stretch=True)
    tree.grid(row=0, column=0, sticky="nsew")
    tree.tag_configure("ok", foreground="#1a7f37")
    tree.tag_configure("bad", foreground="#8b949e")
    tree.tag_configure("using", foreground="#0969da")
    tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=tree_scroll.set)
    tree_scroll.grid(row=0, column=1, sticky="ns")

    prog_var = tk.DoubleVar(value=0.0)
    ttk.Progressbar(outer, variable=prog_var, maximum=100.0).grid(row=7, column=0, sticky="ew", pady=(int(10 * scale), 4))
    status_var = tk.StringVar(value="粘贴链接后点「开始下载」或按回车。镜像服务器是第三方，仅适合公开下载链接；大文件且服务器支持分段时会自动 2/3/4 段并行。")
    ttk.Label(outer, textvariable=status_var, wraplength=wrap, justify="left").grid(row=8, column=0, sticky="ew")

    buttons = ttk.Frame(outer)
    buttons.grid(row=9, column=0, sticky="ew", pady=(int(10 * scale), 0))
    btn_start = ttk.Button(buttons, text="开始下载")
    btn_batch = ttk.Button(buttons, text="批量下载…")
    btn_history = ttk.Button(buttons, text="下载历史")
    btn_cancel = ttk.Button(buttons, text="暂停下载", state="disabled")
    btn_copy = ttk.Button(buttons, text="复制 SHA256", state="disabled")
    btn_open = ttk.Button(buttons, text="打开文件夹")
    btn_open.pack(side="right")
    btn_copy.pack(side="right", padx=(0, 8))
    btn_cancel.pack(side="right", padx=(0, 8))
    btn_start.pack(side="left")
    btn_batch.pack(side="left", padx=(8, 0))
    btn_history.pack(side="left", padx=(8, 0))

    speed_row = ttk.Frame(outer)
    speed_row.grid(row=10, column=0, sticky="w", pady=(int(8 * scale), 0))
    ttk.Label(speed_row, text="下载限速：").pack(side="left")
    speed_options = {"不限速": 0, "512 KB/s": 512, "1 MB/s": 1024,
                     "2 MB/s": 2048, "5 MB/s": 5120, "10 MB/s": 10240}
    saved_kbps = int(saved_cfg.get("speed_limit_kbps") or 0)
    speed_var = tk.StringVar(value=next((k for k, v in speed_options.items() if v == saved_kbps), "不限速"))
    ttk.Combobox(speed_row, textvariable=speed_var, values=tuple(speed_options),
                 state="readonly", width=12).pack(side="left")

    ui_queue: "queue.Queue[tuple]" = queue.Queue()
    state = {"cancel": None, "running": False, "paused": False, "saved": [], "folder": dir_var.get(),
             "t0": time.perf_counter(), "channel": "", "digests": [], "bad_rows": 0,
             "last_good": str(saved_cfg.get("last_good_channel") or "")}
    tree_map: "dict[str, str]" = {}

    def _row_tags(text: str) -> tuple:
        if "不可用" in text or "中断" in text:
            return ("bad",)
        if "正在使用" in text:
            return ("using",)
        return ("ok",)

    def _set_channel_row(name: str, ch_kind: str, text: str, star: bool = False) -> None:
        shown = ("★ " if star else "") + name
        if name in tree_map:
            tree.item(tree_map[name], values=(shown, ch_kind, text), tags=_row_tags(text))
        else:
            tree_map[name] = tree.insert("", "end", values=(shown, ch_kind, text), tags=_row_tags(text))

    def handle(msg: tuple) -> None:
        kind = msg[0]
        if kind == "print":
            status_var.set(msg[1])
        elif kind == "mirror_clear":
            tree_map.clear()
            state["bad_rows"] = 0
            for iid in tree.get_children():
                tree.delete(iid)
        elif kind == "mirror_row":
            if "不可用" in msg[3]:                  # 测速失败不逐条刷屏，结束后只展示前 3 条
                state["bad_rows"] = int(state.get("bad_rows") or 0) + 1
            else:
                _set_channel_row(msg[1], msg[2], msg[3], star=(msg[1] == state.get("last_good")))
        elif kind == "mirror_reorder":
            tree_map.clear()
            for iid in tree.get_children():
                tree.delete(iid)
            visible, hidden = _collapse_unavailable(list(msg[1]), 3)
            for name, ch_kind, text in visible:
                _set_channel_row(name, ch_kind, text, star=(name == state.get("last_good")))
            if hidden:
                tree.insert("", "end", values=(f"其余 {hidden} 条线路不可用", "—", "已折叠，避免刷屏"),
                            tags=("bad",))
        elif kind == "using":
            name = msg[1]
            state["channel"] = name
            if name in tree_map:
                k = tree.set(tree_map[name], "kind")
                shown = ("★ " if name == state.get("last_good") else "") + name
                tree.item(tree_map[name], values=(shown, k, "▶ 正在使用"), tags=("using",))
        elif kind == "last_good":
            state["last_good"] = msg[1]
        elif kind == "file_start":
            state["t0"] = time.perf_counter()
        elif kind == "progress":
            done, total = msg[1], msg[2]
            elapsed = max(time.perf_counter() - state["t0"], 0.001)
            speed = done / elapsed / 1024
            ch = state.get("channel") or ""
            prefix = f"[{ch}] " if ch else ""
            if total > 0:
                pct = min(100.0, done * 100.0 / total)
                prog_var.set(pct)
                eta = ""
                if speed > 0 and done < total:
                    remain = (total - done) / 1024 / speed
                    eta = (f"，剩余约 {int(remain // 60)}分{int(remain % 60):02d}秒"
                           if remain >= 60 else f"，剩余约 {int(remain)}秒")
                status_var.set(
                    f"{prefix}正在下载：{_fmt_size(done)} / {_fmt_size(total)}（{pct:.0f}%），"
                    f"平均 {speed:.1f} KB/s{eta}")
            else:
                status_var.set(
                    f"{prefix}正在下载：已收到 {_fmt_size(done)}，平均 {speed:.1f} KB/s")
        elif kind == "done":
            state["running"] = False
            state["paused"] = False
            state["saved"] = msg[1]
            state["digests"] = list(msg[2]) if len(msg) > 2 else []
            prog_var.set(100.0)
            btn_start.configure(state="normal", text="开始下载")
            btn_cancel.configure(state="disabled")
            btn_open.configure(state="normal")
            btn_copy.configure(state="normal" if any(state["digests"]) else "disabled")
            text = "下载完成：\n" + "\n".join(msg[1])
            digests = state["digests"]
            rows = [f"{os.path.basename(p)}  {d}" for p, d in zip(msg[1], digests) if d]
            if rows:                                    # 把 SHA256 摆到明面上，方便和官方摘要核对
                text += "\n\nSHA256（点「复制 SHA256」可一键复制）：\n" + "\n".join(rows)
            status_var.set(text)
        elif kind == "cancelled":
            state["running"] = False
            state["paused"] = True
            btn_start.configure(state="normal", text="继续下载")
            btn_cancel.configure(state="disabled")
            status_var.set("已暂停下载（已下载部分已保留，点「继续下载」从断点继续）。")
        elif kind == "error":
            state["running"] = False
            state["paused"] = False
            btn_start.configure(state="normal", text="开始下载")
            btn_cancel.configure(state="disabled")
            status_var.set("下载失败：" + msg[1])

    def poll() -> None:
        try:
            while True:
                msg = ui_queue.get_nowait()
                try:
                    handle(msg)
                except Exception as exc:  # noqa: BLE001  单条消息处理失败绝不能拖垮整个轮询循环
                    status_var.set(f"界面更新出错：{type(exc).__name__}: {exc}")
        except queue.Empty:
            pass
        finally:                                        # 无论发生什么都要继续排下一次轮询
            try:
                if outer.winfo_exists():
                    owner.after(100, poll)
            except Exception:  # noqa: BLE001
                pass

    def start() -> None:
        if state["running"]:
            return
        text = url_var.get().strip()
        if not text:
            messagebox.showwarning("GitHub 下载加速", "请先粘贴 GitHub 项目或文件链接。", parent=owner)
            return
        out_dir = dir_var.get().strip() or os.path.join(os.path.expanduser("~"), "Downloads")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("GitHub 下载加速", f"保存目录不可用：{exc}", parent=owner)
            return
        _save_ui_config(last_dir=out_dir, last_url=text,
                        speed_limit_kbps=int(speed_options.get(speed_var.get(), 0)))
        set_speed_limit(float(speed_options.get(speed_var.get(), 0)))
        state.update(running=True, paused=False, saved=[], digests=[], folder=out_dir,
                     t0=time.perf_counter())
        cancel = threading.Event()
        state["cancel"] = cancel
        btn_start.configure(state="disabled", text="开始下载")
        btn_cancel.configure(state="normal")
        btn_copy.configure(state="disabled")
        prog_var.set(0.0)
        for iid in tree.get_children():
            tree.delete(iid)
        emit = ui_queue.put

        def work() -> None:
            try:
                emit(("print", "正在解析链接…"))
                emit(("print", f"{pool_summary()}；正在解析链接…"))
                token = str(_load_ui_config().get("github_token") or "")
                items = resolve_input(text, port, token)
                if not items:
                    raise ValueError("无法识别这个链接")
                emit(("print", f"共 {len(items)} 个文件，开始逐个测速下载…"))
                saved, digests = download_items(items, out_dir, emit, cancel, port)
                emit(("done", saved, digests))
            except DownloadCancelled:
                emit(("cancelled",))
            except Exception as exc:  # noqa: BLE001
                emit(("error", str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def cancel_download() -> None:
        if state["cancel"] is not None:
            state["cancel"].set()
            btn_cancel.configure(state="disabled")
            status_var.set("正在暂停…")

    def show_history() -> None:
        """显示最近 20 次下载记录（时间、目录、文件名、SHA256 摘要）。"""
        rows = _load_history()
        if not rows:
            messagebox.showinfo("下载历史", "还没有下载记录。", parent=owner)
            return
        lines = []
        for row in rows[:20]:
            lines.append(f"{row.get('time') or ''}  {row.get('dir') or ''}")
            for entry in row.get("files") or []:
                digest = str(entry.get("sha256") or "")
                lines.append(f"    {entry.get('name') or ''}  {digest[:16]}")
        messagebox.showinfo("下载历史", "\n".join(lines), parent=owner)

    btn_history.configure(command=show_history)

    def copy_digests() -> None:
        """一键复制本次下载文件的 SHA256（文件名 + 摘要），方便粘到发布说明或核对页面里。"""
        saved = state.get("saved") or []
        digests = state.get("digests") or []
        lines = [f"{os.path.basename(p)}  {d}" for p, d in zip(saved, digests) if d]
        if not lines:
            status_var.set("还没有可复制的 SHA256：下载完成后会自动计算。")
            return
        try:
            owner.clipboard_clear()
            owner.clipboard_append("\n".join(lines))
            owner.update_idletasks()
        except tk.TclError as exc:
            status_var.set(f"复制失败：{exc}")
            return
        status_var.set(f"已复制 {len(lines)} 条 SHA256 到剪贴板。")

    def open_pool() -> None:
        """线路池面板：看每条线路的历史成功率与实测速度，并可固定其中一条。

        固定后下载时只实测这一条（连上了直接用，省掉整轮测速）；它不可用会自动回落自动择优。
        这里显示的数字来自历次下载的累计统计（routes.stats.json），不是临时编的。
        """
        top = tk.Toplevel(owner)
        top.title("下载线路池")
        top.transient(owner)
        top.geometry(f"{int(640 * scale)}x{int(470 * scale)}")
        wrap3 = int(600 * scale)
        frame = ttk.Frame(top, padding=int(10 * scale))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        ttk.Label(frame, wraplength=wrap3, justify="left", text=(
            "线路来自远端线路池 / 本地缓存 / 内置表 / exe 同目录 routes.txt。「成功率」「平均速度」是历次"
            "下载实测的累计值；「连挂」表示连续失败次数（≥2 会沉底，但其它线路都不行时仍会兜底）。"
        )).grid(row=0, column=0, sticky="ew")

        lock_var = tk.StringVar()
        ttk.Label(frame, textvariable=lock_var, foreground="#57606a").grid(row=1, column=0, sticky="w", pady=(2, 0))

        cols3 = ("name", "rate", "avg", "streak")
        tree_wrap = ttk.Frame(frame)
        tree_wrap.grid(row=2, column=0, sticky="nsew", pady=(6, 6))
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)
        tree3 = ttk.Treeview(tree_wrap, columns=cols3, show="headings", height=12)
        for col, text, width in (("name", "线路", 240), ("rate", "成功率", 130),
                                 ("avg", "平均速度", 110), ("streak", "连挂", 60)):
            tree3.heading(col, text=text)
            tree3.column(col, width=int(width * scale), anchor="w", stretch=(col == "name"))
        tree3.grid(row=0, column=0, sticky="nsew")
        scroll3 = ttk.Scrollbar(tree_wrap, orient="vertical", command=tree3.yview)
        tree3.configure(yscrollcommand=scroll3.set)
        scroll3.grid(row=0, column=1, sticky="ns")

        prefix_by_iid: "dict[str, str]" = {}

        def show_lock() -> None:
            prefix = str(_load_ui_config().get("lock_prefix") or "")
            if not prefix:
                lock_var.set("当前：自动择优（不固定线路）")
                return
            name = next((n for n, p in all_routes() if p == prefix), prefix)
            lock_var.set(f"当前已固定：{name}（{prefix}）")

        def fill() -> None:
            tree3.delete(*tree3.get_children())
            prefix_by_iid.clear()
            current = str(_load_ui_config().get("lock_prefix") or "")
            rows = []
            for name, prefix in all_routes():
                hist = route_health(prefix)
                rows.append((name, prefix, hist))
            rows.sort(key=lambda r: (-r[2]["score"], r[0]))
            for name, prefix, hist in rows:
                total = hist["ok"] + hist["fail"]
                rate = f"{hist['rate'] * 100:.0f}%（{hist['ok']}/{total}）" if total else "暂无记录"
                speed = f"{hist['avg']:.1f} KB/s" if hist["avg"] else "-"
                iid = tree3.insert("", "end", values=(name or prefix, rate, speed, hist["streak"]))
                prefix_by_iid[iid] = prefix
                if prefix == current:
                    tree3.selection_set(iid)
                    tree3.see(iid)
            show_lock()

        def pin() -> None:
            sel = tree3.selection()
            if not sel:
                status_var.set("先在列表里选中一条线路，再点「固定选中线路」。")
                return
            prefix = prefix_by_iid.get(sel[0], "")
            _save_ui_config(lock_prefix=prefix)
            name = tree3.set(sel[0], "name")
            status_var.set(f"已固定线路 {name}；下次下载只实测这一条（不可用时自动回到自动择优）。")
            show_lock()

        def unpin() -> None:
            _save_ui_config(lock_prefix="")
            status_var.set("已取消固定，恢复自动择优。")
            show_lock()

        actions3 = ttk.Frame(frame)
        actions3.grid(row=3, column=0, sticky="ew")
        ttk.Button(actions3, text="关闭", command=top.destroy).pack(side="right")
        ttk.Button(actions3, text="刷新", width=7, command=fill).pack(side="right", padx=(0, 8))
        ttk.Button(actions3, text="取消固定", width=10, command=unpin).pack(side="right", padx=(0, 8))
        ttk.Button(actions3, text="固定选中线路", width=14, command=pin).pack(side="left")
        fill()

    def open_batch() -> None:
        """批量下载：一行一个仓库，扫描各仓库 Release，勾选后下载并按 仓库/平台 自动归档。"""
        if state.get("running"):
            messagebox.showinfo("批量下载", "当前有下载在进行，请等它结束或先取消。", parent=owner)
            return
        top = tk.Toplevel(owner)
        top.title("批量下载 Release（多仓库 · 自动按平台归档）")
        top.transient(owner)
        top.geometry(f"{int(800 * scale)}x{int(620 * scale)}")
        wrap2 = int(740 * scale)
        frame = ttk.Frame(top, padding=int(10 * scale))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(5, weight=1)

        ttk.Label(frame, text="一行一个仓库（owner/repo，也可以直接贴仓库主页链接）",
                  font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="w")
        repos = tk.Text(frame, height=4, wrap="none")
        repos.grid(row=1, column=0, sticky="ew", pady=(4, 6))
        repos.insert("1.0", str(_load_ui_config().get("batch_repos") or ""))

        opts = ttk.Frame(frame)
        opts.grid(row=2, column=0, sticky="ew")
        latest_var = tk.BooleanVar(value=True)
        pre_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="只取最新版", variable=latest_var).pack(side="left")
        ttk.Checkbutton(opts, text="包含 Pre-release", variable=pre_var).pack(side="left", padx=(12, 0))
        ttk.Label(opts, text="Token（可选）：").pack(side="left", padx=(12, 0))
        token_var = tk.StringVar(value=str(_load_ui_config().get("github_token") or ""))
        ttk.Entry(opts, textvariable=token_var, width=24, show="•").pack(side="left")
        ttk.Label(frame, wraplength=wrap2, justify="left", foreground="#57606a", text=(
            "不填 Token 时 GitHub API 每小时只允许 60 次请求，仓库填多了会报 403（稍等或填只读 Token）。"
            "只勾选最新版时每个仓库只占 1 次请求。"
        )).grid(row=3, column=0, sticky="ew", pady=(2, 6))

        tool = ttk.Frame(frame)
        tool.grid(row=4, column=0, sticky="ew", pady=(0, 4))
        btn_scan = ttk.Button(tool, text="扫描 Release")
        btn_scan.pack(side="left")
        btn_all = ttk.Button(tool, text="全选", width=6)
        btn_all.pack(side="left", padx=(8, 0))
        btn_none = ttk.Button(tool, text="全不选", width=7)
        btn_none.pack(side="left", padx=(6, 0))
        only_new_var = tk.BooleanVar(value=False)
        group_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(tool, text="只看未下载", variable=only_new_var).pack(side="left", padx=(12, 0))
        ttk.Checkbutton(tool, text="按版本分组", variable=group_var).pack(side="left", padx=(6, 0))
        ttk.Label(tool, text="（点「选」列可切换单个文件）", foreground="#57606a").pack(side="left", padx=(8, 0))

        tree_frame2 = ttk.Frame(frame)
        tree_frame2.grid(row=5, column=0, sticky="nsew")
        tree_frame2.columnconfigure(0, weight=1)
        tree_frame2.rowconfigure(0, weight=1)
        cols = ("sel", "repo", "tag", "file", "platform", "size")
        tree2 = ttk.Treeview(tree_frame2, columns=cols, show="headings", height=10)
        for col, text, width in (("sel", "选", 40), ("repo", "仓库", 160), ("tag", "版本", 110),
                                 ("file", "文件", 260), ("platform", "平台", 80), ("size", "大小", 80)):
            tree2.heading(col, text=text)
            tree2.column(col, width=int(width * scale), anchor="w",
                         stretch=(col == "file"))
        tree2.grid(row=0, column=0, sticky="nsew")
        scroll2 = ttk.Scrollbar(tree_frame2, orient="vertical", command=tree2.yview)
        tree2.configure(yscrollcommand=scroll2.set)
        scroll2.grid(row=0, column=1, sticky="ns")
        tree2.tag_configure("group", background="#eef1f4")     # 版本分组的标题行，不可勾选

        bprog = tk.DoubleVar(value=0.0)
        ttk.Progressbar(frame, variable=bprog, maximum=100.0).grid(row=6, column=0, sticky="ew", pady=(6, 4))
        status2 = tk.StringVar(value="填入仓库后点「扫描 Release」。")
        ttk.Label(frame, textvariable=status2, wraplength=wrap2, justify="left").grid(row=7, column=0, sticky="ew")

        actions = ttk.Frame(frame)
        actions.grid(row=8, column=0, sticky="ew", pady=(8, 0))
        start2 = ttk.Button(actions, text="开始下载")
        cancel2_btn = ttk.Button(actions, text="取消", state="disabled")
        close2 = ttk.Button(actions, text="关闭")
        close2.pack(side="right")
        cancel2_btn.pack(side="right", padx=(0, 8))
        start2.pack(side="left")

        bq: "queue.Queue[tuple]" = queue.Queue()
        items_by_iid: "dict[str, dict]" = {}
        all_rows: list[dict] = []                    # 扫描到的全部文件（筛选/分组都基于它重绘）
        bstate = {"cancel": None, "running": False}

        def toggle_row(event) -> None:
            if tree2.identify_column(event.x) != "#1":
                return
            iid = tree2.identify_row(event.y)
            if not iid or iid not in items_by_iid:    # 分组标题行不可勾选
                return
            tree2.set(iid, "sel", "☐" if tree2.set(iid, "sel") == "☑" else "☑")

        tree2.bind("<Button-1>", toggle_row)

        def existing_names() -> set[str]:
            """保存目录下已有的文件名集合（递归、带数量上限）：用来实现「只看未下载」。"""
            root_dir = dir_var.get().strip() or os.path.join(os.path.expanduser("~"), "Downloads")
            names: set[str] = set()
            try:
                for base, _dirs, files in os.walk(root_dir):
                    if base.count(os.sep) - os.path.abspath(root_dir).count(os.sep) >= 4:
                        _dirs[:] = []                # 只往下看 4 层：批量下载的归档目录不会更深
                    names.update(files)
                    if len(names) > 50000:
                        break
            except OSError:
                pass
            return names

        def _group_key(item: dict) -> str:
            return f"{item.get('repo') or ''} · {item.get('tag') or item.get('ref') or ''}"
        def render() -> None:
            """按「只看未下载 / 按版本分组」重绘列表；已经勾选的文件保持勾选。"""
            checked = {iid for iid in items_by_iid if tree2.exists(iid) and tree2.set(iid, "sel") == "☑"}
            only_new, grouped = bool(only_new_var.get()), bool(group_var.get())
            tree2.delete(*tree2.get_children())
            items_by_iid.clear()
            existing = existing_names() if only_new else set()
            rows = [r for r in all_rows if not only_new or str(r.get("name") or "") not in existing]
            rows.sort(key=lambda r: (str(r.get("repo") or ""),
                                     str(r.get("tag") or r.get("ref") or ""),
                                     str(r.get("name") or "")))
            last_group = None
            for item in rows:
                if grouped:
                    key = _group_key(item)
                    if key != last_group:
                        last_group = key
                        total = sum(1 for r in rows if _group_key(r) == key)
                        tree2.insert("", "end", tags=("group",), values=(
                            "", "", "", f"▸ {key}（{total} 个文件）", "", ""))
                iid = tree2.insert("", "end", values=(
                    "☐", item.get("repo") or "", item.get("tag") or item.get("ref") or "",
                    item.get("name") or "", classify_asset(item.get("name") or ""),
                    _fmt_size(int(item.get("size") or 0)) if item.get("size") else "-"))
                items_by_iid[iid] = item
            status2.set(f"共 {len(all_rows)} 个文件，当前显示 {len(rows)} 个"
                        + ("（已隐藏本地已有的文件）" if only_new else "")
                        + "。点「选」列或「全选」勾选要下的。")

        def set_all(state_text: str) -> None:
            for iid in items_by_iid:
                tree2.set(iid, "sel", state_text)

        def bhandle(msg: tuple) -> None:
            kind = msg[0]
            if kind == "print":
                status2.set(msg[1])
            elif kind == "rows":
                all_rows.extend(msg[1])
                render()
                btn_scan.configure(state="normal")
            elif kind == "using":
                status2.set(f"下载通道：{msg[1]}")
            elif kind == "file_start":
                bprog.set(0.0)
            elif kind == "progress":
                done, total = msg[1], msg[2]
                bprog.set(min(100.0, done * 100.0 / total) if total else 0.0)
                status2.set("正在下载：" + _fmt_size(done) + (f" / {_fmt_size(total)}" if total else ""))
            elif kind == "done":
                bstate["running"] = False
                start2.configure(state="normal")
                cancel2_btn.configure(state="disabled")
                bprog.set(100.0)
                status2.set("批量下载完成：\n" + "\n".join(msg[1]))
            elif kind == "cancelled":
                bstate["running"] = False
                start2.configure(state="normal")
                cancel2_btn.configure(state="disabled")
                status2.set("已取消（已下载的部分保留，可再次下载续传）。")
            elif kind == "error":
                bstate["running"] = False
                start2.configure(state="normal")
                cancel2_btn.configure(state="disabled")
                status2.set("批量下载失败：" + str(msg[1]))

        def bpoll() -> None:
            # 注意：queue.Empty 必须单独捕获。以前它被下面的 except Exception 一起吃掉，
            # 于是队列一空就变成「报错→再取→再报错」的死循环，把界面线程卡死。
            while True:
                try:
                    msg = bq.get_nowait()
                except queue.Empty:
                    break
                try:
                    bhandle(msg)
                except Exception as exc:  # noqa: BLE001  单条消息出错不能拖垮轮询
                    status2.set(f"界面更新出错：{type(exc).__name__}: {exc}")
            try:
                if top.winfo_exists():
                    top.after(100, bpoll)
            except Exception:  # noqa: BLE001
                pass

        def scan() -> None:
            lines = [ln.strip() for ln in repos.get("1.0", "end").splitlines()
                     if ln.strip() and not ln.strip().startswith("#")]
            pairs = []
            for line in lines:
                match = re.match(r"^(?:https?://(?:www\.)?github\.com/)?([\w.-]+)/([\w.-]+)", line)
                if match:
                    pairs.append((match.group(1), match.group(2).removesuffix(".git")))
            if not pairs:
                status2.set("请先填写仓库，格式 owner/repo，一行一个。")
                return
            token = token_var.get().strip()
            _save_ui_config(batch_repos="\n".join(lines), github_token=token)
            tree2.delete(*tree2.get_children())
            items_by_iid.clear()
            all_rows.clear()
            btn_scan.configure(state="disabled")
            status2.set(f"正在扫描 {len(pairs)} 个仓库的 Release…")
            only_latest, include_pre = bool(latest_var.get()), bool(pre_var.get())

            def work() -> None:
                found: list[dict] = []
                for owner, repo in pairs:
                    try:
                        if only_latest:
                            found.extend(_release_items(owner, repo, None, port, token))
                        else:
                            found.extend(_all_release_items(owner, repo, port, token, include_pre))
                    except Exception as exc:  # noqa: BLE001
                        bq.put(("print", f"{owner}/{repo} 扫描失败：{exc}"))
                    bq.put(("print", f"已扫描 {owner}/{repo}，累计 {len(found)} 个文件…"))
                bq.put(("rows", found))

            threading.Thread(target=work, daemon=True).start()

        def start_batch() -> None:
            chosen = [item for iid, item in items_by_iid.items()
                      if tree2.exists(iid) and tree2.set(iid, "sel") == "☑"]
            if not chosen:
                status2.set("还没有勾选文件。点「选」列或「全选」。")
                return
            out_dir = dir_var.get().strip() or os.path.join(os.path.expanduser("~"), "Downloads")
            try:
                os.makedirs(out_dir, exist_ok=True)
            except OSError as exc:
                status2.set(f"保存目录不可用：{exc}")
                return
            _save_ui_config(github_token=token_var.get().strip(),
                            batch_repos=repos.get("1.0", "end").strip())
            cancel2 = threading.Event()
            bstate.update(cancel=cancel2, running=True)
            start2.configure(state="disabled")
            cancel2_btn.configure(state="normal")
            bprog.set(0.0)
            status2.set(f"开始下载 {len(chosen)} 个文件，按「仓库/平台」归档到 {out_dir} …")

            def folder_of(item: dict) -> str:
                repo_name = str(item.get("repo") or "unknown").replace("/", "-")
                return os.path.join(repo_name, classify_asset(item.get("name") or ""))

            def work() -> None:
                try:
                    saved, _digests = download_items(chosen, out_dir, bq.put, cancel2, port,
                                                     subfolder_of=folder_of)
                    bq.put(("done", saved))
                except DownloadCancelled:
                    bq.put(("cancelled",))
                except Exception as exc:  # noqa: BLE001
                    bq.put(("error", str(exc)))

            threading.Thread(target=work, daemon=True).start()

        def cancel_batch() -> None:
            if bstate.get("cancel") is not None:
                bstate["cancel"].set()
                cancel2_btn.configure(state="disabled")
                status2.set("正在取消…")

        btn_scan.configure(command=scan)
        btn_all.configure(command=lambda: set_all("☑"))
        btn_none.configure(command=lambda: set_all("☐"))
        only_new_var.trace_add("write", lambda *_a: render())
        group_var.trace_add("write", lambda *_a: render())
        start2.configure(command=start_batch)
        cancel2_btn.configure(command=cancel_batch)
        close2.configure(command=top.destroy)
        top.after(100, bpoll)

    def open_folder() -> None:
        """打开保存包的地址：下载过文件就在资源管理器里定位到刚下载的包，否则打开「保存到」的文件夹。"""
        saved = state.get("saved") or []
        target = next((p for p in reversed(saved) if os.path.exists(p)), "")
        if target:
            try:
                subprocess.Popen(f'explorer /select,"{os.path.normpath(target)}"')
                return
            except Exception:  # noqa: BLE001
                pass
        folder = os.path.abspath(os.path.expanduser(dir_var.get().strip() or state["folder"] or os.path.expanduser("~")))
        try:
            os.makedirs(folder, exist_ok=True)
            os.startfile(folder)  # noqa: S606
        except Exception as exc:  # noqa: BLE001
            status_var.set(f"打开文件夹失败：{exc}")

    def cancel_active() -> None:
        if state["cancel"] is not None:
            state["cancel"].set()

    outer.is_busy = lambda: bool(state["running"])          # type: ignore[attr-defined]
    outer.cancel_active = cancel_active                     # type: ignore[attr-defined]
    btn_start.configure(command=start)
    btn_batch.configure(command=open_batch)
    btn_cancel.configure(command=cancel_download)
    btn_open.configure(command=open_folder)
    btn_copy.configure(command=copy_digests)
    btn_custom.configure(command=edit_mirrors)
    btn_pool.configure(command=open_pool)
    url_entry.bind("<Return>", lambda _event: start())
    owner.after(100, poll)
    url_entry.focus_set()
    return outer
