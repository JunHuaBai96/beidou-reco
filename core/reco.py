# -*- coding: utf-8 -*-
"""推荐引擎：Mode A 按发布组推荐、Mode B 剧名定组表。

v1.9.0：接入飞书「YC 一周新剧」表（tblPbjDnpw1e1C8V，见 sources.FEISHU_TABLES['yc_new']）
推广达人数，高推广人数剧（>=1000）作为推荐倾向：
排序前置、热门/潜力适配加分、综合分加权。与「找新剧」共用 core.genre 的 promo_* 口径。
"""
from __future__ import annotations

import datetime
import json
import re

from . import genre as G
from . import orderrank as OR
from .mcp import AppUnavailableError

STOCK_LOW = 150          # 单组剩余集数低于此视为紧张
# v1.9.0：与 core.genre 共享「上千」阈值（>=1000，飞书 YC 表实测 Top 3% 头部信号）
PROMO_HOT = G.PROMO_THOUSAND   # 推广人数 >= 1000 = 高推广人数剧（头部门槛）
MAX_PER_GROUP = 20       # 每组最多推荐条数（上限）
MIN_PER_GROUP = 1        # 每组最少推荐条数
ISOLATED = ("停用",)      # 隔离区不出推荐

GROUP_ORDER_HINT = ["弃用组", "女频", "潜力", "热门", "养号", "人外/奇幻", "新号组"]  # 现实向 11-30 已删（9 主页迁热门）


def base_group(name: str) -> str:
    """白俊华|女频 -> 女频；弃用组 -> 弃用组。"""
    return (name or "").split("|")[-1].strip()


# v2.2.1 各组独立优先级口径
HOT_GROUP = "热门"                               # 热门组：自己 + 二组 + 三组近3日出单多的剧为主
POTENTIAL_GROUP = "潜力"                         # 潜力组：保留 v2.1.1 现有优先级
NURSERY_GROUP = "养号"                           # 养号组：近7日新剧为主 + 优先信号，DW 近一周新剧再提权
DEPRECATED_GROUP = "弃用组"                      # 弃用组：以最近三天上新的新剧为主
NEW_FIRST_GROUPS = ("养号", "新号组")             # 刚上线新剧优先组（养号 v2.2.1 独立口径；新号组沿用旧口径）
YC_GROUP = "YC新剧"                              # YC新剧组：飞书 YC 表推广达人数上千的剧优先
NEW_DRAMA_DAYS = 21                              # 「刚上线」判定窗口
DRAMAWAVE_APP = "dramawave"
DRAMAWAVE_RECENT_DAYS = 7                        # DramaWave「近一周新剧」优先窗口（仅此窗口内 DW 剧提权）
RECENT3_DAYS = 3                                 # 热门组三源近3日出单 / 弃用组近3天上新窗口
RECENT7_DAYS = 7                                 # v2.2.1 养号/弃用组「近7日新剧」主窗口
FOCUS_DAILY_TOP = 5                              # v2.2.1 每日剧单「排名高」：Top5（与 _signal 口径一致）
FEISHU_NEW_KEY = "yc_new"                        # 飞书「上新剧集」表（Px5Ab0oIyaeVMYsgwaGceJPrn9f / tblPbjDnpw1e1C8V）


def _pub_date(c):
    p = G.fmt_pub(c.get("pub") or "")
    if re.match(r"^\d{4}-\d{2}-\d{2}$", p):
        try:
            return datetime.date.fromisoformat(p)
        except Exception:
            return None
    return None


def _is_recent(c, days: int = NEW_DRAMA_DAYS) -> bool:
    d = _pub_date(c)
    if not d:
        return False
    try:
        return 0 <= (datetime.date.today() - d).days <= days
    except Exception:
        return False


def _is_dramawave(c) -> bool:
    """剧场是否为 DramaWave（app 或剧场名双判）。"""
    return (DRAMAWAVE_APP in str(c.get("app") or "").lower()
            or DRAMAWAVE_APP in str(c.get("theater") or "").lower())


def _is_dw_recent(c) -> bool:
    """v2.0.1：DramaWave 剧场「近一周」新剧——唯一允许 DramaWave 提权的条件。

    非新剧或超出 7 天窗口的 DramaWave 剧一律不提权（回归普通排序），
    避免无条件把 DramaWave 全部剧集/旧剧顶到前面。
    """
    return _is_dramawave(c) and _is_recent(c, DRAMAWAVE_RECENT_DAYS)


def _is_dep_new(c) -> bool:
    """v2.2.0：弃用组「最近三天上新」判定（上线日在今天起 0/1/2 天前）。"""
    d = _pub_date(c)
    if not d:
        return False
    try:
        return 0 <= (datetime.date.today() - d).days < RECENT3_DAYS
    except Exception:
        return False


def _pub_key(c):
    """上线日期排序键：越新越小（升序排前），缺失排最后。"""
    d = _pub_date(c)
    return -d.toordinal() if d else 99999999


def _is_recent7(c) -> bool:
    """v2.2.1：近7日新剧（养号/弃用组主窗口）。"""
    return _is_recent(c, RECENT7_DAYS)


def _focus_flags(c) -> dict:
    """v2.2.1：养号/弃用组近7日新剧的「优先信号」（任一命中即前置）：

    ① 近3天订单榜命中（近15日/7日全剧场条均订单榜 · 近3天有单）
    ② 每日剧单排名高（Top5 或带推荐备注）
    ③ 飞书「上新剧集」表高推广（推广达人数 ≥ 1000）
    """
    r3 = int(c.get("rank3_orders") or 0)
    srcs = c.get("src") or []
    d = int(c.get("rank") or 0) if "每日剧单" in srcs else 0
    daily_high = bool((d and d <= FOCUS_DAILY_TOP) or (d and c.get("notes")))
    ycp = int(c.get("yc_promo") or 0)
    feishu_hot = bool(G.promo_hot(ycp))
    return {"focus_rank3": r3 > 0, "focus_daily": daily_high,
            "focus_daily_rank": d if daily_high else 0,
            "focus_feishu": feishu_hot,
            "focus_hit": r3 > 0 or daily_high or feishu_hot}


def _focus_key(c) -> tuple:
    """优先信号排序键（越小越前）：命中优先 → 订单榜单量/条均 → 剧单名次 → 飞书推广。"""
    f = c.get("_focus") or _focus_flags(c)
    return (0 if f["focus_hit"] else 1,
            -(1 if f["focus_rank3"] else 0),
            -int(c.get("rank3_orders") or 0),
            -float(c.get("rank3_avg") or 0),
            int(f["focus_daily_rank"] or 999),
            -(1 if f["focus_feishu"] else 0),
            -int(c.get("yc_promo") or 0))


def recent3_orders(ctx, days: int = RECENT3_DAYS) -> dict:
    """v2.2.0：热门组「自己 + 二组 + 三组」近3日出单合并（按剧）。

    · 二组/三组看板：取各自 days 最后 3 个自然日的 dramas[].order_count；
    · 自己（个人后台出单）：取 last_order_at 落在近 3 个自然日内的出单数。
    返回 {n3(剧名): {count, amount, self, dash2, dash3, name}}。
    """
    out = {}

    def cell(k, name=""):
        o = out.setdefault(k, {"count": 0, "amount": 0.0, "self": 0,
                               "dash2": 0, "dash3": 0, "name": ""})
        if name and not o["name"]:
            o["name"] = name
        return o

    for src, key in (("dashboard", "dash2"), ("team_dashboard", "dash3")):
        if (ctx.get(src) or {}).get("_stale"):
            continue   # v2.2.3：过期快照/缓存不参与近3日加权，避免历史数据污染推荐
        ds = sorted((ctx.get(src) or {}).get("days") or [],
                    key=lambda x: x.get("date") or "")[-days:]
        for d in ds:
            for x in d.get("dramas") or []:
                k = G.n3(x.get("serial_name"))
                if not k:
                    continue
                o = cell(k, x.get("serial_name"))
                c = int(x.get("order_count") or 0)
                o[key] += c
                o["count"] += c
                o["amount"] += float(x.get("sum_order_amount") or 0)

    floor = (datetime.date.today() - datetime.timedelta(days=days - 1)).isoformat()
    for k, o in (ctx.get("orders") or {}).items():
        last = str(o.get("last") or "")[:10]
        if not last or last < floor:
            continue
        c = int(o.get("count") or 0)
        if c <= 0:
            continue
        cell(k, o.get("name") or "")["self"] += c
        cell(k)["count"] += c
        cell(k)["amount"] += float(o.get("amount") or 0)
    return out


