# -*- coding: utf-8 -*-
"""找剧引擎：从已拉取的多源数据里筛「适合做高光切片」的爆款潜质剧，S/A/B+ 分级。

v1.8.0 起叠加 drama-release-priority v4.7.3 口径（与 ④ 找新剧共享同一套函数，
题材层听 drama-release-priority 的 131 天 matrix_v2，切片层仍听 viral-drama-scout）：

- 题材×剧场变现层：接入 assets/matrix_v2.json 的 L2 饱和归一分（100×(1−e^(−l2_rel/200))），
  替换旧的「平台客单锚点 + genre 标签」粗口径；元信息/表格显示题材分与 rel。
- 官方热榜 + 飞书每日爆款剧单命中同样 +2（同一部不重复加），来源标 hot_src。
- 重生（v4.5.1）：只做风险标注、正常参排，不划掉不降级；保留旧口径开关（默认关）。
- NetShort 单独 S 线（v4.7.3）：12 分制等效 8.7，未达 S 记 A 且标「非 S 弃用」。
- 低价值剧场（dramawave/moboreels）：默认砍。
- 题材新鲜度（v4.7.2）：仅观察、不参与打分；变量发现（Step -1/-2）在报告开头给
  【今日变量发现】【自更新决定】两节——复用 newdrama 的实现，口径完全一致。

原有 viral-drama-scout v3.7 六判据内容主轴与全部交互/流程保持不变：

- 第一原则：只做高光切片，不做混剪——单点爆发、3 秒见冲突、脱离前情独立成立。
- 铁律 2（硬排除）：ReelShort 实测 0 单（4 部爆款剧单全零），直接砍。
- 铁律 4：HSD 只回答「有没有料可切」，不回答「能不能出单」；优先级 =
  官方热榜 > 平台 > 题材匹配 > HSD（v1.5 起纳入剧场官方热榜推荐剧单）。
- 官方热榜：FlickReels 等剧场官网推荐位/热榜剧单，命中 +2 分并标「🔥官方热榜」，
  与平台客单、题材匹配共同参与分级。
- 铁律 5（平台客单锚点）：YourChannel $63.5 / Playlet $63.2 / DramaBox $59.9 /
  StardustTV $47.4 / NetShort $20.9 / MoboReels $1.6 / ReelShort $0。
  平台决定客单，集数不作门槛（与客单无单调关系）。
- Step 3 元数据快筛：集数 ≥60 客单潜力（一级权重）、锁点 5-12 主流付费位、
  分成 ≥65% 优先、分成 <50% 且集数 <30 降级、简介第一人称被夺加分。
- Step 6 六判据评分：每条 0-2 分满分 12；≥8 S / 6-7 A / 4-5 B+ / <4 放弃；
  v1.5 起 S 级纯按分数线判定，取消「必须 YourChannel/Playlet/DramaBox」的平台限制。
- Step 5 BL 专项：BL 剧单独标注；YourChannel 的 BL 剧实测零单（平台错配警告）。
- Step 7 报告：固定六节结构（数据结构 / S 级 / A 级 / B+ / 放弃名单 / 数据局限）。

首帧钩子 / HSD / HCC 需要人工判读正片（本地抽帧流程在主对话完成），
工具负责预筛、评分汇总、分级与报告；人工判读结果经 apply_manual() 回填重新分级。
"""
from __future__ import annotations

import re

from . import genre as G
from .reco import _lib_index

