# -*- coding: utf-8 -*-
"""找新剧引擎（v1.6.0 新增）。

独立于 scout.py 的「爆款切片」口径，按 drama-release-priority v4.5 的可自动化部分筛新剧：

- 新剧定义：剧目广场 publish_at 在 N 天窗口内（默认 14 天，允许 -1 天时区容差），
  并与出单库交叉——已有订单的剧是老剧，走复投，不参与新剧评选（skill Step 2 铁律）。
- 题材×剧场矩阵：131 天全量实测的「都剧场都题材均额/剧」；取命中题材最高的两个求和，
  再按剧场均值归一，用饱和曲线 L2=100*(1-e^(-rel/200)) 转 0-100 分（避免极端值压扁全批）。
- 双口径 RPM：本地 MCP 订单无曝光字段，不能算 RPM(仅归因)，只给剧场 RPM 基线参考，
  并在报告里明确写局限——评估新剧效率需平台实测数据，不能把含长尾口径当收益预测。
- 一票否决：标题层 Reborn/Reincarnated/Second Chance/Back to/Rebirth 直接否决；
  简介命中只标「疑似重生（需人工核台词）」，不自动否决，避免误杀。
- 低价值剧场：dramawave（RPM 0.01）/ moboreels（客单 $1.4）默认砍，可用开关关闭。
- 官方热榜命中 +2 分并标 🔥，优先级：热榜 > 题材×剧场 > 平台客单 > 集数/锁点/分成。
- 台词层（55%）与 HSD 画面层（8%）需要本地视频 ASR/抽帧，工具只做元数据预筛，
  报告里明确写局限，人工判读后可回填原「找剧」页的六判据。

本模块不修改 scout/reco 的任何行为，仅在 app.py 注册新 API 后由新页签调用。
"""
from __future__ import annotations

import datetime as _dt
import math
import re

from . import genre as G
from . import scout as SC