def feishu_new_index(rows: list) -> dict:
    """飞书「上新剧集」表 → {n3(剧名): {pub, week, promo, theater}}。

    同剧多周同步取推广人数更高/上线更新的一条；用于弃用组近3天上新新剧
    的上线日期补全与同档前置识别。
    """
    out = {}
    for r in rows or []:
        k = G.n3(r.get("剧名") or "")
        if not k:
            continue
        th = r.get("剧场")
        if isinstance(th, list):
            th = th[0] if th else ""
        item = {"pub": G.fmt_pub(r.get("上线时间")),
                "week": str(r.get("同步周") or ""),
                "promo": int(r.get("推广达人数") or 0),
                "theater": str(th or "")}
        cur = out.get(k)
        if cur is None or (item["promo"], item["pub"]) > (cur["promo"], cur["pub"]):
            out[k] = item
    return out


# ---------------------------------------------------------------- 上下文
def build_context(mcp, feishu=None, log=print, prev_ctx: dict | None = None) -> dict:
    ctx = {"generated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
           "sources": {}, "errors": []}

    # 1) 发布组 + 组内主页数（group_list 的 page_count 不可靠，实时数）
    groups = mcp.groups()
    for g in groups:
        g["pages"] = mcp.page_count(g["id"])
    ctx["groups"] = groups
    ctx["sources"]["发布组"] = "%d 组" % len(groups)
    log("发布组：%s" % "、".join("%s(%d 主页)" % (g["name"], g["pages"]) for g in groups))

    # 2) 各素材库库存
    libs = {}
    for g in groups:
        cat = g.get("cat")
        if cat is None:
            continue
        rows = mcp.library(cat)
        have = [r for r in rows if (r.get("available_episodes") or 0) > 0]
        libs[str(cat)] = {
            "total": len(rows),
            "eps": sum(int(r.get("available_episodes") or 0) for r in have),
            "items": [{"name": r.get("serial_name") or r.get("title") or "",
                       "eps": int(r.get("available_episodes") or 0),
                       "total_eps": r.get("episode_count") or r.get("total_episodes") or 0}
                      for r in rows],
        }
    ctx["libs"] = libs
    for g in groups:
        lib = libs.get(str(g.get("cat"))) or {}
        g["have"] = len([x for x in lib.get("items", []) if x["eps"] > 0])
        g["eps"] = lib.get("eps", 0)
        g["per_page"] = round(g["eps"] / g["pages"], 1) if g["pages"] else 0
    ctx["sources"]["素材库"] = "、".join("%s %d集" % (g["name"], g["eps"]) for g in groups)

    # 3) 出单（按剧聚合，含所属组）
    #    网关 504 时：先沿用上次缓存的订单，并把降级如实写进 errors/sources，
    #    避免整段出单数据丢失导致「注意：出单数据：call failed」。
    def _aggregate(rows) -> dict:
        out = {}
        for r in rows or []:
            name = (r.get("serial_name") or "").strip()
            if not name:
                continue
            k = G.n3(name)
            o = out.setdefault(k, {"name": name, "count": 0, "amount": 0.0,
                                   "groups": set(), "last": "", "app": ""})
            o["count"] += int(r.get("order_count") or 0)
            o["amount"] += float(r.get("sum_order_amount") or 0)
            if r.get("group_name"):
                o["groups"].add(r["group_name"])
            lt = (r.get("last_order_at") or "")[:10]
            if lt > o["last"]:
                o["last"] = lt
                o["app"] = r.get("app_id") or o["app"]
        for o in out.values():
            o["groups"] = sorted(o["groups"])
        return out

    orders, order_degraded = {}, False
    try:
        orders = _aggregate(mcp.orders())
    except Exception as e:
        order_degraded = True
        # v2.1.0：504（volc-dcdn/tengine）属网关瞬态，不再把原始
        # 「call failed, status: 504」当红色业务错误展示；已重试+降页后如实降级。
        reason = str(e)[:120]
        old = (prev_ctx or {}).get("orders") or {}
        if old:
            orders = {k: {**v, "groups": sorted(v.get("groups") or [])}
                      for k, v in old.items()}
            ctx["sources"]["出单"] = "%d 部（网关超时，沿用上次缓存）" % len(orders)
            log("出单接口网关超时，已沿用上次缓存 %d 部：%s" % (len(orders), reason))
        else:
            ctx["sources"]["出单"] = "暂不可用（网关超时，已重试并降页，未参与加权）"
            log("出单接口网关超时且无缓存：%s" % reason)
        ctx["order_degraded_reason"] = reason
    if not order_degraded:
        ctx["sources"]["出单"] = "%d 部剧有订单" % len(orders)
    ctx["orders"] = orders
    ctx["order_degraded"] = order_degraded

    # 4) 剧场广场（全量 20 家；头部深翻页，长尾浅拉浅，order_field 只对部分剧场生效）
    #    v2.1.0：400「当前用户不可使用所选应用」（如 ReelShort）是账号权限差异，
    #    单独记入 plaza_unavailable 跳过，不写红色 errors。
    plaza, unavailable = {}, []
    for en, app in G.THEATERS:
        try:
            if app == "yourchannel_drama":
                mp, of = 25, None
            elif app in G.HEAD_THEATERS:
                mp, of = 6, None            # 头部剧场拉 600 部
            else:
                mp, of = 2, None            # 长尾剧场拉 200 部，控制刷新耗时
            plaza[app] = mcp.plaza(app, max_pages=mp, order_field=of)
        except AppUnavailableError as e:
            plaza[app] = []
            unavailable.append({"app": app, "name": en, "reason": str(e)[:120]})
            log("广场 %s 当前账号不可用，已跳过：%s" % (en, str(e)[:80]))
        except Exception as e:
            plaza[app] = []
            ctx["errors"].append("广场 %s：%s" % (en, e))
            log("广场 %s 失败：%s" % (en, e))
    ctx["plaza"] = plaza
    ctx["plaza_unavailable"] = unavailable
    src_plaza = "、".join("%s %d" % (G.APP2NAME.get(a, a), len(v))
                         for a, v in plaza.items())
    if unavailable:
        src_plaza += "；" + "、".join("%s 不可用（跳过）" % x["name"] for x in unavailable)
    ctx["sources"]["剧目广场"] = src_plaza
    log("广场：%s" % ctx["sources"]["剧目广场"])

    # 5) 看板 / 监控面板（二组 + 三组）
    from . import sources as S
    prev = prev_ctx or {}
    today_iso = datetime.date.today().isoformat()
    yest_iso = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()

    def _board_stale(data: dict) -> bool:
        """过期判定：内嵌快照/旧缓存的日期不是今天或昨天，即不得标为昨日/今日。"""
        if not data:
            return True
        if data.get("_stale"):
            return True
        d = str(data.get("today") or "")
        if d in (today_iso, yest_iso):
            return False
        days = sorted(data.get("days") or [], key=lambda x: x.get("date") or "")
        return not days or days[-1].get("date") not in (today_iso, yest_iso)

    def _drop_stale_days(data: dict) -> dict:
        """过期数据时清空 today_data/yesterday，防止旧日期冒充今日/昨日。"""
        if not data:
            return data
        out = dict(data)
        for k, target in (("today_data", today_iso), ("yesterday", yest_iso)):
            d = out.get(k)
            if isinstance(d, dict) and d.get("date") != target:
                out[k] = None
        return out

    for key, fetch, label in (
        ("dashboard", S.fetch_dashboard, "二组看板"),
        ("team_dashboard", S.fetch_team_dashboard, "三组看板"),
    ):
        try:
            data = _drop_stale_days(fetch())
            stale = _board_stale(data)
            data["_stale"] = stale
            data["_degraded"] = bool(data.get("_degraded")) or stale
            ctx[key] = data
            ctx["sources"][label] = ("历史快照（截至 %s，已停更·未参与今日统计）"
                                     % ((data.get("today") or "")) if stale
                                     else "生成 %s" % (data.get("generated") or ""))
            if stale:
                log("%s 数据过期（%s），已标 stale 且不参与近3日出单统计"
                    % (label, data.get("today") or "未知日期"))
        except Exception as e:
            # 网关 502/504 等瞬态错误：重试耗尽后沿用上次缓存；连缓存也没有时
            # 也只在 sources 里标注「暂不可用」并置 degraded，不写 errors——
            # 看板只影响加权软信号，不应让界面出现「HTTP Error 502」红色报错。
            old = prev.get(key) or {}
            if old:
                ctx[key] = _drop_stale_days({**old, "_degraded": True, "_stale": True,
                                             "_degraded_reason": "%s：%s" % (label, str(e)[:80])})
                ctx["sources"][label] = "%s（网关异常，沿用历史缓存·未参与今日统计）" % (old.get("generated") or "缓存")
                log("%s 拉取失败，沿用上次缓存：%s" % (label, str(e)[:100]))
            else:
                ctx[key] = {"_degraded": True, "_stale": True, "days": [], "year_rank": [],
                            "_degraded_reason": "%s：%s" % (label, str(e)[:80])}
                ctx["sources"][label] = "暂不可用（网关异常，未参与加权）"
                log("%s 拉取失败且无缓存，本次不参与加权：%s" % (label, str(e)[:100]))
    try:
        ctx["monitor"] = S.fetch_monitor()
        ctx["sources"]["上新监控"] = "%d 平台" % len(ctx["monitor"])
    except Exception as e:
        ctx["monitor"] = {}
        ctx["errors"].append("监控面板：%s" % e)

    # 5.5) 官方热榜（找剧口径用；失败沿用缓存，绝不阻塞主流程）
    try:
        from . import hotlist as H
        hl = H.fetch_hotlist(log=log)
        ctx["hotlist"] = hl
        # 热榜剧常常不在广场前几页（FlickReels 广场 8000+ 部），
        # 按剧名在热榜来源剧场精确搜索补全元数据，否则拿不到集数/锁点/分成无法评分。
        matched = _enrich_hotlist(plaza, hl, mcp, log=log)
        hl["matched"] = matched
        ctx["sources"]["官方热榜"] = "%d 部（广场命中 %d）%s" % (
            len(hl.get("names") or []), matched, "（缓存）" if hl.get("degraded") else "")
    except Exception as e:
        ctx["hotlist"] = {"names": [], "errors": [str(e)[:80]]}
        log("热榜抓取失败（不影响推荐）：%s" % str(e)[:100])

    # 5.6) 全剧场条均订单榜（v2.1.0）：仅此源走 VPN 代理，其它榜单直连；
    #      失败沿用缓存并标 degraded，不阻塞推荐主流程。
    try:
        orank = OR.fetch_order_rank(log=log)
        ctx["order_rank"] = orank
        n_rank = len(orank.get("by_name") or {})
        ctx["sources"]["条均订单榜"] = (
            "VPN · %s · %d 部（%s）" % (
                orank.get("generated") or "缓存",
                n_rank,
                "沿用缓存" if orank.get("degraded") else "实时")
            if n_rank else "VPN 不可用，暂未参与加权")
        if orank.get("degraded") and n_rank:
            ctx["order_rank_degraded"] = True
    except Exception as e:
        ctx["order_rank"] = {"by_name": {}, "rows": [], "tables": {}, "degraded": True}
        ctx["sources"]["条均订单榜"] = "暂不可用（VPN 异常，未参与加权）"
        log("条均订单榜抓取失败（不影响推荐）：%s" % str(e)[:100])

    # 6) 飞书四表（可选）
    ctx["feishu"] = {}
    ctx["feishu_status"] = {"configured": False, "ok": False, "ready": [],
                            "blocked": [], "core_ok": 0, "core_total": 4,
                            "items": [], "error": ""}
    if feishu is not None and getattr(feishu, "enabled", False):
        try:
            ctx["feishu"] = feishu.all_tables()
            ctx["feishu_status"] = feishu.status_summary()
            fs = ctx["feishu_status"]
            ctx["sources"]["飞书四表"] = "可接入 %d/%d" % (fs["core_ok"], fs["core_total"])
            if fs.get("blocked"):
                ctx["errors"].append("飞书未接入：" + "、".join(fs["blocked"]))
                log("飞书未接入：%s" % "、".join(fs["blocked"]))
        except Exception as e:
            ctx["errors"].append("飞书：%s" % e)
            log("飞书拉取失败：%s" % e)
    else:
        ctx["sources"]["飞书四表"] = "未配置（跳过）"
    return ctx