# ---------------------------------------------------------------- 口径常量
RPC_ANCHOR = {                      # 平台客单锚点（铁律 5，实测均值 $）
    "yourchannel_drama": 63.5,
    "playlet": 63.2,
    "dramabox": 59.9,
    "stardusttv": 47.4,
    "netshort": 20.9,
    "moboreels": 1.6,
    "reelshort": 0.0,
}
HARD_EXCLUDE = {                    # 铁律 2 硬排除（命中即放弃，不进候选）
    "reelshort": "ReelShort 实测 0 单（4 部爆款剧单全零，含 3.1-4.5 万点击），铁律 2 直接砍",
}
# 平台计分（元数据快筛第 1 维）
_PLATFORM_PTS = {
    "yourchannel_drama": (2.0, "高客单平台（$63.5）"),
    "playlet": (2.0, "高客单平台（$63.2）"),
    "dramabox": (2.0, "高客单平台（$59.9）"),
    "stardusttv": (1.5, "中高客单平台（$47.4）"),
    "netshort": (1.0, "低客单平台（$20.9）"),
    "moboreels": (0.5, "极低客单平台（$1.6）"),
    # kalostv 未标定，按中位 1.0 计
}
# v1.5：S 级不再限定平台，任何剧场 ≥8 分都可评 S。
# 客单锚点仅作排序权重，不再作为 S 级准入门槛。
HOTLIST_BONUS = 2.0        # 命中剧场官方热榜加分
HOTLIST_NOTE = "🔥官方热榜"

CRIT_NAMES = ("首帧钩子", "高光密度HSD", "强符号", "第一人称处境", "颜值服化道", "情绪可闭合")

GRADE_ORDER = {"S": 0, "A": 1, "B+": 2, "放弃": 3}

# 第一人称被夺（「我」+ 具体被夺物）：高客单剧分水岭
_LOSS_RE = re.compile(
    r"\bmy (engagement ring|ring|company|baby|child|son|daughter|husband|wife|"
    r"fiancee?|inheritance|fortune|identity|throne|crown|memory|voice|life|family|"
    r"sister|brother|mother|father|title|place|seat|home|wedding|kids?)\b",
    re.I)
_LOSS_VERB_RE = re.compile(
    r"\b(I|she|he|they) (was|were|got|had been)? ?(stole[nt]?|snatch(ed)?|taken|"
    r"replaced|swapped|betrayed|dumped|rejected|abandoned|ruined|deceived|cheated)\b",
    re.I)

_BL_RE = re.compile(r"\bgay\b|\bMM\b|boys?[' ]? ?love|\bbl\b", re.I)


def _int(v) -> int:
    try:
        return int(v or 0)
    except Exception:
        return 0


def _float(v):
    try:
        f = float(v)
        return f if f > 0 else None      # 0/空 = 无数据，不参与判定
    except Exception:
        return None


def _first_person_loss(desc: str):
    """简介第一人称被夺检测，返回 (命中片段, 是否命中)。"""
    if not desc:
        return "", False
    m = _LOSS_RE.search(desc)
    if m:
        return m.group(0), True
    m = _LOSS_VERB_RE.search(desc)
    if m:
        return m.group(0), True
    return "", False


def _is_bl(tags: list, name: str, desc: str) -> bool:
    if "男同" in (tags or []):
        return True
    return bool(_BL_RE.search((name or "") + " " + (desc or "")[:200]))


