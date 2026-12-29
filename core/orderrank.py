# -*- coding: utf-8 -*-
"""「近15日/7日全剧场条均订单榜」数据源（v2.1.0）。

- 地址：https://yc-table-1-daily-2026.ys7v7whfp2.chatgpt.site/
  页面含两表：表1「全剧场近14日上架」、表2「全剧场近5日上架」，
  字段含「近3天发布/历史发布/近3天订单/近3天金额/近3天条均金额/历史条均金额」。
- 网络分流（请求级，不改 Windows 系统代理开关）：
  订单榜走 VPN 代理（本机 v2rayN/xray 10808，直连该站返回 Cloudflare 403）；
  其它榜单（二组/三组看板、上新监控、官方热榜）强制直连（ProxyHandler({})）。
- 失败不阻塞主流程：沿用 %APPDATA%/BeidouReco/orderrank_cache.json 并标 degraded。
"""
from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.request

ORDER_RANK_URL = "https://yc-table-1-daily-2026.ys7v7whfp2.chatgpt.site/"
DEFAULT_VPN_PROXY = "http://127.0.0.1:10808"
CACHE_FILE = os.path.join(
    os.environ.get("APPDATA") or os.path.expanduser("~"), "BeidouReco",
    "orderrank_cache.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def vpn_proxy() -> str:
    """读取本机 VPN 代理地址：优先环境变量 BEIDOU_VPN_PROXY，其次 Windows ProxyServer，最后 10808。

    只读 ProxyServer 字段，不依赖 ProxyEnable 开关——实现「请求级开启 VPN」，
    无需改动 Windows 系统代理设置或其他应用的联网方式。
    """
    env = (os.environ.get("BEIDOU_VPN_PROXY") or "").strip()
    if env:
        return env if "://" in env else "http://" + env
    try:
        import winreg
        k = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        try:
            srv, _ = winreg.QueryValueEx(k, "ProxyServer")
        finally:
            winreg.CloseKey(k)
        srv = (srv or "").strip()
        if srv:
            return srv if "://" in srv else "http://" + srv
    except Exception:
        pass
    return DEFAULT_VPN_PROXY


def vpn_opener():
    """仅订单榜使用：显式经 VPN 代理出网。"""
    p = vpn_proxy()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": p, "https": p}))


def direct_opener():
    """其它榜单使用：强制直连，忽略环境变量与系统代理。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _num(s: str, kind: str = "int"):
    s = re.sub(r"[^\d.\-]", "", html.unescape(s or ""))
    if not s or s in ("-", ".", "-"):
        return 0
    try:
        return float(s) if kind == "float" else int(float(s))
    except Exception:
        return 0


def _cells(tr: str) -> list:
    return [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S)]


def parse_html(page: str) -> dict:
    """解析订单榜页面，返回 {generated, tables, rows, by_name, note}。"""
    sections = re.findall(r"<section[^>]*>(.*?)</section>", page, re.S)
    if not sections:
        sections = [page]
    tables, rows = {}, []
    generated, note = "", ""
    for sec in sections:
        h2 = re.search(r"<h2[^>]*>(.*?)</h2>", sec, re.S)
        title = html.unescape(re.sub(r"<[^>]+>", "", h2.group(1))).strip() if h2 else "订单榜"
        p = re.search(r"<p[^>]*>(.*?)</p>", sec, re.S)
        desc = html.unescape(re.sub(r"<[^>]+>", "", p.group(1))).strip() if p else ""
        m = re.search(r"查询时间：([0-9\-: ]+)", desc)
        if m and not generated:
            generated = m.group(1).strip()
        if "共同口径" in desc:
            note = desc
        for tb in re.findall(r"<table[^>]*>(.*?)</table>", sec, re.S):
            trs = re.findall(r"<tr[^>]*>(.*?)</tr>", tb, re.S)
            if not trs:
                continue
            head = _cells(trs[0])
            idx = {h: i for i, h in enumerate(head)}
            parsed = []
            for tr in trs[1:]:
                c = _cells(tr)
                if len(c) < len(head) or not c[0].isdigit():
                    continue
                def gv(label, kind="str"):
                    i = idx.get(label)
                    if i is None or i >= len(c):
                        return "" if kind == "str" else _num("", kind)
                    return _num(c[i], kind) if kind != "str" else c[i]
                parsed.append({
                    "rank": gv("排名", "int"),
                    "name": gv("剧名"),
                    "theater": gv("剧场"),
                    "pub": gv("上架日期"),
                    "posts3": gv("近3天发布", "int"),
                    "posts_hist": gv("历史发布", "int"),
                    "orders3": gv("近3天订单", "int"),
                    "amount3": gv("近3天金额", "float"),
                    "avg3": gv("近3天条均金额", "float"),
                    "avg_hist": gv("历史条均金额", "float"),
                    "table": title,
                })
            if parsed:
                tables[title] = {"desc": desc, "rows": parsed}
                rows.extend(parsed)
    # 按剧名归一去重：两表同剧保留近3天表现更好的一行，保留来源列表
    from . import genre as G
    by_name = {}
    for r in rows:
        k = G.n3(r["name"])
        if not k:
            continue
        old = by_name.get(k)
        if old is None or (r["orders3"], r["avg3"]) > (old["orders3"], old["avg3"]):
            if old and r["table"] not in old["tables"]:
                r["tables"] = list(dict.fromkeys(old["tables"] + [r["table"]]))
            by_name[k] = {**r, "tables": list(dict.fromkeys(
                (old["tables"] if old else []) + [r["table"]]))}
    return {"generated": generated, "note": note, "tables": tables,
            "rows": rows, "by_name": by_name}


def _load_cache() -> dict:
    try:
        d = json.load(open(CACHE_FILE, encoding="utf-8"))
        if d.get("by_name") or d.get("rows"):
            return d
    except Exception:
        pass
    return {}


def _save_cache(d: dict):
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        json.dump(d, open(CACHE_FILE, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
    except Exception:
        pass


def fetch_order_rank(url: str = ORDER_RANK_URL, timeout: int = 25,
                     tries: int = 2, log=print) -> dict:
    """经 VPN 代理抓订单榜；失败沿用缓存（degraded=True），绝不阻塞推荐。

    url 参数仅用于本地测试/自检，不改变默认订单榜地址。
    """
    errs = []
    for i in range(max(1, tries)):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with vpn_opener().open(req, timeout=timeout) as r:
                page = r.read().decode("utf-8", "replace")
            out = parse_html(page)
            if out["by_name"]:
                out.update({"url": url, "generated_at": time.strftime("%Y-%m-%d %H:%M"),
                            "degraded": False, "errors": [], "proxy": vpn_proxy()})
                _save_cache(out)
                log("条均订单榜（VPN）抓到 %d 部（%d 表）" %
                    (len(out["by_name"]), len(out["tables"])))
                return out
            errs.append("页面无榜单表格")
        except Exception as e:
            errs.append("%s: %s" % (type(e).__name__, str(e)[:90]))
            if i < tries - 1:
                time.sleep(1 + i)
    old = _load_cache()
    if old:
        out = {**old, "degraded": True,
               "errors": errs + ["订单榜抓取失败，沿用缓存 %s" % old.get("generated_at", "")],
               "url": url, "proxy": vpn_proxy()}
        log("条均订单榜 VPN 抓取失败，沿用缓存 %d 部：%s" %
            (len(old.get("by_name") or {}), errs[-1] if errs else ""))
        return out
    return {"url": url, "generated": "", "generated_at": "", "note": "",
            "tables": {}, "rows": [], "by_name": {}, "degraded": True,
            "errors": errs, "proxy": vpn_proxy()}