def _enrich_hotlist(plaza: dict, hotlist: dict, mcp, log=print) -> int:
    """把热榜剧名在对应剧场精确搜索补全进 plaza，返回补全条数。

    热榜来自 FlickReels 官网等，但广场只拉了各剧场头部（600~2500 部），
    热榜剧多数不在头部。按剧名 search_drama 精确匹配（n3 归一后全等）
    补进 plaza，才能拿到集数/锁点/分成/简介参与评分。
    """
    from . import genre as G
    names = (hotlist or {}).get("names") or []
    if not names:
        return 0
    have = set()
    for rows in plaza.values():
        for r in rows:
            k = G.n3(r.get("title") or "")
            if k:
                have.add(k)
    target_apps = ["flickreels", "yourchannel_drama"]
    added = 0
    for nm in names[:40]:
        k = G.n3(nm)
        if not k or k in have:
            continue
        for app in target_apps:
            try:
                cands = mcp.search_drama(nm, app, page_size=10)
            except Exception:
                continue
            hit = next((r for r in cands if G.n3(r.get("title")) == k), None)
            if hit:
                plaza.setdefault(app, []).append(hit)
                have.add(k)
                added += 1
                break
    if added:
        log("热榜补全 %d 部到广场" % added)
    return added


# ---------------------------------------------------------------- 索引
def _plaza_index(plaza: dict) -> dict:
    idx = {}
    for app, rows in plaza.items():
        for x in rows:
            k = G.n3(x.get("title"))
            if not k:
                continue
            idx.setdefault(k, []).append({
                "title": x.get("title"), "app": app,
                "promoter": int(x.get("promoter_number") or 0),
                "pub": (x.get("publish_at") or "")[:10],
                "tag": x.get("sort_tag") or "",
                "ep": x.get("episode_count") or 0,
                "income": float(x.get("total_income") or 0),
            })
    return idx


def _best(rows: list, app: str | None = None) -> dict | None:
    if not rows:
        return None
    if app:
        same = [r for r in rows if r["app"] == app]
        if same:
            rows = same
    return max(rows, key=lambda r: (r["promoter"], r["income"]))


def _lib_index(ctx) -> dict:
    idx = {}
    by_cat = ctx.get("libs") or {}
    for g in ctx.get("groups") or []:
        lib = by_cat.get(str(g.get("cat"))) or {}
        for it in lib.get("items", []):
            idx.setdefault(G.n3(it["name"]), []).append(
                {"group": g["name"], "eps": it["eps"], "total": it["total_eps"]})
    return idx