# ---------------------------------------------------------------- 主流程
def scout(ctx, only_english: bool = True) -> dict:
    """从 ctx 的剧目广场 + 出单 + 素材库数据生成找剧清单。

    返回 {"rows": [...], "meta": {...}}。rows 按 等级 > 分数 > 客单 排序。
    """
    plaza = ctx.get("plaza") or {}
    orders = ctx.get("orders") or {}
    lidx = _lib_index(ctx)
    # v1.8.0：复用 ④ 找新剧的同口径函数（题材矩阵/飞书剧单/重生/新鲜度/变量发现），
    # 延迟 import 避免模块循环（newdrama 顶层 from . import scout as SC）。
    from . import newdrama as ND
    from . import hotlist as H
    hkeys = H.hot_keys(ctx.get("hotlist"))
    hl_info = ctx.get("hotlist") or {}
    fh = ND._feishu_hot(ctx)
    fresh = ND._freshness(ctx)
    meta = {"theaters": {}, "dropped_lang": 0, "excluded": [], "dup_merged": 0,
            "only_english": bool(only_english), "errors": list(ctx.get("errors") or []),
            "hotlist_count": len(hkeys), "hotlist_degraded": bool(hl_info.get("degraded")),
            "hotlist_generated": hl_info.get("generated"),
            "skill_version": "v4.7.3", "scout_version": "v1.8.0",
            "matrix_source": "drama-release-priority v4.7.3 / matrix_v2（20 剧场 × 15 题材，131 天全量）",
            "feishu_hot_total": fh.get("total") or 0, "feishu_hot_count": 0,
            "reborn_flagged": [], "dropped_low_value": 0,
            "netshort_non_s": 0, "netshort_s_line": ND.NETSHORT_S_LINE,
            "freshness_recent_days": ND.FRESH_DAYS}

    # 1) 收集 + 跨剧场去重（同一剧保留客单最高的平台，其余记 also_on）
    best = {}
    for app, rows in (plaza or {}).items():
        meta["theaters"][G.APP2NAME.get(app, app)] = len(rows or [])
        for r in rows or []:
            name = (r.get("title") or "").strip()
            if len(name) < 3:
                continue
            lang = str(r.get("language") or "")
            if only_english and lang and lang != "2":     # 2 = 英文
                meta["dropped_lang"] += 1
                continue
            k = G.n3(name)
            if not k:
                continue
            cand = {"name": name, "app": app, "raw": r, "also_on": []}
            prev = best.get(k)
            if prev is None:
                best[k] = cand
                continue
            meta["dup_merged"] += 1
            hi = RPC_ANCHOR.get(cand["app"], 30.0) >= RPC_ANCHOR.get(prev["app"], 30.0)
            keep, other = (cand, prev) if hi else (prev, cand)
            if other["app"] not in keep["also_on"]:
                keep["also_on"].append(other["app"])
            for a in other["also_on"]:
                if a not in keep["also_on"]:
                    keep["also_on"].append(a)
            best[k] = keep

    # 2) 硬排除（铁律 2）+ 低价值剧场（drama-release-priority v4.7.3）→ 放弃名单
    rows, excluded = [], []
    for k, c in best.items():
        if c["app"] in HARD_EXCLUDE:
            excluded.append({"name": c["name"], "app": c["app"],
                             "reason": HARD_EXCLUDE[c["app"]]})
            continue
        if c["app"] in ND.LOW_VALUE:
            meta["dropped_low_value"] += 1
            continue
        rows.append(c)

    # 3) 逐部快筛评分
    for c in rows:
        r = c["raw"]
        name = c["name"]
        app = c["app"]
        tags = G.genre_of(name, summary=(r.get("description") or ""))
        desc = r.get("description") or ""
        ep = _int(r.get("episode_count"))
        lock = _int(r.get("locked_point")) or None
        share = _float(r.get("share_rate"))
        pro = _int(r.get("promoter_number"))
        o = orders.get(G.n3(name)) or {}
        oc = _int(o.get("count"))
        bl = _is_bl(tags, name, desc)
        loss, loss_hit = _first_person_loss(desc)
        # v1.8.0：题材×剧场矩阵 L2（drama-release-priority v4.7.3 口径）
        themes = ND._themes(name, desc, tags)
        themes_sorted = sorted(themes, key=lambda t: -ND._tval(app, t))
        l2, l2_raw, l2_rel = ND._l2(app, themes)
        # 热榜：官方热榜 + 飞书每日爆款剧单（同一部不重复加，来源可追溯）
        hot_off = G.n3(name) in hkeys
        hot_fs = ND._feishu_hit(name, fh)
        hot = hot_off or hot_fs
        hot_src = [x for x, ok in (("官方热榜", hot_off), ("飞书剧单", hot_fs)) if ok]
        # 重生（v4.5.1）：只标注、不否决
        mt = ND.REBORN_RE.search(name)
        md = ND.REBORN_RE.search(desc[:1500]) if not mt else None
        reborn_ev = ("标题：" + mt.group(0)) if mt else (("简介：" + md.group(0)) if md else "")
        if reborn_ev:
            meta["reborn_flagged"].append({"name": name, "evidence": reborn_ev})

        pts, notes = 0.0, []
        if hot:
            pts += HOTLIST_BONUS
            notes.append(HOTLIST_NOTE + "（%s）" % "+".join(hot_src))
        p_pts, p_note = _PLATFORM_PTS.get(app, (1.0, "平台客单未标定"))
        pts += p_pts
        notes.append("平台 %s" % p_note)
        # 题材×剧场变现分（matrix_v2 饱和归一，占 3 分权重）
        pts += min(3.0, l2 / 100.0 * 3.0)
        notes.append("题材×剧场 %s：%.0f 分（%s）" % (
            G.APP2NAME.get(app, app), l2,
            "、".join("%s $%.0f" % (ND.THEME_CN.get(t, t), ND._tval(app, t))
                     for t in themes_sorted[:3]) or "未命中矩阵题材"))

        if ep >= 60:
            pts += 2.0
            notes.append("集数 %d（≥60 客单潜力一级权重）" % ep)
        elif ep >= 40:
            pts += 1.0
            notes.append("集数 %d（40+）" % ep)
        elif 0 < ep < 20:
            notes.append("集数 %d（短剧，引流向）" % ep)

        if lock is not None:
            if 5 <= lock <= 12:
                pts += 1.0
                notes.append("锁点 %d（主流付费位）" % lock)
            else:
                notes.append("锁点 %d（非主流付费位）" % lock)

        if share is not None:
            if share >= 65:
                pts += 1.0
                notes.append("分成 %.0f%%（≥65%% 优先）" % share)
            elif share < 50 and 0 < ep < 30:
                pts -= 1.0
                notes.append("分成 %.0f%% 且集数 %d<30（降级）" % (share, ep))
            else:
                notes.append("分成 %.0f%%" % share)

        if pro > 1000:
            pts += 1.0
            notes.append("推广 %d（>1000）" % pro)

        if loss_hit:
            pts += 2.0
            notes.append("简介第一人称被夺：「%s」" % loss)
        else:
            notes.append("简介未见第一人称被夺")

        if oc >= 3:
            pts += 2.0
            notes.append("已出单 %d 单（验证过）" % oc)
        elif oc >= 1:
            pts += 1.0
            notes.append("已出单 %d 单" % oc)

        if reborn_ev:
            notes.append("⚠重生风险标注（%s；v4.5.1 不否决，正常参排）" % reborn_ev)
        # 题材新鲜度（观察项，不加分）
        fresh_val, fresh_theme = None, ""
        if themes:
            ft = max(themes, key=lambda t: fresh.get(t) or 0)
            fv = fresh.get(ft)
            if fv:
                fresh_val, fresh_theme = fv, ft

        total = round(pts, 1)
        score = min(12.0, max(0.0, total))
        row = {
            "name": name, "app": app,
            "theater": G.APP2NAME.get(app, app),
            "rpc": RPC_ANCHOR.get(app),
            "ep": ep or None, "lock": lock, "share": share, "promoter": pro or None,
            "pub": (r.get("publish_at") or "")[:10],
            "tags": tags, "bl": bl, "hot": hot, "hot_src": hot_src,
            # v1.8.0 skill 口径新增字段
            "themes": [ND.THEME_CN.get(t, t) for t in themes_sorted[:4]],
            "l2": l2, "l2_raw": l2_raw, "l2_rel": l2_rel,
            "rpm_ref": ND.THEATER_RPM.get(app),
            "reborn_flag": bool(reborn_ev), "reborn_evidence": reborn_ev,
            "fresh": fresh_val, "fresh_theme": ND.THEME_CN.get(fresh_theme, fresh_theme) if fresh_theme else "",
            "crit": [None] * 6,          # 六判据人工分（None=未人工判读）
            "manual": False,
            "score": score,
            "loss": loss if loss_hit else "",
            "orders": oc,
            "order_amount": round(float(o.get("amount") or 0), 2),
            "also_on": [G.APP2NAME.get(a, a) for a in c["also_on"]],
            "notes": notes,
            "stock": [
                {"group": x["group"], "eps": x["eps"]}
                for x in (lidx.get(G.n3(name)) or []) if x["eps"] > 0][:3],
        }
        grade, why = ND._grade_new(score, app, hot)
        if app == "netshort" and grade != "S":
            notes.append("NetShort 非 S 弃用（v4.7.3：S 线等效 72→78，预评分至少 %.1f 才发布）"
                         % ND.NETSHORT_S_LINE)
        row["grade"], row["grade_why"] = grade, why
        row["action"] = ND._action(grade, app)
        row["hook"] = _hook(row)
        c["row"] = row

    # 4) 排序：等级 > 分数 > 题材分 > 热榜 > 客单 > 推广（与 ④ 找新剧同口径）
    out = [c["row"] for c in rows]
    out.sort(key=lambda x: (GRADE_ORDER.get(x["grade"], 4), -x["score"], -x.get("l2", 0),
                            -(1 if x.get("hot") else 0),
                            -(x["rpc"] or 0), -(x["promoter"] or 0)))
    for i, x in enumerate(out, 1):
        x["rank"] = i

    meta["total"] = len(out)
    meta["counts"] = _counts(out)
    meta["excluded"] = excluded
    meta["excluded_names"] = [e["name"] for e in excluded]
    meta["feishu_hot_count"] = sum(1 for x in out if "飞书剧单" in (x.get("hot_src") or []))
    meta["reborn_flagged_count"] = len(meta["reborn_flagged"])
    meta["netshort_non_s"] = sum(1 for x in out if x["app"] == "netshort" and x["grade"] != "S")
    meta["discovery"] = ND._discovery(ctx)
    return {"rows": out, "meta": meta}