# 131 天全量实测题材×剧场均额/剧（美元）。None = 该剧场该题材样本不足。
THEME_VALUES = {
    "wolf":        {"flickreels": 733, "yourchannel_drama": 36, "netshort": 21,  "kalostv": 0,   "stardusttv": 40},
    "billionaire": {"flickreels": 504, "yourchannel_drama": 27, "netshort": 57,  "kalostv": 24,  "stardusttv": 154},
    "divorce":     {"flickreels": 412, "yourchannel_drama": 49, "netshort": 1,   "kalostv": 0,   "stardusttv": 7},
    "baby":        {"flickreels": 308, "yourchannel_drama": 46, "netshort": 140, "kalostv": 27,  "stardusttv": 73},
    "royal":       {"flickreels": 271, "yourchannel_drama": 211, "netshort": 151, "kalostv": 83, "stardusttv": 23},
    "marriage":    {"flickreels": 209, "yourchannel_drama": 89, "netshort": 61,  "kalostv": 0,   "stardusttv": 24},
    "mafia":       {"flickreels": 197, "yourchannel_drama": 331, "netshort": 0,  "kalostv": 0,   "stardusttv": 76},
    "secret":      {"flickreels": 183, "yourchannel_drama": 48, "netshort": 184, "kalostv": 2,   "stardusttv": 0},
    "captive":     {"flickreels": 78,  "yourchannel_drama": 293, "netshort": 84, "kalostv": 0},
    "revenge":     {"flickreels": 13,  "yourchannel_drama": 130, "netshort": 488, "kalostv": 0},
    "reborn":      {"flickreels": 13,  "yourchannel_drama": 3,  "netshort": 0,  "kalostv": 0,   "stardusttv": 0},
    "vampire":     {"flickreels": 0,   "yourchannel_drama": 68, "netshort": 4,  "kalostv": 0,   "stardusttv": 0},
    "contract":    {"flickreels": 0,   "yourchannel_drama": 21, "netshort": 0,  "kalostv": 501},
    "youth":       {"flickreels": None, "yourchannel_drama": 64, "netshort": 12, "kalostv": 0},
    "poverty":     {"flickreels": None, "yourchannel_drama": 167, "netshort": 0, "kalostv": 0},
}
THEME_CN = {
    "wolf": "狼人", "billionaire": "富豪", "divorce": "离婚", "baby": "萌宝",
    "royal": "王族", "marriage": "婚姻", "mafia": "黑帮", "secret": "秘密",
    "captive": "虐恋", "revenge": "复仇", "reborn": "重生", "vampire": "吸血鬼",
    "contract": "契约", "youth": "青春", "poverty": "贫穷",
}
THEME_RE = {
    "wolf":        r"\b(wolf|werewolf|alpha|omega|pack|moon\s?born|luna)\b",
    "billionaire": r"\b(billionaire|billion|millionaire|tycoon|fortune|inherit|heir(ess)?)\b",
    "divorce":     r"\b(divorc(e|ed|ing)|sign(ed|s)? (the )?papers)\b",
    "baby":        r"\b(baby|pregnan|newborn|son|daughter|kid|children)\b",
    "royal":       r"\b(king|queen|prince|princess|throne|crown|royal|dragon)\b",
    "marriage":    r"\b(marriage|married|marry|wedding|bride|groom|husband|wife)\b",
    "mafia":       r"\b(mafia|don|bratva|gangster|crime|cartel|boss)\b",
    "secret":      r"\b(secret|hidden|truth|reveal|disguise|identity)\b",
    "captive":     r"\b(captive|captur|kidnap|imprison|forced|abused|trapped|slave)\b",
    "revenge":     r"\b(revenge|avenge|payback|get even|retaliat)\b",
    "reborn":      r"\b(reborn|reincarnat|past life|second chance|rebirth|all over again)\b",
    "vampire":     r"\b(vampire|immortal|bloodline)\b",
    "contract":    r"\b(contract|agreement|one.?night|deal)\b",
    "youth":       r"\b(college|school|academy|student|teen|high school|campus|football|basketball)\b",
    "poverty":     r"\b(poor|poverty|street|slum|servant|maid|housekeeper|rags)\b",
}
ZH2THEME = {
    "ABO/狼人": ["wolf"], "豪门/总裁": ["billionaire", "royal"],
    "黑帮/犯罪": ["mafia"], "校园/体育": ["youth"], "娱乐圈/竞技": ["youth"],
    "穿越/系统/重生": ["reborn"], "现实向": ["poverty", "divorce"],
}
# 剧场 RPM(仅归因,全量) 参考，用于排序权重与报告展示；本地无曝光字段，不参与打分。
THEATER_RPM = {"flickreels": 0.17, "yourchannel_drama": 0.26, "netshort": 0.14,
               "stardusttv": 0.14, "kalostv": 0.27, "dramawave": 0.01, "moboreels": 0.02}
LOW_VALUE = {"dramawave": "RPM 0.01（全量最低档）", "moboreels": "客单 $1.4、RPM 0.02"}
REBORN_RE = re.compile(
    r"\b(reborn|reincarnat(ed|ion)?|rebirth|past life|second chance|back to (the )?past|"
    r"all over again|in my last life|do it all over)\b", re.I)


def _baselines() -> dict:
    acc = {}
    for vals in THEME_VALUES.values():
        for app, v in vals.items():
            if v is not None:
                acc.setdefault(app, []).append(v)
    return {a: sum(v) / len(v) for a, v in acc.items() if v}


BASELINES = _baselines()


def _int(v) -> int:
    try:
        return int(v or 0)
    except Exception:
        return 0


def _float(v):
    try:
        f = float(v)
        return f if f > 0 else None
    except Exception:
        return None


def _pub_date(v):
    """返回 (age_days, YYYY-MM-DD)；无日期返回 (None, '')。"""
    s = G.fmt_pub(v)
    if not s:
        return None, ""
    try:
        d = _dt.date.fromisoformat(s)
    except Exception:
        return None, s
    return (_dt.date.today() - d).days, s


def _themes(name: str, desc: str, tags: list) -> list:
    blob = G.norm(name) + " " + G.norm((desc or "")[:1500])
    hits = [t for t, pat in THEME_RE.items() if re.search(pat, blob, re.I)]
    for zh in (tags or []):
        for en in ZH2THEME.get(zh, []):
            if en not in hits:
                hits.append(en)
    return hits