# ---------------------------------------------------------------- Mode A
def recommend(ctx, want_per_group: int = MAX_PER_GROUP) -> dict:
    # 每组条数：强制夹在 1~20，非法值回退默认
    try:
        want_per_group = int(want_per_group)
    except Exception:
        want_per_group = 3
    want_per_group = max(MIN_PER_GROUP, min(MAX_PER_GROUP, want_per_group))
    pidx = _plaza_index(ctx.get("plaza") or {})
    lidx = _lib_index(ctx)
    orders = ctx.get("orders") or {}
    fs = ctx.get("feishu") or {}
    dash = ctx.get("dashboard") or {}
    team = ctx.get("team_dashboard") or {}
    # 近15日/7日全剧场条均订单榜（VPN 抓取）：潜力组第一优先、弃用组别级参考
    orank = (ctx.get("order_rank") or {}).get("by_name") or {}
    # 飞书 YC 新剧表推广达人数索引（高推广剧倾向，与「找新剧」同口径）
    fpromo = G.feishu_promo_index(fs.get(FEISHU_NEW_KEY) or [])
    # 飞书「上新剧集」表索引（弃用组近3天上新新剧的日期补全与同档前置）
    fnew = feishu_new_index(fs.get(FEISHU_NEW_KEY) or [])
    # v2.2.0：热门组三源近3日出单（自己 + 二组 + 三组）
    h3 = recent3_orders(ctx)

    # 昨日/今日出单：二组 + 三组看板合并（跨看板同剧累加）
    def dash_orders(day_key):
        out = {}
        for source in (dash, team):
            d = source.get(day_key) or {}
            for x in d.get("dramas") or []:
                k = G.n3(x.get("serial_name"))
                if not k:
                    continue
                o = out.setdefault(k, {"count": 0, "amount": 0.0, "group": ""})
                o["count"] += int(x.get("order_count") or 0)
                o["amount"] += float(x.get("sum_order_amount") or 0)
                o["group"] = o["group"] or x.get("group_name") or ""
        return out

    y_orders = dash_orders("yesterday")
    t_orders = dash_orders("today_data")

    groups = [g for g in (ctx.get("groups") or []) if g["name"] not in ISOLATED]
    need = sorted(groups, key=lambda g: (g["per_page"] if g["pages"] else 999,
                                         -len(g["name"])))
    group_names = [g["name"] for g in groups]
    tight_by_name = {base_group(g["name"]): g["name"] for g in groups}

    cands = {}

    def add(name, src, rank=0, note="", theater="", app=None, promoter=None,
            pub="", tags_hint="", ep=None, plaza_new=False, feishu_new=False):
        name = (name or "").strip()
        if not name or len(name) < 3:
            return
        pub = G.fmt_pub(pub)   # 毫秒/秒时间戳、Excel 序号统一成 YYYY-MM-DD
        k = G.n3(name)
        c = cands.get(k)
        if c is None:
            c = cands[k] = {"name": name, "src": [], "rank": rank, "notes": [],
                            "theater": theater, "app": app, "promoter": promoter,
                            "pub": pub, "tags_hint": tags_hint, "ep": ep,
                            "plaza_new": bool(plaza_new),
                            "feishu_new": bool(feishu_new)}
        else:
            if feishu_new:
                c["feishu_new"] = True
            if rank and (not c["rank"] or rank < c["rank"]):
                c["rank"] = rank
            if promoter and not c["promoter"]:
                c["promoter"] = promoter
            if pub and not c["pub"]:
                c["pub"] = pub
            if theater and not c["theater"]:
                c["theater"] = theater
            if app and not c["app"]:
                c["app"] = app
            if ep and not c["ep"]:
                c["ep"] = ep
        if src not in c["src"]:
            c["src"].append(src)
        if note and note not in c["notes"]:
            c["notes"].append(note)

    # 4.1 每日必做
    for r in fs.get("todo") or []:
        nm = r.get("剧名") or r.get("剧目") or ""
        add(nm, "必做推荐", 0, str(r.get("推荐理由") or ""),
            str(r.get("剧场") or ""), None, None,
            G.fmt_pub(r.get("剧上架日期")))
    # 4.2 每日剧单
    for r in fs.get("daily") or []:
        nm = r.get("剧名（热门版单）") or r.get("剧名") or ""
        add(nm, "每日剧单", int(r.get("排名") or 0), str(r.get("备注") or ""),
            str(r.get("剧场") or ""), None, None, G.fmt_pub(r.get("上线时间")))
    # 4.3 飞书「上新剧集」表（v1.9.0 推广达人数 + v2.1.1 养号/弃用组新剧优先参考）
    for r in fs.get(FEISHU_NEW_KEY) or []:
        lang = str(r.get("语言") or "")
        if lang and "英文" not in lang and "英语" not in lang:
            continue
        pro = int(r.get("推广达人数") or 0) or None
        add(r.get("剧名") or "", "YC新剧", 0, "",
            "YourChannel", "yourchannel_drama",
            pro, G.fmt_pub(r.get("上线时间")), ep=r.get("集数"),
            feishu_new=True)
    # 4.4 监控面板新剧（近 7 天，补冷门剧场）
    mon = ctx.get("monitor") or {}
    for en, app in G.THEATERS:
        rows = mon.get(en) or []
        for it in rows:
            if it["date"] >= _week_ago():
                add(it["title"], "上新监控", 0, "", en, app, None, "20%s" % it["date"])

    # 4.5 看板昨日/今日出单剧补充（二组 + 三组榜单）
    all_rank = list(dash.get("year_rank") or []) + list(team.get("year_rank") or [])
    for k, o in list(y_orders.items()) + list(t_orders.items()):
        row = next((r for r in all_rank if G.n3(r.get("serial_name")) == k), None)
        if row:
            add(row.get("serial_name"), "看板出单", 0, "", row.get("app_name"), row.get("app_id"))

    # 4.7 已有出单的剧（MCP 订单，90 天）
    for k, o in orders.items():
        if o["count"] > 0:
            add(o["name"], "历史出单", 0, "", G.APP2NAME.get(o.get("app"), ""), o.get("app"))

    # 4.6 广场新剧（v2.0.1）：为养号/弃用组/新号组与 YC新剧组提供「刚上线新剧」候选池。
    #     只取近 NEW_DRAMA_DAYS 天上线、且英文类剧，按剧场上线时间倒序。
    #     v2.0.1 修复：不再对 DramaWave 全量提权；仅「近一周新剧」在排序阶段获得优先档，
    #     DramaWave 旧剧/非新剧与其它剧场一视同仁，按适配/推广/综合分排。
    #     用 plaza_new 标记，普通组仍按原口径（题材/热度）选，不被大量新剧淹没。
    plaza_new_added = 0
    for app, rows in (ctx.get("plaza") or {}).items():
        for x in rows:
            pub = (x.get("publish_at") or "")[:10]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", pub):
                continue
            try:
                age = (datetime.date.today() - datetime.date.fromisoformat(pub)).days
            except Exception:
                continue
            if age < 0 or age > NEW_DRAMA_DAYS:
                continue
            nm = x.get("title") or ""
            k0 = G.n3(nm)
            if not k0 or k0 in cands:   # 已在候选池（出单/剧单/监控等）无需重复
                continue
            add(nm, "广场新剧", 0, "", G.APP2NAME.get(app, app), app, None, pub,
                ep=x.get("episode_count"), plaza_new=True)
            plaza_new_added += 1
    stat_init_plaza_new = plaza_new_added

    # 4.9 条均订单榜剧（v2.1.0）：把榜单剧纳入候选池，避免仅靠广场/飞书漏选
    for k0, o in orank.items():
        add(o.get("name"), "条均订单榜", int(o.get("rank") or 0), "",
            o.get("theater") or "", None, None, o.get("pub") or "")

    # 4.8 库内剧（用于「已出单缺素材」判断，不需要全部进候选）

    # ---- 补全元数据 ----
    stat = {"plaza_hit": 0, "plaza_miss": 0, "plaza_new": stat_init_plaza_new}
    for k, c in cands.items():
        rows = pidx.get(k)
        best = _best(rows, c["app"])
        if best:
            stat["plaza_hit"] += 1
            c["promoter"] = c["promoter"] or best["promoter"]
            c["pub"] = c["pub"] or best["pub"]
            c["tag"] = best["tag"]
            c["ep"] = c["ep"] or best["ep"]
            c["theater"] = c["theater"] or G.APP2NAME.get(best["app"], best["app"])
        else:
            stat["plaza_miss"] += 1
            c["tag"] = c.get("tag", "")
        # v1.9.0：推广人数统一走「飞书 YC 表优先、广场回落」，两功能同口径。
        # add() 里 yc_new 分支已按「推广达人数」填入 c['promoter']（视作飞书源），
        # 这里再用 promo_of 覆核一次，确保任一来源的高推广剧都被正确识别。
        plaza_n = best["promoter"] if best else 0
        pro, pro_src = G.promo_of(c["name"], plaza_n, fpromo)
        # 若 add() 的 yc_new 分支已给出更高值（该值本就来自飞书表），保留并标注来源
        if (c.get("promoter") or 0) > pro:
            pro, pro_src = int(c["promoter"]), G.PROMO_SRC_FEISHU
        c["promoter"] = pro
        c["promo_src"] = pro_src
        c["promo_hot"] = G.promo_hot(pro)
        c["promo_tier"] = G.promo_tier(pro)
        # v2.0.0：飞书 YC 表推广达人数（纯飞书源，不受广场回落覆盖），供 YC新剧组排序用。
        ck = G.n3(c["name"])
        yc_n = int((fpromo.get("exact") or {}).get(ck) or 0)
        if not yc_n:
            cs = G.norm(c["name"])
            for p, v in (fpromo.get("prefixes") or []):
                if cs.startswith(p):
                    yc_n = int(v or 0)
                    break
        c["yc_promo"] = yc_n
        c["yc_hot"] = G.promo_hot(yc_n)
        # 任意来源的同名剧，只要在飞书「上新剧集」表内即标记为飞书上新剧
        fn = fnew.get(k)
        if fn:
            c["feishu_new"] = True
            c["feishu_new_week"] = fn["week"]
            if not c["pub"] and fn["pub"]:
                c["pub"] = fn["pub"]
        else:
            c["feishu_new_week"] = ""
        c["orders"] = orders.get(k)
        c["y_order"] = y_orders.get(k)
        c["t_order"] = t_orders.get(k)
        # v2.2.0：热门组「自己 + 二组 + 三组」近3日出单
        ho = h3.get(k) or {}
        c["hot3_orders"] = int(ho.get("count") or 0)
        c["hot3_amount"] = float(ho.get("amount") or 0)
        c["hot3_self"] = int(ho.get("self") or 0)
        c["hot3_dash2"] = int(ho.get("dash2") or 0)
        c["hot3_dash3"] = int(ho.get("dash3") or 0)
        c["dep3_new"] = _is_dep_new(c)
        # 条均订单榜近3天表现（潜力组第一优先、其余组按各组规则参考）
        o3 = orank.get(k) or {}
        c["orank"] = o3 or None
        c["rank3_orders"] = int(o3.get("orders3") or 0)
        c["rank3_amount"] = float(o3.get("amount3") or 0)
        c["rank3_avg"] = float(o3.get("avg3") or 0)
        c["rank3_posts"] = int(o3.get("posts3") or 0)
        c["rank3_rank"] = int(o3.get("rank") or 0)
        c["rank3_table"] = o3.get("table") or ""
        c["stock"] = lidx.get(k) or []
        # v2.2.1：养号/弃用组近7日新剧「近3天订单榜/剧单排名/飞书高推广」优先信号（依赖 yc_promo/rank3/rank）
        c["_focus"] = _focus_flags(c)
        c["focus_hit"] = c["_focus"]["focus_hit"]
        if (not c.get("ep") or int(c["ep"] or 0) < 5):
            totals = [int(x.get("total") or 0) for x in c["stock"]]
            if totals and max(totals) > 0:
                c["ep"] = max(totals)
        c["tags"] = G.genre_of(c["name"], c.get("tags_hint", ""))
        c["type"], c["type_why"] = G.classify_type(
            c["pub"], c["promoter"], c.get("tag", ""))
        c["natural_group"] = G.suggest_group(c["tags"], c["name"])
        c["score"] = _score(c)
        c["fits"] = _fits(c)

    # ---- 分组分配：同一剧目允许跨组重复（各组独立选，不全局去重）----
    # v2.2.1 各组独立优先级：
    #  · 热门组：自己（个人后台）+ 二组 + 三组近3日出单多的剧为主；
    #  · 潜力组：保留 v2.1.1 现有优先级（条均订单榜近3天订单表现第一优先）；
    #  · 养号组：以近7日新剧为主，其中近3天订单榜/每日剧单排名高/飞书「上新剧集」高推广优先；
    #            DramaWave 近一周（≤7天）新剧再提权（⭐DramaWave 近一周新剧优先）；
    #  · 弃用组：以最近三天上新的新剧为主（近7日新剧次之），同样按上述优先信号前置；
    #  · YC新剧组（兼容保留）：飞书 YC 表推广达人数上千优先。
    plan = []
    for c in cands.values():
        order = sorted(c["fits"].items(), key=lambda kv: -kv[1])
        c["best_group"] = order[0][0] if order and order[0][1] > 0 else c["natural_group"]

    for g in need:                      # 每组独立挑选：同一剧目允许出现在多个组
        gb = base_group(g["name"])
        seen = set()                    # 只防「同组内」重复
        fit_key = lambda c: -c["fits"].get(gb, 0) if c["fits"].get(gb, 0) > 0 else 99
        if gb == HOT_GROUP:
            # 热门组：自己 + 二组 + 三组近3日出单多的为主；其次条均订单榜近3天订单
            def rank_hot(c):
                h = int(c.get("hot3_orders") or 0)
                return (0 if h > 0 else 1,
                        -h,
                        -float(c.get("hot3_amount") or 0),
                        0 if c["rank3_orders"] > 0 else 1,
                        -c["rank3_orders"],
                        -c["rank3_avg"],
                        fit_key(c),
                        -(1 if c.get("promo_hot") else 0),
                        -c["score"])
            rank_key = rank_hot
        elif gb == NURSERY_GROUP:
            # 养号组（v2.2.1）：① DramaWave 近一周（≤7天）新剧提权（⭐）
            # ② 近7日新剧为主，其中近3天订单榜/每日剧单排名高/飞书「上新剧集」高推广优先
            # ③ 其余新剧/旧剧按原顺序；层内按上线日期降序 → 题材适配/高推广/综合分。
            def rank_new(c):
                return (0 if _is_dw_recent(c) else 1,
                        0 if _is_recent7(c) else 1,
                        _focus_key(c),
                        _pub_key(c),
                        fit_key(c),
                        -(1 if c.get("promo_hot") else 0),
                        -c["score"])
            rank_key = rank_new
        elif gb in NEW_FIRST_GROUPS:
            # 新号组（沿用 v2.2.0 口径）：①DramaWave 近一周（≤7天）新剧 ②其它刚上线新剧（≤21天）③其余。
            def rank_new_old(c):
                tier = 0 if _is_dw_recent(c) else 1 if _is_recent(c) else 2
                return (tier,
                        _pub_key(c),
                        fit_key(c),
                        -(1 if c.get("promo_hot") else 0),
                        -c["score"])
            rank_key = rank_new_old
        elif gb == DEPRECATED_GROUP:
            # 弃用组（v2.2.1）：①近3日上新新剧为主 ②近7日新剧次之 ③其余；
            # 同层按优先信号（近3天订单榜/每日剧单排名高/飞书「上新剧集」高推广）→ 上线日期降序
            # → 题材适配/高推广/综合分。
            def rank_dep(c):
                return (0 if c.get("dep3_new") else 1,
                        0 if _is_recent7(c) else 1,
                        _focus_key(c),
                        _pub_key(c),
                        fit_key(c),
                        -(1 if c.get("promo_hot") else 0),
                        -c["score"])
            rank_key = rank_dep
        elif gb == YC_GROUP:
            # YC新剧组：近3天订单榜优先；其次飞书 YC 表推广达人数上千优先（yc_hot）
            def rank_yc(c):
                return (0 if c["rank3_orders"] > 0 else 1,
                        -c["rank3_orders"],
                        -c["rank3_avg"],
                        0 if c.get("yc_hot") else 1,
                        -int(c.get("yc_promo") or 0),
                        _pub_key(c),
                        fit_key(c),
                        -(1 if c.get("promo_hot") else 0),
                        -c["score"])
            rank_key = rank_yc
        else:
            # 潜力组等：保留 v2.1.1 现有优先级（条均订单榜近3天第一优先 → 适配/高推广/综合分）
            rank_key = lambda c: (0 if c["rank3_orders"] > 0 else 1,
                                  -c["rank3_orders"],
                                  -c["rank3_avg"],
                                  fit_key(c),
                                  -(1 if c.get("promo_hot") else 0),
                                  -c["score"])

        if gb in NEW_FIRST_GROUPS or gb == DEPRECATED_GROUP or gb == YC_GROUP:
            # 新剧优先组/弃用组/YC：整池（含广场新剧候选）统一排序
            pool = list(cands.values())
        else:
            # 其余组：维持原口径，不让「广场新剧」候选淹没原有题材/出单剧；
            # 各组命中第一优先信号的剧直接入池，保证同组内前置。
            key_field = "hot3_orders" if gb == HOT_GROUP else "rank3_orders"
            primary = [c for c in cands.values()
                       if c["best_group"] == gb and not c.get("plaza_new")]
            secondary = [c for c in cands.values()
                         if c["best_group"] != gb and c["fits"].get(gb, 0) > 0
                         and not c.get("plaza_new")]
            boosted = [c for c in cands.values() if int(c.get(key_field) or 0) > 0]
            primary.sort(key=rank_key)
            secondary.sort(key=rank_key)
            pool = boosted + primary + secondary
        pool.sort(key=rank_key)
        picked = []
        for c in pool:
            if len(picked) >= want_per_group:
                break
            k = G.n3(c["name"])
            if k in seen:
                continue
            picked.append(c)
            seen.add(k)
        for idx0, c in enumerate(picked):
            plan.append((g, c, idx0))

    rows = []
    for g, c, idx0 in plan:
        r = _row(g, c, ctx)
        r["_order"] = idx0      # 组内推荐次序（v2.1.1：保证展示顺序与各组排序键一致）
        rows.append(r)

    # 优先级/理由
    for r in rows:
        r["_sig"] = _signal(r, ctx)
        r["priority"] = _priority(r, ctx)
        r["reason"] = _reason(r, ctx)

    # 排序：组紧张度 -> 组内推荐次序（v2.1.1，严格沿用各组 rank_key）-> 优先级/信号/分数兜底
    pr = {"高": 0, "中": 1, "低": 2}
    tight = {g["name"]: (g["per_page"] if g["pages"] else 999) for g in groups}
    rows.sort(key=lambda r: (tight.get(r["group"], 999), r.get("_order", 999),
                             pr[r["priority"]], r.get("_sig", 3),
                             -(1 if r.get("promo_hot") else 0), -r["_score"]))

    summary = {
        "generated": ctx.get("generated"),
        "per_group": want_per_group,
        "sources": ctx.get("sources"),
        "errors": ctx.get("errors"),
        "feishu": ctx.get("feishu_status"),
        "groups": [{"name": g["name"], "pages": g["pages"], "have": g["have"],
                    "eps": g["eps"], "per_page": g["per_page"]} for g in need],
        "stats": stat,
        "promo": {
            "threshold": PROMO_HOT,
            "hot_rows": sum(1 for r in rows if r.get("promo_hot")),
            "feishu_rows": sum(1 for r in rows if r.get("promo_src") == G.PROMO_SRC_FEISHU),
            "tiers": {lab: sum(1 for r in rows if r.get("promo_tier") == lab)
                      for _, lab in G.PROMO_TIERS if any(r.get("promo_tier") == lab for r in rows)},
            "rule": "飞书 YC 新剧表推广达人数优先、广场 promoter_number 回落；>=1000 高推广剧排序前置并加权",
        },
        "order_rank": {
            "url": OR.ORDER_RANK_URL,
            "proxy": (ctx.get("order_rank") or {}).get("proxy") or OR.vpn_proxy(),
            "generated": (ctx.get("order_rank") or {}).get("generated") or "",
            "degraded": bool((ctx.get("order_rank") or {}).get("degraded")),
            "rows": len(orank),
            "in_reco": sum(1 for r in rows if r.get("rank3_orders") > 0),
            "rule": ("近15日/7日全剧场条均订单榜（VPN 请求级代理）；近3天订单表现为"
                     "潜力组第一优先条件并加权，养号/弃用组作为近7日新剧的优先信号，热门组按三源近3日出单"),
        },
        "plaza_unavailable": ctx.get("plaza_unavailable") or [],
        "v2_rule": {
            "group_priority": {
                HOT_GROUP: "自己（个人后台）+ 二组 + 三组近3日出单多的剧为主，其次条均订单榜近3天订单",
                POTENTIAL_GROUP: "保留 v2.1.1 现有优先级：条均订单榜近3天订单第一优先 → 题材适配/高推广/综合分",
                NURSERY_GROUP: ("以近7日新剧为主，其中近3天订单榜/每日剧单排名高/飞书「上新剧集」高推广优先；"
                                "DramaWave 近一周（≤7天）新剧再提权（⭐DramaWave 近一周新剧优先）"),
                DEPRECATED_GROUP: ("以近3日上新新剧为主（近7日新剧次之），其中近3天订单榜/每日剧单排名高/"
                                   "飞书「上新剧集」高推广优先"),
                "rows": {g: sum(1 for r in rows if base_group(r["group"]) == g)
                         for g in (HOT_GROUP, POTENTIAL_GROUP, NURSERY_GROUP, DEPRECATED_GROUP)},
            },
            "new_first": {
                "groups": list(NEW_FIRST_GROUPS), "days": NEW_DRAMA_DAYS,
                "recent7_days": RECENT7_DAYS,
                "dramawave_recent_days": DRAMAWAVE_RECENT_DAYS,
                "feishu_table": "Px5Ab0oIyaeVMYsgwaGceJPrn9f/tblPbjDnpw1e1C8V",
                "feishu_new_pool": len(fnew),
                "rows": sum(1 for r in rows if base_group(r["group"]) in NEW_FIRST_GROUPS),
                "new_rows": sum(1 for r in rows if base_group(r["group"]) in NEW_FIRST_GROUPS and r.get("is_new")),
                "feishu_new_rows": sum(1 for r in rows if base_group(r["group"]) == DEPRECATED_GROUP and r.get("feishu_new")),
                "dramawave_recent_rows": sum(1 for r in rows
                                              if base_group(r["group"]) in NEW_FIRST_GROUPS
                                              and r.get("dw_recent")),
                "dep3_new_rows": sum(1 for r in rows
                                     if base_group(r["group"]) == DEPRECATED_GROUP and r.get("dep3_new")),
                "dep_new7_rows": sum(1 for r in rows
                                     if base_group(r["group"]) == DEPRECATED_GROUP and r.get("is_new7")),
                "dep_focus_rows": sum(1 for r in rows
                                      if base_group(r["group"]) == DEPRECATED_GROUP and r.get("focus_hit")),
                "nursery_new7_rows": sum(1 for r in rows
                                         if base_group(r["group"]) == NURSERY_GROUP and r.get("is_new7")),
                "nursery_focus_rows": sum(1 for r in rows
                                          if base_group(r["group"]) == NURSERY_GROUP and r.get("focus_hit")),
                "hot3_rows": sum(1 for r in rows
                                 if base_group(r["group"]) == HOT_GROUP and r.get("hot3_orders")),
                "rule": ("v2.2.1 养号/弃用组：近7日新剧为主，近3天订单榜/每日剧单排名高/飞书「上新剧集」"
                         "高推广为优先信号；养号组 DramaWave 近一周（≤7天）新剧再提权（⭐）；弃用组以近3日新剧为主"),
            },
            "yc_group": {
                "group": YC_GROUP,
                "threshold": PROMO_HOT,
                "rows": sum(1 for r in rows if base_group(r["group"]) == YC_GROUP),
                "hot_rows": sum(1 for r in rows if base_group(r["group"]) == YC_GROUP and r.get("yc_hot")),
                "rule": "YC新剧组：飞书 YC 表推广达人数>=1000 的剧优先，按推广人数降序",
            },
        },
        "dash": {
            "generated": dash.get("generated"),
            "degraded": bool(dash.get("_degraded")),
            "stale": bool(dash.get("_stale")),
            "yesterday": _totals(dash.get("yesterday")),
            "today": _totals(dash.get("today_data")),
            "team_generated": team.get("generated"),
            "team_degraded": bool(team.get("_degraded")),
            "team_stale": bool(team.get("_stale")),
            "team_live_api": bool(team.get("_live_api")),
            "team_reason": team.get("_degraded_reason") or "",
            "team_yesterday": _totals(team.get("yesterday")),
            "team_today": _totals(team.get("today_data")),
        },
    }
    return {"summary": summary, "rows": rows}