def _counts(rows: list) -> dict:
    cnt = {"S": 0, "A": 0, "B+": 0, "放弃": 0}
    for r in rows:
        cnt[r["grade"]] = cnt.get(r["grade"], 0) + 1
    return cnt


def _grade(score: float, row: dict) -> tuple:
    """Step 6 分级（v1.5：S 级纯按分数线，不限平台）。"""
    if score >= 8:
        extra = " + 官方热榜" if row.get("hot") else ""
        return "S", "六判据 ≥8%s（S 级不设平台门槛）" % extra
    if score >= 6:
        return "A", "六判据 6-7"
    if score >= 4:
        return "B+", "六判据 4-5，备选"
    return "放弃", "六判据 <4，无爆款潜质"


def _hook(row: dict) -> str:
    """核心钩子列：第一人称被夺 > 题材。"""
    if row.get("loss"):
        return "被夺钩子「%s」" % row["loss"]
    return "题材 " + "、".join((row.get("tags") or [])[:2])


# ---------------------------------------------------------------- 人工六判据
def parse_manual_scores(text: str) -> tuple:
    """解析人工评分输入。

    每行：剧名 + 6 个 0-2 整数（首帧钩子 高光密度HSD 强符号 第一人称处境
    颜值服化道 情绪可闭合）。返回 (scores: {n3: [6]}, bad_lines: [str])。
    """
    scores, bad = {}, []
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        toks = ln.rsplit(None, 6)
        if len(toks) != 6 + 1:
            bad.append(ln)
            continue
        name, nums = toks[0], toks[1:]
        try:
            vals = [max(0, min(2, int(x))) for x in nums]
        except Exception:
            bad.append(ln)
            continue
        k = G.n3(name)
        if not k:
            bad.append(ln)
            continue
        scores[k] = vals
    return scores, bad