def _l2(app: str, themes: list) -> tuple:
    """题材×剧场变现分：取最高两个题材均额求和，按剧场均值归一后走饱和曲线。"""
    vals = sorted(((THEME_VALUES.get(t) or {}).get(app) or 0) for t in themes)[::-1]
    raw = sum(vals[:2])
    base = BASELINES.get(app) or 100.0
    rel = raw / base * 100.0
    score = 100.0 * (1.0 - math.exp(-rel / 200.0))
    return round(score, 1), raw, round(rel, 1)


def _action(grade: str) -> str:
    return {"S": "首发 3-5 万曝光", "A": "次发测水 1-2 万",
            "B+": "小量测", "放弃": "不投"}.get(grade, "不投")


def find_new(ctx: dict, params: dict | None = None) -> dict:
    """从已拉取的 context 里筛新剧。返回 {"rows": [...], "meta": {...}}。"""
    p = params or {}
    plaza = ctx.get("plaza") or {}
    orders = ctx.get("orders") or {}
    try:
        days = max(3, min(90, int(p.get("days") or 14)))
    except Exception:
        days = 14
    only_en = bool(p.get("only_english", True))
    exclude_ordered = bool(p.get("exclude_ordered", True))
    reborn_veto = bool(p.get("reborn_veto", True))
    low_value_out = bool(p.get("low_value_out", True))
    want_app = (p.get("theater") or "all").strip()
    min_grade = (p.get("min_grade") or "all").strip()
    from . import hotlist as H
    hkeys = H.hot_keys(ctx.get("hotlist"))
    hl = ctx.get("hotlist") or {}
    meta = {
        "days": days, "only_english": only_en, "exclude_ordered": exclude_ordered,
        "reborn_veto": reborn_veto, "low_value_out": low_value_out,
        "theater": want_app, "min_grade": min_grade,
        "theaters": {}, "errors": list(ctx.get("errors") or []),
        "hotlist_count": len(hkeys), "hotlist_generated": hl.get("generated"),
        "hotlist_degraded": bool(hl.get("degraded")),
        "dropped_lang": 0, "dropped_nodate": 0, "dropped_old": 0,
        "dropped_future": 0, "dropped_low_value": 0, "dropped_theater": 0,
        "dup_merged": 0, "excluded": [], "republish": [], "reborn_vetoed": [],
        "matrix_source": "drama-release-priority v4.5 / 131 天全量 5,895 部",
        "rpm_note": "本地订单无曝光字段，无法计算 RPM(仅归因)；剧场 RPM 仅作参考基线，不能当收益预测",
    }

    # 1) 跨剧场去重：同一剧取上线时间最新的平台（新剧口径），并列时取客单更高的。
    best = {}
    for app, rows in plaza.items():
        meta["theaters"][G.APP2NAME.get(app, app)] = len(rows or [])
        for r in rows or []:
            name = (r.get("title") or "").strip()
            if len(name) < 3:
                continue
            if only_en and str(r.get("language") or "") not in ("", "2"):
                meta["dropped_lang"] += 1
                continue
            k = G.n3(name)
            if not k:
                continue
            age, pub = _pub_date(r.get("publish_at"))
            cand = {"name": name, "app": app, "raw": r, "age": age, "pub": pub, "also_on": []}
            prev = best.get(k)
            if prev is None:
                best[k] = cand
                continue
            meta["dup_merged"] += 1
            cand_rank = (-(cand["age"] if cand["age"] is not None else 999),
                         -SC.RPC_ANCHOR.get(cand["app"], 30.0))
            prev_rank = (-(prev["age"] if prev["age"] is not None else 999),
                         -SC.RPC_ANCHOR.get(prev["app"], 30.0))
            keep, other = (cand, prev) if cand_rank > prev_rank else (prev, cand)
            if other["app"] not in keep["also_on"]:
                keep["also_on"].append(other["app"])
            keep["also_on"] += [a for a in other["also_on"] if a not in keep["also_on"]]
            # 保留其他平台更新的上线日期，避免误判新剧
            if keep["age"] is None and other["age"] is not None:
                keep["age"], keep["pub"] = other["age"], other["pub"]
            elif (keep["age"] is not None and other["age"] is not None
                  and other["age"] < keep["age"]):
                keep["age"], keep["pub"] = other["age"], other["pub"]
            best[k] = keep

    # 2) 新剧筛选 + 硬排除
    cands = []
    for k, c in best.items():
        app = c["app"]
        if app in SC.HARD_EXCLUDE:
            meta["excluded"].append({"name": c["name"], "app": app,
                                     "reason": SC.HARD_EXCLUDE[app]})
            continue
        if low_value_out and app in LOW_VALUE:
            meta["dropped_low_value"] += 1
            continue
        if want_app != "all" and app != want_app:
            meta["dropped_theater"] += 1
            continue
        if c["age"] is None:
            meta["dropped_nodate"] += 1
            continue
        if c["age"] < -1:
            meta["dropped_future"] += 1
            continue
        if c["age"] > days:
            meta["dropped_old"] += 1
            continue
        o = orders.get(k) or {}
        oc = _int(o.get("count"))
        if exclude_ordered and oc > 0:
            meta["republish"].append({"name": c["name"],
                                      "theater": G.APP2NAME.get(app, app),
                                      "orders": oc, "amount": round(float(o.get("amount") or 0), 2)})
            continue
        c["orders"] = oc
        c["order_amount"] = round(float(o.get("amount") or 0), 2)
        cands.append(c)

    # 3) 逐部评分
    rows = []
    for c in cands:
        r, name, app = c["raw"], c["name"], c["app"]
        desc = r.get("description") or ""
        tags = G.genre_of(name, summary=desc)   # 复用现有双口径题材映射，简介辅助判读
        themes = _themes(name, desc, tags)
        l2, l2_raw, l2_rel = _l2(app, themes)
        hot = G.n3(name) in hkeys
        reborn_title = bool(REBORN_RE.search(name))
        reborn_desc = bool(REBORN_RE.search(desc[:1500])) and not reborn_title
        if reborn_title and reborn_veto:
            meta["reborn_vetoed"].append({"name": name, "evidence": "标题命中重生关键词"})
            continue
        ep = _int(r.get("episode_count"))
        lock = _int(r.get("locked_point")) or None
        share = _float(r.get("share_rate"))
        pro = _int(r.get("promoter_number"))
        loss, loss_hit = SC._first_person_loss(desc)
        bl = SC._is_bl(tags, name, desc)

        pts, notes = 0.0, []
        if hot:
            pts += 2.0
            notes.append("🔥官方热榜 +2")
        p_pts, p_note = SC._PLATFORM_PTS.get(app, (1.0, "平台客单未标定"))
        pts += p_pts
        notes.append("平台 %s" % p_note)
        pts += min(3.0, l2 / 100.0 * 3.0)
        notes.append("题材×剧场 %s：%.0f 分（%s）" % (
            G.APP2NAME.get(app, app), l2,
            "、".join("%s %d" % (THEME_CN.get(t, t), (THEME_VALUES.get(t) or {}).get(app) or 0)
                     for t in themes[:3]) or "未命中矩阵题材"))
        if ep >= 60:
            pts += 2.0
            notes.append("集数 %d（≥60）" % ep)
        elif ep >= 40:
            pts += 1.0
            notes.append("集数 %d（40+）" % ep)
        if lock is not None and 5 <= lock <= 12:
            pts += 1.0
            notes.append("锁点 %d（主流付费位）" % lock)
        if share is not None and share >= 65:
            pts += 1.0
            notes.append("分成 %.0f%%" % share)
        if loss_hit:
            pts += 2.0
            notes.append("第一人称被夺「%s」" % loss)
        if pro > 1000:
            pts += 1.0
            notes.append("推广 %d" % pro)
        if reborn_desc:
            notes.append("⚠简介疑似重生，需人工核台词（未自动否决）")
        if c["orders"]:
            notes.append("已出单 %d 单（复投口径，不参与新剧）" % c["orders"])

        score = round(min(12.0, max(0.0, pts)), 1)
        grade = "S" if score >= 8 else ("A" if score >= 6 else ("B+" if score >= 4 else "放弃"))
        theme_cn = [THEME_CN.get(t, t) for t in themes[:2]]
        hook = "被夺「%s」" % loss if loss_hit else ("题材 " + "、".join(theme_cn) if theme_cn else "—")
        row = {
            "name": name, "app": app, "theater": G.APP2NAME.get(app, app),
            "pub": c["pub"], "age_days": c["age"], "type": "新剧" if c["age"] <= 7 else "近期上线",
            "tags": tags, "themes": [THEME_CN.get(t, t) for t in themes[:4]],
            "l2": l2, "l2_raw": l2_raw, "l2_rel": l2_rel,
            "rpm_ref": THEATER_RPM.get(app), "rpc": SC.RPC_ANCHOR.get(app),
            "hot": hot, "bl": bl, "reborn_flag": reborn_title or reborn_desc,
            "ep": ep or None, "lock": lock, "share": share, "promoter": pro or None,
            "score": score, "grade": grade, "action": _action(grade),
            "grade_why": "元数据预评分 %s（题材×剧场 %s；RPM 口径见报告局限）" % (
                score, l2),
            "hook": hook,
            "orders": c["orders"], "order_amount": c["order_amount"],
            "also_on": [G.APP2NAME.get(a, a) for a in c["also_on"]],
            "notes": notes,
        }
        rows.append(row)

    # 4) 排序：等级 > 总分 > 题材变现分 > 热榜 > 客单 > 推广 > 上线新
    rows.sort(key=lambda x: (SC.GRADE_ORDER.get(x["grade"], 4), -x["score"], -x["l2"],
                             -(1 if x["hot"] else 0), -(x["rpc"] or 0),
                             -(x["promoter"] or 0), x["age_days"]))
    if min_grade in ("S", "A", "B+"):
        allow = {"S": ["S"], "A": ["S", "A"], "B+": ["S", "A", "B+"]}[min_grade]
        rows = [x for x in rows if x["grade"] in allow]
    for i, x in enumerate(rows, 1):
        x["rank"] = i
    meta["total"] = len(rows)
    meta["counts"] = SC._counts(rows)
    meta["excluded_names"] = [e["name"] for e in meta["excluded"]]
    return {"rows": rows, "meta": meta}