def _today_iso() -> str:
    return datetime.date.today().isoformat()


def _week_ago(days: int = 6) -> str:
    d = datetime.date.today() - datetime.timedelta(days=days)
    return d.strftime("%m-%d")


def _totals(day) -> dict:
    """看板单日汇总；totals 缺失/为空时按当日剧目明细聚合，杜绝 null 单 / ¥0。"""
    if not day:
        return {}
    t = dict(day.get("totals") or {})
    dramas = day.get("dramas") or []
    cnt = t.get("order_count")
    if cnt is None:
        cnt = sum(int(x.get("order_count") or 0) for x in dramas)
    amt = t.get("sum_order_amount")
    if amt is None or float(amt or 0) == 0:
        amt = sum(float(x.get("sum_order_amount") or 0) for x in dramas)
    return {"date": day.get("date"), "order_count": int(cnt or 0),
            "amount": round(float(amt or 0), 2), "dramas": len(dramas)}


def _score(c) -> float:
    s = 0.0
    if c["rank"]:
        s += max(0, 12 - c["rank"])
    if c["notes"]:
        s += 2
    # v1.9.0：高推广人数剧（>=1000）加权；5000+/3000+/2000+ 逐级再加。
    pro = int(c.get("promoter") or 0)
    if G.promo_hot(pro):
        s += 4
        s += 0.5 * sum(1 for edge, _ in G.PROMO_TIERS
                      if edge > G.PROMO_THOUSAND and pro >= edge)
    if c["type"] == "新剧":
        s += 3
    if c["type"] == "爆款":
        s += 5
    o = c.get("orders") or {}
    if o.get("count"):
        s += min(8, 2 + o["count"])
        if not any(x["eps"] > 0 for x in c.get("stock") or []):
            s += 4
    y = c.get("y_order") or {}
    if y.get("count"):
        s += min(6, y["count"] * 2)
    # 近3天条均订单榜命中剧额外加权（订单数 + 条均金额）
    o3 = int(c.get("rank3_orders") or 0)
    if o3 > 0:
        s += min(10, 3 + o3 * 0.8 + float(c.get("rank3_avg") or 0) * 2)
    # v2.2.0：热门组「自己 + 二组 + 三组」近3日出单多的剧加权
    h3 = int(c.get("hot3_orders") or 0)
    if h3 > 0:
        s += min(12, 4 + h3 * 1.5)
    # 飞书「上新剧集」表新剧加权
    if c.get("feishu_new"):
        s += 2
    if c.get("dep3_new"):
        s += 2
    if any(x["eps"] > 0 for x in c.get("stock") or []):
        s -= 3
    if c.get("moved"):
        s -= 5
    return round(s, 1)