def apply_manual(res: dict, scores: dict) -> int:
    """把人工六判据分回填到找剧清单，按 v4.7.3 口径（含 NetShort S 线）重新分级排序。

    v1.8.0：改用 ND._grade_new 重判——否则 NetShort 非 S 剧回填后会被旧 _grade 误判回 S。
    """
    from . import newdrama as ND
    n = 0
    for r in res.get("rows") or []:
        sc = scores.get(G.n3(r["name"]))
        if not sc:
            continue
        r["crit"] = sc
        r["manual"] = True
        total = sum(sc)
        r["score"] = total
        grade, why = ND._grade_new(total, r.get("app", ""), bool(r.get("hot")))
        r["grade"], r["grade_why"] = grade, why
        r["action"] = ND._action(grade, r.get("app", ""))
        n += 1
    if n:
        rows = res["rows"]
        rows.sort(key=lambda x: (GRADE_ORDER.get(x["grade"], 4), -x["score"], -x.get("l2", 0),
                                 -(1 if x.get("hot") else 0),
                                 -(x["rpc"] or 0), -(x["promoter"] or 0)))
        for i, x in enumerate(rows, 1):
            x["rank"] = i
        res["meta"]["counts"] = _counts(rows)
        res["meta"]["manual_applied"] = (res["meta"].get("manual_applied") or 0) + n
        res["meta"]["netshort_non_s"] = sum(
            1 for x in rows if x.get("app") == "netshort" and x["grade"] != "S")
    return n


