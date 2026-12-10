# -*- coding: utf-8 -*-
"""官方热榜剧单：从各剧场官网热榜/推荐位抓剧名，供找剧口径加权。

- 主源：FlickReels 官网（首页推荐 + Hot Picks 专页），实测稳定可达。
- 其余剧场官网多数有反爬（403/502），作为尽力源：能抓就用，抓不到跳过。
- 抓取结果带缓存：上游全失败时沿用上次热榜，绝不阻塞找剧主流程。
- 命中官方热榜的剧在 scout 里 +2 分并标「🔥官方热榜」。
"""
from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.error
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 热榜来源：URL -> 展示名。FlickReels 两个入口都抓，合并去重。
SOURCES = [
    ("FlickReels", "https://www.flickreels.net/"),
    ("FlickReels·热榜", "https://www.flickreels.net/more/hot-picks/9236"),
]

CACHE_FILE = os.path.join(
    os.environ.get("APPDATA") or os.path.expanduser("~"), "BeidouReco", "hotlist_cache.json")


def _get(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _extract_names(page: str) -> list:
    """从页面 img alt / title 属性里抽剧名（过滤 logo/图标/空串）。"""
    names = []
    for alt in re.findall(r'alt=["\']([^"\']{6,90})["\']', page, re.I):
        s = html.unescape(alt).strip()
        if not s:
            continue
        low = s.lower()
        if any(x in low for x in ("logo", "icon", "language", "flickreels", "banner",
                                  "poster", "cover", "thumbnail")):
            continue
        # 剧名一般含空格或是较像标题的短语；纯中文/日文标题也可能，保留
        names.append(s)
    # 去重保序
    return list(dict.fromkeys(names))


def _load_cache() -> dict:
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cache(data: dict):
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def fetch_hotlist(tries: int = 2, log=print) -> dict:
    """抓官方热榜，返回 {names:[...], by_source:{src:[...]}, generated, degraded, errors}。

    上游全失败时沿用缓存并标记 degraded=True；连缓存也没有则返回空 names。
    """
    by_source, errs = {}, []
    for src, url in SOURCES:
        for i in range(max(1, tries)):
            try:
                page = _get(url)
                names = _extract_names(page)
                if names:
                    by_source[src] = names
                    log("热榜 %s 抓到 %d 部" % (src, len(names)))
                    break
                errs.append("%s 无剧名" % src)
                break
            except Exception as e:
                errs.append("%s: %s" % (src, str(e)[:70]))
                if i < tries - 1:
                    time.sleep(1 + i)
    names = list(dict.fromkeys(n for v in by_source.values() for n in v))
    out = {
        "names": names, "by_source": by_source,
        "generated": time.strftime("%Y-%m-%d %H:%M"),
        "degraded": False, "errors": errs,
    }
    if names:
        _save_cache(out)
    else:
        old = _load_cache()
        if old.get("names"):
            out = {**old, "degraded": True,
                   "errors": errs + ["全部热榜源失败，沿用缓存 %s" % old.get("generated", "")]}
            log("热榜全部失败，沿用缓存 %d 部" % len(old["names"]))
    return out


def hot_keys(hotlist: dict) -> set:
    """把热榜剧名转成 n3 归一化 key 集合，供 scout 命中判断。"""
    from . import genre as G
    return set(G.n3(n) for n in (hotlist or {}).get("names") or [] if G.n3(n))