def _fits(c) -> dict:
    """每部剧对各发布组的适配度（0-6），0 表示不适配。

    口径：题材决定主组；爆款/过千进热门；验证过（出单/过千）进潜力；
    长剧(>=55集)进弃用组走量；男频/男同/系统/校园进养号。
    """
    t = set(c.get("tags") or [])
    ep = int(c.get("ep") or 0)
    pro = int(c.get("promoter") or 0)
    oc = int((c.get("orders") or {}).get("count") or 0)
    typ = c.get("type")
    female = any(x in t for x in ("女频", "豪门/总裁", "ABO/狼人", "黑帮/犯罪",
                                  "校园/体育", "娱乐圈/竞技", "穿越/系统/重生"))
    male = any(x in t for x in ("男频", "男同"))
    f = {}
    if "人外/奇幻" in t:
        f["人外/奇幻"] = 5
    if female:
        f["女频"] = 6 if "豪门/总裁" in t else 5
    if typ == "爆款" or G.promo_hot(pro):
        f["热门"] = 6 if typ == "爆款" else 5
    if oc >= 3:
        f["热门"] = max(f.get("热门", 0), 5)
    if G.promo_hot(pro) or oc > 0:
        f["潜力"] = 4 if female else 3
    elif female and 40 <= ep <= 80:
        f["潜力"] = 2
    if ep >= 55:
        f["弃用组"] = 4 if ep >= 60 else 3
    if male or "穿越/系统/重生" in t:
        f["养号"] = 5
    if "校园/体育" in t:
        f["养号"] = max(f.get("养号", 0), 4)
    return f