# ---------------------------------------------------------------- 报告（Step 7 简化版）
def report(res: dict) -> str:
    from . import newdrama as ND
    rows = res.get("rows") or []
    meta = res.get("meta") or {}
    cnt = meta.get("counts") or {}
    L = []
    L.append("# 找剧清单（高光切片向 · 叠加 drama-release-priority v4.7.3 口径）")
    L.append("")
    L.append("口径：内容可切性用 viral-drama-scout v3.7 六判据（首帧钩子/HSD/强符号/第一人称处境/颜值服化道/情绪可闭合，"
             "能剪出料）；题材×剧场变现层用 drama-release-priority v4.7.3 的 matrix_v2 饱和归一（能不能出单）——"
             "两层叠加、题材听 skill、切片听 viral-drama-scout。优先级 = 热榜（官方+飞书剧单）> 题材×剧场变现 > 平台 > HSD。")
    L.append("分级：六判据预评分 ≥8=S / 6-7=A / 4-5=B+ / <4=放弃；"
             "NetShort 单独 S 线 %.1f（等效 72→78），非 S 记 A 按「非 S 弃用」；"
             "重生仅风险标注、正常参排（v4.5.1）。" % ND.NETSHORT_S_LINE)
    L.append("")
    L += ND._discovery_md(meta)
    L.append("## 一、数据结构")
    L.append("")
    L.append("- 剧场广场：" + "、".join("%s %d" % (k, v) for k, v in (meta.get("theaters") or {}).items()))
    L.append("- 跨剧场去重合并 %d 部；非英文剔除 %d 部；硬排除（ReelShort）%d 部；低价值剧场砍 %d 部"
             % (meta.get("dup_merged") or 0, meta.get("dropped_lang") or 0,
                len(meta.get("excluded") or []), meta.get("dropped_low_value") or 0))
    L.append("- 官方热榜：命中 %d 部（生成 %s%s）；飞书每日爆款剧单：%d 个剧名、命中 %d 部"
             % (meta.get("hotlist_count") or 0, meta.get("hotlist_generated") or "—",
                "，沿用缓存" if meta.get("hotlist_degraded") else "",
                meta.get("feishu_hot_total") or 0, meta.get("feishu_hot_count") or 0))
    L.append("- 题材矩阵：%s" % (meta.get("matrix_source") or ""))
    L.append("- 重生标注 %d 部（v4.5.1 不否决）；NetShort 非 S 弃用 %d 部（S 线 %.1f）"
             % (meta.get("reborn_flagged_count") or 0, meta.get("netshort_non_s") or 0,
                meta.get("netshort_s_line") or ND.NETSHORT_S_LINE))
    L.append("- 进入筛选 %d 部：S %d · A %d · B+ %d · 放弃 %d"
             % (meta.get("total") or 0, cnt.get("S", 0), cnt.get("A", 0),
                cnt.get("B+", 0), cnt.get("放弃", 0)))
    if meta.get("manual_applied"):
        L.append("- 已人工回填六判据 %d 部（首帧钩子/HSD 需配合本地抽帧判读；NetShort 按单独 S 线重判）" % meta["manual_applied"])
    L.append("")
    L.append("## 二、S 级（立即切片，优先发）")
    _grade_table(L, rows, "S")
    L.append("## 三、A 级（次优先，验证后发 / 可换平台）")
    _grade_table(L, rows, "A")
    L.append("## 四、B+ 备选")
    _grade_table(L, rows, "B+")
    L.append("## 五、放弃名单")
    drop = [r for r in rows if r["grade"] == "放弃"]
    if meta.get("excluded"):
        L.append("")
        L.append("硬排除（铁律 2）：" + "；".join(
            "%s（%s，%s）" % (e["name"], G.APP2NAME.get(e["app"], e["app"]), e["reason"])
            for e in meta["excluded"][:8])
            + ("…等 %d 部" % len(meta["excluded"]) if len(meta["excluded"]) > 8 else ""))
    if drop:
        L.append("")
        L.append("| 剧 | 平台 | 分 | 理由 |")
        L.append("|---|---|---|---|")
        for r in drop[:30]:
            L.append("| %s | %s | %s | %s |" % (r["name"], r["theater"], r["score"], r["grade_why"]))
        if len(drop) > 30:
            L.append("| …其余 %d 部 | | | |" % (len(drop) - 30))
    if not drop and not meta.get("excluded"):
        L.append("")
        L.append("无")
    L.append("")
    L.append("## 六、数据局限")
    L.append("")
    L.append("- 工具预评分只覆盖元数据 + 题材×剧场矩阵（matrix_v2），首帧钩子/HSD/台词层（v4.7.3 占 55%）需人工判读正片（本地每 2 秒 1 帧抽帧 + ASR），未回填前等级仅按预评分。")
    L.append("- 双口径 RPM：本地订单无曝光字段，无法算 RPM(仅归因)；剧场 RPM 仅为全量参考基线，不能当收益预测，决策只用「仅归因」口径（skill 第一原则）。")
    L.append("- 出单为近 30 天 MCP 聚合口径，未剔除零单组流量、未做窗口对齐；与看板对比时注意窗口差异。")
    L.append("- 题材×剧场分用 131 天全量 matrix_v2（20 剧场 × 15 题材），命中题材 exp 前二和 / 剧场题材均值 ×100 走饱和曲线；不跨剧场比绝对金额。")
    L.append("- 平台客单为历史实测均值（铁律 5），新剧场未标定的一律按中位 $30 计；客单仅作排序权重，不作 S 级门槛。")
    L.append("- 热榜：官方热榜（FlickReels 等官网推荐位，失败沿用缓存）+ 飞书每日爆款剧单，命中同样 +2、同一部不重复加；历史爆款剧单（drama_teardown）本地无目录，未做历史验证。")
    L.append("- 广场的上线时间/推广人数可能因平台重新上架被重置。")
    L.append("")
    return "\n".join(L)


def _grade_table(L: list, rows: list, grade: str):
    sel = [r for r in rows if r["grade"] == grade]
    if not sel:
        L.append("")
        L.append("无")
        return
    L.append("")
    L.append("| 排序 | 剧 | 平台 | 题材分 | BL? | 集数 | 分成% | 推广 | 分 | 等级 | 建议 | 核心钩子 | 出单 | 依据 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in sel[:40]:
        L.append("| %d | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["rank"], r["name"], r["theater"],
            r.get("l2", "—"),
            ("是" + ("⚠YC错配" if r["app"] == "yourchannel_drama" else "")) if r["bl"] else "—",
            r["ep"] or "—",
            ("%.0f" % r["share"]) if r["share"] else "—",
            r["promoter"] or "—", r["score"], r["grade"], r.get("action", "—"), r["hook"],
            ("%d 单 ¥%s" % (r["orders"], r["order_amount"])) if r["orders"] else "—",
            "；".join(r["notes"][:4])))
    if len(sel) > 40:
        L.append("| …其余 %d 部 | | | | | | | | | | | | | |" % (len(sel) - 40))
    L.append("")