def report(res: dict) -> str:
    """新剧清单报告：按 drama-release-priority 的输出口径（S≤3、每部给曝光量、测水看哪个数）。"""
    rows = res.get("rows") or []
    m = res.get("meta") or {}
    c = m.get("counts") or {}
    L = []
    L.append("# 找新剧清单（131 天题材×剧场口径）")
    L.append("")
    L.append("口径：drama-release-priority v4.5 可自动化部分 · 新剧 = 上线 %s 天内且与出单库无交叉；"
             "题材×剧场矩阵取命中题材最高两个均额之和，饱和曲线归一；官方热榜命中 +2。"
             % (m.get("days") or 14))
    L.append("分级：元数据预评分 ≥8=S / 6-7=A / 4-5=B+ / <4=放弃。"
             "台词层（55%）与 HSD 画面层（8%）需本地 ASR/抽帧人工判读，未回填前只作预筛。")
    L.append("")
    L.append("## 一、数据结构与口径")
    L.append("")
    L.append("- 剧场：" + "、".join("%s %d" % (k, v) for k, v in (m.get("theaters") or {}).items()))
    L.append("- 新剧 %d 部：S %d · A %d · B+ %d · 放弃 %d；跨剧场去重 %d；非英文剔除 %d"
             % (m.get("total") or 0, c.get("S", 0), c.get("A", 0), c.get("B+", 0),
                c.get("放弃", 0), m.get("dup_merged") or 0, m.get("dropped_lang") or 0))
    L.append("- 过滤：超窗口 %d · 无上线日期 %d · 未来日期 %d · 低价值剧场 %d · "
             "老剧复投 %d · 重生标题否决 %d"
             % (m.get("dropped_old") or 0, m.get("dropped_nodate") or 0,
                m.get("dropped_future") or 0, m.get("dropped_low_value") or 0,
                len(m.get("republish") or []), len(m.get("reborn_vetoed") or [])))
    L.append("- 官方热榜：%d 部（生成 %s%s）"
             % (m.get("hotlist_count") or 0, m.get("hotlist_generated") or "—",
                "，沿用缓存" if m.get("hotlist_degraded") else ""))
    if m.get("republish"):
        L.append("- 复投不参与新剧评选：" + "；".join(
            "%s（%d 单 ¥%s）" % (x["name"], x["orders"], x["amount"])
            for x in m["republish"][:6]) + ("…等 %d 部" % len(m["republish"]) if len(m["republish"]) > 6 else ""))
    L.append("")
    L.append("## 二、首投建议（S 级最多 3 部）")
    L.append("")
    sel = [r for r in rows if r["grade"] == "S"]
    if not sel:
        L.append("无 S 级；按 A 级测水，不要硬拉曝光。")
    else:
        L.append("| 序 | 剧 | 剧场 | 上线 | 题材分 | 预评分 | 建议曝光 | 依据 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for r in sel[:3]:
            L.append("| %d | %s | %s | %s | %s | %s | %s | %s |" % (
                r["rank"], r["name"], r["theater"], r["pub"] or "—",
                r["l2"], r["score"], r["action"], "；".join(r["notes"][:3])))
        if len(sel) > 3:
            L.append("")
            L.append("其余 S 级备选：" + "、".join(x["name"] for x in sel[3:12])
                     + ("…等 %d 部" % (len(sel) - 3) if len(sel) > 12 else ""))
    L.append("")
    L.append("## 三、A 级（次发测水）")
    _table(L, [r for r in rows if r["grade"] == "A"], 20)
    L.append("## 四、B+ 备选（小量测）")
    _table(L, [r for r in rows if r["grade"] == "B+"], 15)
    L.append("## 五、一票否决与风险")
    L.append("")
    if m.get("reborn_vetoed"):
        L.append("- 重生标题否决 %d 部：" % len(m["reborn_vetoed"]) + "、".join(
            x["name"] for x in m["reborn_vetoed"][:10]))
        L.append("- ⚠ 标题正则拦不住漏检（历史 1207/1208 各漏 3/1 部 S 级），投放前仍须扫台词全文核上下文。")
    else:
        L.append("- 本次标题层未命中重生关键词；仍需人工核台词（历史有 S 级漏检）。")
    if m.get("dropped_low_value"):
        L.append("- 低价值剧场剔除 %d 部（dramawave RPM 0.01 / moboreels 客单 $1.4）。" % m["dropped_low_value"])
    L.append("")
    L.append("## 六、测水看什么 / 数据局限")
    L.append("")
    L.append("- 首发 S 级看 **RPM(仅归因) ≥ 0.4** 才加量；0.15-0.4 维持；< 0.05 停。客单价 < $10 不算成功。")
    L.append("- 新剧本身无长尾可借，两个 RPM 口径接近；但本地订单接口不带曝光字段，**无法计算 RPM**，"
             "报告里的剧场 RPM 只是 131 天全量基线参考，不能当收益预测。")
    L.append("- 题材×剧场矩阵含长尾单，绝对值偏高，**同剧场内相对排序可用**，不能跨剧场比绝对金额。")
    L.append("- 题材分最高 ≠ 能剪出料：画面 HSD 与台词钩子需人工判读正片（工具只做元数据预筛）。")
    L.append("- 广场的上线时间可能因平台重新上架被重置；未来日期按 -1 天容差纳入，异常请人工复核。")
    L.append("")
    return "\n".join(L)


def _table(L: list, rows: list, limit: int):
    if not rows:
        L.append("")
        L.append("无")
        L.append("")
        return
    L.append("")
    L.append("| 序 | 剧 | 剧场 | 上线 | 题材 | 题材分 | 预评分 | 建议曝光 | 依据 |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for r in rows[:limit]:
        L.append("| %d | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["rank"], r["name"], r["theater"], r["pub"] or "—",
            "、".join(r["themes"][:3]) or "—", r["l2"], r["score"],
            r["action"], "；".join(r["notes"][:2])))
    if len(rows) > limit:
        L.append("| …其余 %d 部 | | | | | | | | |" % (len(rows) - limit))
    L.append("")