def _signal(r, ctx) -> int:
    """优先级信号（v2.2.0 按组口径）：
    0=各组第一优先（热门三源近3日出单 / 潜力近3天订单榜 / 养号新剧层 / 弃用近3天上新）
      ＞ 1=看板前一日出单多 ＞ 2=个人出单多 ＞ 3=其他"""
    c = r["_c"]
    gb = base_group(r.get("group") or "")
    has_stock = any(x["eps"] > 0 for x in c.get("stock") or [])
    o = (c.get("orders") or {}).get("count") or 0
    y = (c.get("y_order") or {}).get("count") or 0
    srcs = c.get("src") or []
    daily_rank = c["rank"] if (c["rank"] and "每日剧单" in srcs) else 0
    if gb == HOT_GROUP and int(c.get("hot3_orders") or 0) > 0:
        return 0
    if gb == NURSERY_GROUP and _is_recent7(c):
        return 0
    if gb in NEW_FIRST_GROUPS and gb != NURSERY_GROUP and _is_recent(c):
        return 0
    if gb == DEPRECATED_GROUP and c.get("dep3_new"):
        return 0
    if int(c.get("rank3_orders") or 0) > 0:
        return 0
    if (daily_rank and daily_rank <= 5) or (daily_rank and c.get("notes")):
        return 0
    if y >= 2:
        return 1
    if o >= 10 or (not has_stock and o > 0):
        return 2
    # 高推广人数剧（>=1000）即使无出单也进「个人出单多」信号档，排序前置
    if G.promo_hot(c.get("promoter")):
        return 2
    return 3


def _sig_text(r) -> str:
    """最高信号档按组显示，避免把热门组的三源出单误标成新剧优先。"""
    if r.get("_sig") != 0:
        return {1: "看板前日出单多", 2: "个人出单多"}.get(r.get("_sig"), "")
    gb = base_group(r.get("group") or "")
    if gb == HOT_GROUP:
        return "🔥近3日三源出单多"
    if gb == DEPRECATED_GROUP and r.get("dep3_new"):
        return "🆕近3天上新新剧优先"
    if gb == NURSERY_GROUP and r.get("is_new7"):
        return "🆕近7日新剧优先"
    if gb in NEW_FIRST_GROUPS and gb != NURSERY_GROUP and r.get("is_new"):
        return "新剧优先"
    return "📈近3天订单榜/剧单排名高（关注备注）"


SIG_TEXT = {0: "新剧优先/近3天订单榜/剧单排名高（关注备注）", 1: "看板前日出单多", 2: "个人出单多"}


def _priority(r, ctx) -> str:
    c = r["_c"]
    sig = r["_sig"]
    # 高：每日剧单排名高（关注备注）；中：看板前日出单多 / 个人出单多（及热门推广、新剧爆款）
    if sig <= 2:
        return "高" if sig == 0 else "中"
    if G.promo_hot(c.get("promoter")) or c["type"] in ("新剧", "爆款"):
        return "中"
    return "低"


def _row(g, c, ctx) -> dict:
    f0 = c.get("_focus") or _focus_flags(c)
    return {
        "group": g["name"], "group_pages": g["pages"], "group_eps": g["eps"],
        "name": c["name"], "pub": c["pub"] or "—",
        "type": c["type"], "type_why": c["type_why"],
        "tags": c["tags"], "theater": c["theater"] or "—",
        "promoter": c["promoter"] if c["promoter"] is not None else "—",
        "promo_hot": bool(c.get("promo_hot")),
        "promo_tier": c.get("promo_tier") or "",
        "promo_src": c.get("promo_src") or "",
        "yc_promo": int(c.get("yc_promo") or 0),
        "yc_hot": bool(c.get("yc_hot")),
        "feishu_new": bool(c.get("feishu_new")),
        "feishu_new_week": c.get("feishu_new_week") or "",
        "dramawave": _is_dramawave(c),
        "is_new": _is_recent(c),
        "is_new7": _is_recent7(c),
        "dw_recent": _is_dw_recent(c),
        "focus_hit": bool(c.get("focus_hit")),
        "focus_rank3": bool(f0.get("focus_rank3")),
        "focus_daily": bool(f0.get("focus_daily")),
        "focus_daily_rank": int(f0.get("focus_daily_rank") or 0),
        "focus_feishu": bool(f0.get("focus_feishu")),
        "ep": c.get("ep") or "—", "src": c["src"],
        "_c": c, "_score": c["score"],
        "orders": (c.get("orders") or {}).get("count") or 0,
        "order_amount": round(float((c.get("orders") or {}).get("amount") or 0), 2),
        "order_groups": (c.get("orders") or {}).get("groups") or [],
        "y_order": (c.get("y_order") or {}).get("count") or 0,
        "hot3_orders": int(c.get("hot3_orders") or 0),
        "hot3_amount": float(c.get("hot3_amount") or 0),
        "hot3_self": int(c.get("hot3_self") or 0),
        "hot3_dash2": int(c.get("hot3_dash2") or 0),
        "hot3_dash3": int(c.get("hot3_dash3") or 0),
        "dep3_new": bool(c.get("dep3_new")),
        "rank3_orders": int(c.get("rank3_orders") or 0),
        "rank3_amount": float(c.get("rank3_amount") or 0),
        "rank3_avg": float(c.get("rank3_avg") or 0),
        "rank3_posts": int(c.get("rank3_posts") or 0),
        "rank3_rank": int(c.get("rank3_rank") or 0),
        "rank3_table": c.get("rank3_table") or "",
    }


def _reason(r, ctx) -> str:
    c = r["_c"]
    parts = []
    gb = base_group(r["group"])
    sig_text = _sig_text(r)
    if sig_text:
        parts.append(sig_text)
    if gb == HOT_GROUP and r.get("hot3_orders"):
        parts.append("三源近3日 %d 单 ¥%.2f（自己 %d / 二组 %d / 三组 %d）" % (
            r["hot3_orders"], r["hot3_amount"],
            r["hot3_self"], r["hot3_dash2"], r["hot3_dash3"]))
    if r.get("rank3_orders"):
        parts.append("📈近3天订单榜 #%d（%d 单 ¥%.2f，条均 ¥%.4f）" % (
            r.get("rank3_rank") or 0, r["rank3_orders"],
            r["rank3_amount"], r["rank3_avg"]))
    # v2.2.0：各组专属理由标注
    if gb == DEPRECATED_GROUP and r.get("dep3_new") and r.get("feishu_new"):
        parts.append("📌飞书上新剧")
    # v2.2.1：养号/弃用组近7日新剧的优先信号标注（近3天订单榜已由上方 📈 行标注）
    if gb in (NURSERY_GROUP, DEPRECATED_GROUP):
        if r.get("focus_daily"):
            parts.append("📋每日剧单 #%d 排名高" % r["focus_daily_rank"])
        if r.get("focus_feishu"):
            parts.append("📌飞书「上新剧集」高推广 %d" % int(r.get("yc_promo") or 0))
        if r.get("focus_hit") and r.get("is_new7") and not r.get("dw_recent"):
            parts.append("🆕近7日新剧·优先信号命中")
    if gb in NEW_FIRST_GROUPS and r.get("dw_recent"):
        parts.append("⭐DramaWave 近一周新剧优先")
    if gb == YC_GROUP and r.get("yc_hot"):
        parts.append("🎯飞书高推广 %d（上千优先）" % r["yc_promo"])
    if c.get("natural_group") == base_group(r["group"]):
        parts.append("归组 %s（题材对口）" % r["group"])
    elif c.get("moved"):
        parts.append("归组 %s（补该组缺口）" % r["group"])
    else:
        parts.append("归组 %s（体量/热度适配）" % r["group"])
    src = "、".join(r["src"][:3])
    head = "来源 %s" % src
    if c["rank"]:
        head += " #%d" % c["rank"]
    parts.append(head)
    meta = []
    if r["ep"] and r["ep"] != "—":
        meta.append("%s 集" % r["ep"])
    if r["promoter"] != "—":
        if r.get("promo_hot"):
            meta.append("🎯高推广 %s（%s，%s）" % (
                r["promoter"], r.get("promo_tier") or "1000+",
                r.get("promo_src") or "广场"))
        else:
            meta.append("推广 %s" % r["promoter"])
    if c["pub"]:
        meta.append("上线 %s" % c["pub"])
    if meta:
        parts.append("，".join(meta))
    if r["order_amount"] or r["orders"]:
        gs = "/".join(r["order_groups"][:2]) or "—"
        parts.append("已出单 %d 单 ¥%.2f（%s）" % (r["orders"], r["order_amount"], gs))
    if r["y_order"]:
        parts.append("昨日看板 %d 单" % r["y_order"])
    stock_g = [x for x in c.get("stock") or [] if x["eps"] > 0]
    if stock_g:
        parts.append("已有素材 %s" % "、".join("%s %d集" % (x["group"], x["eps"]) for x in stock_g[:2]))
    elif c.get("stock"):
        parts.append("在库但集数已用完")
    else:
        parts.append("无素材")
    if c["notes"]:
        parts.append("备注：%s" % "；".join(c["notes"])[:60])
    tight = next((g for g in (ctx.get("groups") or []) if g["name"] == r["group"]), None)
    if tight:
        parts.append("该组 %d 主页/%d 集（%s 集/页）" %
                     (tight["pages"], tight["eps"], tight["per_page"]))
    return "；".join(parts)


# ---------------------------------------------------------------- Mode B
def assign(ctx, names: list, log=print) -> dict:
    pidx = _plaza_index(ctx.get("plaza") or {})
    lidx = _lib_index(ctx)
    groups = [g for g in (ctx.get("groups") or []) if g["name"] not in ISOLATED]
    tight = {base_group(g["name"]): (g["per_page"], g["eps"], g["pages"]) for g in groups}
    # v1.9.0：高推广人数剧口径（飞书 YC 表优先、广场回落），与推荐/找新剧一致
    fpromo = G.feishu_promo_index((ctx.get("feishu") or {}).get("yc_new") or [])
    rows, unresolved = [], []

    for raw in names:
        name = (raw or "").strip().strip("、,，;；")
        if not name:
            continue
        hits = pidx.get(G.n3(name))
        if not hits:
            # 逐个剧场搜索；只保留同名/高相似结果，避免串剧
            from difflib import SequenceMatcher
            qk = G.n3(name)
            for en, app in G.THEATERS:
                for q in (name, name.replace("\u2019", "'"), name[:30]):
                    try:
                        found = ctx["_mcp"].search_drama(q, app)
                    except Exception:
                        found = []
                    keep = []
                    for x in found or []:
                        tk = G.n3(x.get("title"))
                        if not tk:
                            continue
                        sim = SequenceMatcher(None, qk, tk).ratio()
                        if tk == qk or qk in tk or tk in qk or sim >= 0.86:
                            keep.append({"title": x.get("title"), "app": app,
                                         "promoter": int(x.get("promoter_number") or 0),
                                         "pub": (x.get("publish_at") or "")[:10],
                                         "tag": x.get("sort_tag") or "",
                                         "ep": x.get("episode_count") or 0,
                                         "income": 0, "exact": tk == qk, "sim": sim})
                    if keep:
                        exact = [k for k in keep if k["exact"]]
                        hits = exact or keep
                        break
                if hits:
                    break
            if hits:
                hits.sort(key=lambda h: (h.get("exact", False), h["sim"], h["promoter"]),
                          reverse=True)
        if not hits:
            unresolved.append(name)
            rows.append({"name": name, "pub": "待上架（全剧场无收录）",
                         "type": "未上架", "type_why": "8 剧场精确+模糊均无记录",
                         "tags": G.genre_of(name), "theater": "—", "promoter": "—",
                         "group": G.suggest_group(G.genre_of(name), name),
                         "priority": "暂缓", "reason": "待上架：四源表与广场均无收录，上架后按真实数据复核",
                         "ep": "—"})
            continue
        best = _best(hits)
        # v1.9.0：推广人数取飞书 YC 表优先、广场回落（不改动 hits 内的其他字段）
        best = dict(best)
        pro, pro_src = G.promo_of(best.get("title") or name, best["promoter"], fpromo)
        best["promoter"] = pro
        tags = G.genre_of(name)
        typ, why = G.classify_type(best["pub"], best["promoter"], best["tag"])
        if "人外/奇幻" in tags:
            grp = "人外/奇幻"
        else:
            grp = "女频"   # 现实向组 11-30 已删（主页迁热门），现实向题材不再定向
        stock = lidx.get(G.n3(name)) or []
        stock_txt = ("已有素材 " + "、".join("%s %d集" % (x["group"], x["eps"])
                                       for x in stock if x["eps"] > 0)) if any(
            x["eps"] > 0 for x in stock) else ("在库但集数用完" if stock else "无素材")
        tp, eps, pages = tight.get(grp, (999, 0, 0))
        oc = int(((ctx.get("orders") or {}).get(G.n3(name)) or {}).get("count") or 0)
        used_up = bool(stock) and not any(x["eps"] > 0 for x in stock)
        if (G.promo_hot(best["promoter"]) or typ == "爆款") or (used_up and oc > 0):
            pri = "高"
        elif tp < 15 or typ == "新剧" or oc > 0:
            pri = "中"
        else:
            pri = "低"
        note = ""
        if best["promoter"] == 0 and best["pub"] >= _today_iso():
            note = "（广场推广计数为 0，可能为今日重新上架，历史推广需回看原上架日）"
        if G.promo_hot(best["promoter"]):
            note = (note + " " if note else "") + "🎯高推广 %d（%s，%s）" % (
                best["promoter"], G.promo_tier(best["promoter"]) or "1000+", pro_src or "广场")
        reason = "%s：%s；%s 集；%s；该组 %d 主页/%d 集（%s 集/页）%s" % (
            typ, why, best["ep"] or "—", stock_txt, pages, eps, tp, note)
        rows.append({"name": best["title"] or name, "pub": best["pub"] or "—",
                     "type": typ, "type_why": why, "tags": tags,
                     "theater": G.APP2NAME.get(best["app"], best["app"]),
                     "promoter": best["promoter"], "group": grp,
                     "promo_hot": G.promo_hot(best["promoter"]),
                     "promo_tier": G.promo_tier(best["promoter"]), "promo_src": pro_src,
                     "priority": pri, "reason": reason, "ep": best["ep"] or "—"})

    rows.sort(key=lambda r: ({"高": 0, "中": 1, "低": 2, "暂缓": 3}.get(r["priority"], 4),
                             tight.get(r["group"], (999,))[0] if isinstance(
                                 tight.get(r["group"]), tuple) else 999))
    return {"rows": rows, "unresolved": unresolved}
