# -*- coding: utf-8 -*-
"""找新剧引擎（v1.9.0，对齐 drama-release-priority v4.7.3）。

v1.9.0：接入飞书「YC 一周新剧」表（tblPbjDnpw1e1C8V）推广达人数，
高推广人数剧（>=1000，飞书表实测 Top 3% 头部信号）作为推荐倾向加权项，
与「按发布组推荐」共用 core.genre 的 promo_hot / promo_tier / feishu_promo_index / promo_of。

独立于 scout.py 的「爆款切片」口径，按 drama-release-priority 最新口径做可自动化的预筛：

- 新剧定义：剧目广场 publish_at 在 N 天窗口内（默认 14 天，允许 -1 天时区容差），
  并与出单库交叉——已有订单的剧是老剧，走复投，不参与新剧评选（skill Step 2 铁律）。
- 题材×剧场矩阵：assets/matrix_v2.json（20 剧场 × 15 题材，131 天全量），
  l2_rel = 命中题材 exp 前二和 ÷ 剧场题材 exp 均值 ×100，
  再用饱和曲线 L2 = 100×(1-e^(-l2_rel/200)) 转 0-100 分（避免极端值压扁全批）。
- 双口径 RPM：本地订单无曝光字段，不能算 RPM(仅归因)，只给剧场 RPM 基线参考，
  并在报告里明确写局限——评估新剧效率需平台实测数据，不能把含长尾口径当收益预测。
- 重生（v4.5.1 硬规则）：不再一票否决——标题/简介命中只做风险标注（reborn_flag + 证据），
  正常参排、不划掉不降级，投不投由用户定；保留旧口径开关 reborn_veto（默认关闭）。
- NetShort 单独 S 线（v4.7.3）：S 判定线 72→78，12 分制预评分等效 8.0→8.7；
  分数本身不改、其他等级线不变；未达 S 的 NetShort 记 A 并按「非 S 弃用」不发布。
- 题材新鲜度（v4.7.2）：新鲜度 = 题材在近期新剧中的占比 ÷ 全站近期剧占比（广场 publish_at
  口径近似）；只做观察信号，不参与打分（纪律：连续 3 天同向 + 人工确认才回写权重）。
- Step -1/-2（v4.6）：报告开头给【今日变量发现】【自更新决定】两节，用二组/三组看板逐日
  数据做近 7 天 vs 前 7 天对比；只发现信号、不自动改分。
- 低价值剧场：dramawave（RPM 0.01）/ moboreels（客单 $1.4）默认砍，可用开关关闭。
- 官方热榜命中 +2 分并标 🔥，排序：等级 > 预评分 > 题材分 > 热榜 > 高推广(≥1000) > 推广人数 > 客单 > 上线新。
- 高推广人数剧（v1.9.0）：飞书 YC 新剧表推广达人数优先、广场回落，≥1000 按头部门槛加权并前置排序。
- 飞书「每日爆款剧单」（v1.7.1，skill 2026-12-14 更新：坐标内置、授权打通）：每日剧单主表
  （NXNSbK2s…/tblRRpuSJYMYHPqE）里的剧名同样算热榜命中 +2（同一部不重复加），
  变量发现报告追加「榜上 vs 榜下」近 7 天交叉；历史爆款剧单（drama_teardown）本地无目录仍如实标注缺失。
- 台词层（55%）与 HSD 画面层（8%）需要本地视频 ASR/抽帧，工具只做元数据预筛，
  报告里明确写局限，人工判读后可用六判据回填重新分级。

本模块不修改 scout/reco 的任何行为，仅在 app.py 注册新 API 后由「④ 找新剧」页签调用。
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re

from . import genre as G
from . import scout as SC

# ---------------------------------------------------------------- 口径常量
# 12 分制元数据预评分分级线：S≥8.0 / A≥6 / B+≥4 / <4 放弃
S_LINE = 8.0
# v4.7.3 NetShort 单独 S 线：72→78，等效到 12 分制 = 8 × 78/72 ≈ 8.7。
# 只抬 S 判定线：分数本身不改、其余等级线不变；未达 S 的 NetShort 记 A 按「非 S 弃用」。
NETSHORT_S_LINE = 8.7

# 题材新鲜度（v4.7.2）：近期窗口（天）与样本门槛（全站该题材至少 N 部）
FRESH_DAYS = 14
FRESH_MIN_SAMPLE = 20

# 变量发现（v4.6 Step -1）：近 N 天 vs 前 N 天，单题材两窗各需 ≥ 8 单
DISC_DAYS = 7
DISC_MIN_ORDERS = 8

# 131 天全量实测题材×剧场均额/剧（美元，旧 5 剧场手抄表）——
# 仅在 matrix_v2.json 缺失时兜底；正常路径全部走 matrix_v2（20 剧场）。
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
    "Wolf": "狼人", "Billionaire": "富豪", "Divorce": "离婚", "Baby": "萌宝",
    "Royal": "王族/龙", "Marriage": "婚姻", "Mafia": "黑帮", "Secret": "秘密",
    "Captive": "虐恋/囚禁", "Revenge": "复仇", "Reborn": "重生",
    "Supernatural": "超自然/吸血鬼", "Youth": "青春", "Poverty": "贫穷", "Family": "家庭",
}
THEME_RE = {
    "Wolf":         r"\b(wolf|werewolf|alpha|omega|pack|moon\s?born|luna|lycan)\b",
    "Billionaire":  r"\b(billionaire|billion|millionaire|tycoon|fortune|inherit|heir(ess)?)\b",
    "Divorce":      r"\b(divorc(e|ed|ing)|sign(ed|s)? (the )?papers)\b",
    "Baby":         r"\b(baby|pregnan|newborn|son|daughter|kid|children)\b",
    "Royal":        r"\b(king|queen|prince|princess|throne|crown|royal|dragon)\b",
    "Marriage":     r"\b(marriage|married|marry|wedding|bride|groom|husband|wife|contract)\b",
    "Mafia":        r"\b(mafia|don|bratva|gangster|crime|cartel|boss)\b",
    "Secret":       r"\b(secret|hidden|truth|reveal|disguise|identity)\b",
    "Captive":      r"\b(captive|captur|kidnap|imprison|forced|abused|trapped|slave)\b",
    "Revenge":      r"\b(revenge|avenge|payback|get even|retaliat)\b",
    "Reborn":       r"\b(reborn|reincarnat|past life|second chance|rebirth|all over again)\b",
    "Supernatural": r"\b(vampire|immortal|bloodline|witch|demon|curse|mermaid|phoenix|magic)\b",
    "Youth":        r"\b(college|school|academy|student|teen|high school|campus|football|basketball)\b",
    "Poverty":      r"\b(poor|poverty|street|slum|servant|maid|housekeeper|rags)\b",
    "Family":       r"\b(family|mom|mother|father|parents?|sister|brother|grandma|aunt|uncle)\b",
}
ZH2THEME = {
    "ABO/狼人": ["Wolf"], "豪门/总裁": ["Billionaire", "Royal"],
    "黑帮/犯罪": ["Mafia"], "校园/体育": ["Youth"], "娱乐圈/竞技": ["Youth"],
    "穿越/系统/重生": ["Reborn"], "现实向": ["Poverty", "Divorce"],
    "人外/奇幻": ["Supernatural"],
}
# 旧兜底表 key（小写）到矩阵题材名
_OLDKEY = {"Wolf": "wolf", "Billionaire": "billionaire", "Divorce": "divorce",
           "Baby": "baby", "Royal": "royal", "Marriage": "marriage", "Mafia": "mafia",
           "Secret": "secret", "Captive": "captive", "Revenge": "revenge",
           "Reborn": "reborn", "Supernatural": "vampire", "Youth": "youth",
           "Poverty": "poverty"}
# ctx 的 app_id 与 matrix_v2 的键名差异
_MKEY = {"yourchannel_drama": "yourchannel"}

# 剧场 RPM(仅归因,全量) 参考，用于排序权重与报告展示；本地无曝光字段，不参与打分。
THEATER_RPM = {"flickreels": 0.17, "yourchannel_drama": 0.26, "netshort": 0.14,
               "stardusttv": 0.14, "kalostv": 0.27, "dramawave": 0.01, "moboreels": 0.02}
LOW_VALUE = {"dramawave": "RPM 0.01（全量最低档）", "moboreels": "客单 $1.4、RPM 0.03"}
REBORN_RE = re.compile(
    r"\b(reborn|reincarnat(ed|ion)?|rebirth|past life|second chance|back to (the )?past|"
    r"all over again|in my last life|do it all over)\b", re.I)


# ---------------------------------------------------------------- 矩阵加载
def _load_matrix() -> dict:
    """读 assets/matrix_v2.json（20 剧场 × 15 题材，131 天全量）。读不到返回 {}。"""
    p = os.path.join(G.base_dir(), "assets", "matrix_v2.json")
    try:
        m = json.load(open(p, encoding="utf-8"))
        if isinstance(m, dict) and m:
            return m
    except Exception:
        pass
    return {}


MATRIX = _load_matrix()


def _theme_means(matrix: dict) -> dict:
    """各剧场题材 exp 均值（正 exp 的题材，不含 _未识别），用于相对化。"""
    out = {}
    for app, m in (matrix or {}).items():
        vals = [v.get("exp", 0) for v in (m or {}).values()
                if isinstance(v, dict) and v.get("exp", 0) > 0]
        out[app] = (sum(vals) / len(vals)) if vals else 0.0
    return out


THEME_MEAN = _theme_means(MATRIX)


def _baselines() -> dict:
    """旧兜底表的剧场均值（仅 MATRIX 缺失时用）。"""
    acc = {}
    for vals in THEME_VALUES.values():
        for app, v in vals.items():
            if v is not None:
                acc.setdefault(app, []).append(v)
    return {a: sum(v) / len(v) for a, v in acc.items() if v}


BASELINES = _baselines()


def _tval(app: str, t: str) -> float:
    """该剧场该题材的均额 $/剧（矩阵 mean；矩阵缺失时走旧表）。"""
    mk = _MKEY.get(app, app)
    v = (MATRIX.get(mk) or {}).get(t)
    if isinstance(v, dict):
        return float(v.get("mean") or 0)
    return float((THEME_VALUES.get(_OLDKEY.get(t, "")) or {}).get(app) or 0)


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


# ---------------------------------------------------------------- 飞书每日爆款剧单（v1.7.1）
def _fs_norm(s: str) -> str:
    s = G.norm(s or "").replace("…", "...").replace("—", "-").replace("–", "-")
    return re.sub(r"\s+", " ", s).strip()


def _feishu_hot(ctx: dict) -> dict:
    """飞书「每日爆款剧单」（每日剧单主表）→ 剧名匹配器。

    skill 2026-12-14 更新后坐标已内置（base NXNSbK2s… / table tblRRpuSJYMYHPqE），
    本工具的飞书四表本就包含该表，直接复用 ctx["feishu"]["daily"]。
    剧名带 … 的是表格显示截断，用前缀匹配；模板占位行（剧名/----）过滤。
    """
    rows = ((ctx.get("feishu") or {}).get("daily")) or []
    keys, prefixes, names = set(), [], []
    for r in rows:
        nm = str(r.get("剧名（热门版单）") or r.get("剧名") or "").strip()
        if not nm or "----" in nm or nm.strip("—- ") in ("剧名", "剧场", "name", "title"):
            continue
        names.append(nm)
        s = _fs_norm(nm)
        if s.endswith("..."):
            p = s[:-3].strip()
            if p and p not in prefixes:
                prefixes.append(p)
        else:
            k = G.n3(nm)
            if k:
                keys.add(k)
    return {"total": len(names), "keys": keys, "prefixes": prefixes, "names": names}


def _feishu_hit(name: str, fh: dict) -> bool:
    if not fh or not (fh.get("keys") or fh.get("prefixes")):
        return False
    if G.n3(name) in (fh.get("keys") or ()):
        return True
    s = _fs_norm(name)
    return any(s.startswith(p) for p in (fh.get("prefixes") or ()))


def _l2(app: str, themes: list) -> tuple:
    """L2 变现分（matrix_v2）：题材 exp 前二和 / 剧场 exp 均值 ×100 → 饱和曲线。

    返回 (l2 0-100, l2_abs 均额$, l2_rel)。矩阵缺失时退回旧 5 剧场手抄表。
    """
    mk = _MKEY.get(app, app)
    m = MATRIX.get(mk) or {}
    if m:
        mean = THEME_MEAN.get(mk) or 0.0
        hits = [m.get(t) for t in themes]
        hits = [v for v in hits if isinstance(v, dict) and v.get("exp", 0) > 0]
        hits.sort(key=lambda v: -v.get("exp", 0))
        if hits:
            e = sum(v.get("exp", 0) for v in hits[:2])
            raw = sum(v.get("mean", 0) for v in hits[:2])
        else:
            fb = m.get("_未识别") or {}
            e = fb.get("exp", 0) or 0
            raw = fb.get("mean", 0) or 0
        rel = round(e / mean * 100.0, 1) if mean else 0.0
        l2 = round(100.0 * (1.0 - math.exp(-rel / 200.0)), 1)
        return l2, round(raw, 1), rel
    # 兜底：旧版 5 剧场均额表
    vals = sorted(((THEME_VALUES.get(_OLDKEY.get(t, "")) or {}).get(app) or 0)
                  for t in themes)[::-1]
    raw = sum(vals[:2])
    base = BASELINES.get(app) or 100.0
    rel = raw / base * 100.0
    score = 100.0 * (1.0 - math.exp(-rel / 200.0))
    return round(score, 1), raw, round(rel, 1)


def _grade_new(score: float, app: str, hot: bool = False) -> tuple:
    """v4.7.3 分级：除 NetShort 单独 S 线外，所有等级线与其他剧场一致。"""
    extra = " + 官方热榜" if hot else ""
    if app == "netshort":
        if score >= NETSHORT_S_LINE:
            return "S", "元数据预评分 %.1f ≥ NetShort S 线 %.1f（v4.7.3，等效 72→78）%s" % (
                score, NETSHORT_S_LINE, extra)
        if score >= S_LINE:
            return "A", "NetShort S 线 %.1f 未达（v4.7.3 等效 72→78）→ 记 A，按非 S 弃用" % NETSHORT_S_LINE
    if score >= S_LINE:
        return "S", "元数据预评分 ≥8%s" % extra
    if score >= 6:
        return "A", "元数据预评分 6-7"
    if score >= 4:
        return "B+", "元数据预评分 4-5，备选"
    return "放弃", "元数据预评分 <4，无爆款潜质"


def _action(grade: str, app: str = "") -> str:
    """投放动作：NetShort 非 S 一律弃用（v4.7.3）。"""
    if app == "netshort" and grade != "S":
        return "不投（NetShort 非 S 弃用）"
    return {"S": "首发 3-5 万曝光", "A": "次发测水 1-2 万",
            "B+": "小量测", "放弃": "不投"}.get(grade, "不投")


def _sort_key(x: dict):
    # v1.9.0：高推广人数剧（>=1000）在同等级/同分区内优先——
    # 把 promo_hot 提到 hot 之后、推广人数本身之前，确保「上千」剧浮到前面。
    return (SC.GRADE_ORDER.get(x["grade"], 4), -x["score"], -x["l2"],
            -(1 if x.get("hot") else 0), -(1 if x.get("promo_hot") else 0),
            -(x.get("promoter") or 0), -(x.get("rpc") or 0),
            x.get("age_days") or 999)


# ---------------------------------------------------------------- 题材新鲜度
def _freshness(ctx: dict, recent_days: int = FRESH_DAYS) -> dict:
    """题材新鲜度倍数（v4.7.2）：(该题材近期新剧占比) ÷ (全站近期新剧占比)。

    近期新剧 = 该剧在 A组/B组 看板逐日订单里「首现日期」距今 ≤ recent_days 天
    （skill 的 first_day 口径，本地用看板逐日数据近似）。只看热度方向，不参与打分。
    """
    first = {}
    for key in ("dashboard", "team_dashboard"):
        for d in (ctx.get(key) or {}).get("days") or []:
            ds = d.get("date") or ""
            if not ds:
                continue
            for x in d.get("dramas") or []:
                nm = (x.get("serial_name") or "").strip()
                if not nm:
                    continue
                k = nm.lower()
                if k not in first or ds < first[k]:
                    first[k] = ds
    if not first:
        return {}
    dates = sorted(first.values())
    try:
        end = _dt.date.fromisoformat(dates[-1])
    except Exception:
        return {}
    cut = (end - _dt.timedelta(days=recent_days)).isoformat()
    recent = sum(1 for v in first.values() if v >= cut)
    base = recent / len(first) if first else 0.0
    if base <= 0:
        return {}
    t_tot, t_rec = {}, {}
    for nm, fd in first.items():
        for t in _themes(nm, "", []):
            t_tot[t] = t_tot.get(t, 0) + 1
            if fd >= cut:
                t_rec[t] = t_rec.get(t, 0) + 1
    return {t: round((t_rec.get(t, 0) / n) / base, 2)
            for t, n in t_tot.items() if n >= FRESH_MIN_SAMPLE}


# ---------------------------------------------------------------- Step -1 变量发现
def _discovery(ctx: dict, recent_days: int = DISC_DAYS) -> dict:
    """Step -1 变量发现：用 A组/B组 看板逐日数据做「近 N 天 vs 前 N 天」窗口对比。

    只发现信号、不自动改分（v4.6 纪律：连续 3 天同向 + 样本够 + 人工确认才回写权重）。
    飞书每日剧单已接入（skill 12-14 更新坐标内置）：追加榜上/榜下交叉；
    历史爆款剧单（drama_teardown）本地无目录，如实标注缺失，不编造。
    """
    out = {"available": False, "recent_days": recent_days, "windows": {},
           "totals": {}, "themes": [], "hot_cross": {"available": False, "source": "飞书每日剧单"},
           "notes": []}
    rows = []
    for key, label in (("dashboard", "A组"), ("team_dashboard", "B组")):
        dash = ctx.get(key) or {}
        days = dash.get("days") or []
        dates = sorted(d.get("date") for d in days if d.get("date"))
        out["windows"][label] = {
            "from": dates[0] if dates else "", "to": dates[-1] if dates else "",
            "days": len(dates), "degraded": bool(dash.get("_degraded")),
        }
        for d in days:
            ds = d.get("date") or ""
            for x in d.get("dramas") or []:
                nm = str(x.get("serial_name") or "")
                rows.append((ds, _int(x.get("order_count")),
                             float(x.get("sum_order_amount") or 0),
                             float(x.get("sum_share_amount") or 0),
                             _int(x.get("click_count")), _themes(nm, "", []), nm))
    if not rows:
        out["notes"].append("看板逐日数据缺失，本次未做变量发现")
        return out
    dates = sorted({r[0] for r in rows if r[0]})
    if len(dates) < 2:
        out["notes"].append("看板逐日数据不足 2 天，无法做窗口对比")
        return out
    end = _dt.date.fromisoformat(dates[-1])
    rec_from = (end - _dt.timedelta(days=recent_days - 1)).isoformat()
    prev_to = (end - _dt.timedelta(days=recent_days)).isoformat()
    prev_from = (end - _dt.timedelta(days=2 * recent_days - 1)).isoformat()

    def agg(pred):
        o = {"orders": 0, "amount": 0.0, "share": 0.0, "clicks": 0, "themes": {}}
        for ds, orders, amt, share, clicks, ths, _nm in rows:
            if not pred(ds):
                continue
            o["orders"] += orders
            o["amount"] += amt
            o["share"] += share
            o["clicks"] += clicks
            for t in ths:
                th = o["themes"].setdefault(t, 0)
                o["themes"][t] = th + orders
        o["aov"] = round(o["amount"] / o["orders"], 2) if o["orders"] else 0
        o["rpc"] = round(o["share"] / o["clicks"], 4) if o["clicks"] else 0
        return o

    rec = agg(lambda d: rec_from <= d <= dates[-1])
    prev = agg(lambda d: prev_from <= d <= prev_to)
    out["available"] = True
    out["windows"]["recent"] = {"from": rec_from, "to": dates[-1]}
    out["windows"]["prev"] = {"from": prev_from, "to": prev_to}
    out["totals"] = {
        "recent": {"orders": rec["orders"], "amount": round(rec["amount"], 2),
                   "aov": rec["aov"], "rpc": rec["rpc"]},
        "prev": {"orders": prev["orders"], "amount": round(prev["amount"], 2),
                 "aov": prev["aov"], "rpc": prev["rpc"]},
    }
    movers = []
    for t, rn in rec["themes"].items():
        pn = prev["themes"].get(t, 0)
        if rn < DISC_MIN_ORDERS or pn < DISC_MIN_ORDERS:
            continue
        rs = rn / rec["orders"] if rec["orders"] else 0
        ps = pn / prev["orders"] if prev["orders"] else 0
        if ps > 0:
            movers.append({"theme": t, "mult": round(rs / ps, 2),
                           "recent_orders": rn, "prev_orders": pn})
    movers.sort(key=lambda x: -x["mult"])
    out["themes"] = movers[:12]

    # 榜上/榜下交叉（skill v4.6.1 / 12-14 更新：飞书每日剧单坐标内置后直接接入）
    fh = _feishu_hot(ctx)
    if fh.get("total"):
        units = {}
        for ds, orders, amt, share, clicks, _ths, nm in rows:
            if not (rec_from <= ds <= dates[-1]) or not nm:
                continue
            u = units.setdefault(nm, {"orders": 0, "amount": 0.0, "share": 0.0, "clicks": 0})
            u["orders"] += orders
            u["amount"] += amt
            u["share"] += share
            u["clicks"] += clicks

        def _stat(us):
            n = len(us)
            o = sum(u["orders"] for u in us)
            a = sum(u["amount"] for u in us)
            c = sum(u["clicks"] for u in us)
            s = sum(u["share"] for u in us)
            return {"n": n, "orders": o, "amount": round(a, 2),
                    "orders_per": round(o / n, 2) if n else 0,
                    "aov": round(a / o, 2) if o else 0,
                    "rpc": round(s / c, 4) if c else 0,
                    "amount_per": round(a / n, 2) if n else 0}

        on = [u for nm, u in units.items() if _feishu_hit(nm, fh)]
        off = [u for nm, u in units.items() if not _feishu_hit(nm, fh)]
        out["hot_cross"] = {"available": True, "source": "飞书每日剧单",
                            "hotlist_n": fh["total"], "on": _stat(on), "off": _stat(off)}
    return out


# ---------------------------------------------------------------- 主流程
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
    reborn_veto = bool(p.get("reborn_veto", False))     # v4.5.1：默认关闭（不否决）
    low_value_out = bool(p.get("low_value_out", True))
    want_app = (p.get("theater") or "all").strip()
    min_grade = (p.get("min_grade") or "all").strip()
    from . import hotlist as H
    hkeys = H.hot_keys(ctx.get("hotlist"))
    hl = ctx.get("hotlist") or {}
    fh = _feishu_hot(ctx)
    # v1.9.0：飞书 YC 新剧表推广达人数索引（高推广剧加权，与推荐功能同口径）
    fpromo = G.feishu_promo_index(((ctx.get("feishu") or {}).get("yc_new")) or [])
    meta = {
        "days": days, "only_english": only_en, "exclude_ordered": exclude_ordered,
        "reborn_veto": reborn_veto, "low_value_out": low_value_out,
        "theater": want_app, "min_grade": min_grade,
        "theaters": {}, "errors": list(ctx.get("errors") or []),
        "hotlist_count": len(hkeys), "hotlist_generated": hl.get("generated"),
        "hotlist_degraded": bool(hl.get("degraded")),
        "feishu_hot_total": fh.get("total") or 0, "feishu_hot_count": 0,
        "feishu_hot_source": "飞书每日爆款剧单（每日剧单主表 tblRRpuSJYMYHPqE）",
        "dropped_lang": 0, "dropped_nodate": 0, "dropped_old": 0,
        "dropped_future": 0, "dropped_low_value": 0, "dropped_theater": 0,
        "dup_merged": 0, "excluded": [], "republish": [], "reborn_vetoed": [],
        "reborn_flagged": [],
        "matrix_source": "drama-release-priority v4.7.3 / matrix_v2（20 剧场 × 15 题材，131 天全量）",
        "skill_version": "v4.7.3",
        "tool_version": "v1.9.0",
        "promo_rule": "高推广人数剧（>=1000）：飞书 YC 新剧表 tblPbjDnpw1e1C8V 推广达人数优先、广场 promoter_number 回落；上千按头部门槛加权并前置排序",
        "promo_threshold": G.PROMO_THOUSAND,
        "netshort_s_line": NETSHORT_S_LINE,
        "freshness_recent_days": FRESH_DAYS,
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

    # 2.5) 题材新鲜度（v4.7.2，看板首现日口径，观察信号，不参与打分）
    fresh = _freshness(ctx)
    meta["freshness"] = fresh

    # 3) 逐部评分
    rows = []
    for c in cands:
        r, name, app = c["raw"], c["name"], c["app"]
        desc = r.get("description") or ""
        tags = G.genre_of(name, summary=desc)   # 复用现有双口径题材映射，简介辅助判读
        themes = _themes(name, desc, tags)
        themes_sorted = sorted(themes, key=lambda t: -_tval(app, t))
        l2, l2_raw, l2_rel = _l2(app, themes)
        hot_off = G.n3(name) in hkeys
        hot_fs = _feishu_hit(name, fh)
        hot = hot_off or hot_fs
        hot_src = [x for x, ok in (("官方热榜", hot_off), ("飞书剧单", hot_fs)) if ok]

        # 重生（v4.5.1）：只做风险标注，不在 L0 剔除；旧口径开关保持可选（默认关）
        mt = REBORN_RE.search(name)
        md = REBORN_RE.search(desc[:1500]) if not mt else None
        reborn_ev = ""
        if mt:
            reborn_ev = "标题：%s" % mt.group(0)
        elif md:
            reborn_ev = "简介：%s" % md.group(0)
        if mt and reborn_veto:
            meta["reborn_vetoed"].append({"name": name, "evidence": "标题命中重生关键词"})
            continue
        if reborn_ev:
            meta["reborn_flagged"].append({"name": name, "evidence": reborn_ev})

        ep = _int(r.get("episode_count"))
        lock = _int(r.get("locked_point")) or None
        share = _float(r.get("share_rate"))
        # v1.9.0：推广人数取「飞书 YC 表优先、广场回落」，两功能同口径
        pro, pro_src = G.promo_of(name, _int(r.get("promoter_number")), fpromo)
        pro_hot = G.promo_hot(pro)
        pro_tier = G.promo_tier(pro)
        loss, loss_hit = SC._first_person_loss(desc)
        bl = SC._is_bl(tags, name, desc)

        pts, notes = 0.0, []
        if hot:
            pts += 2.0
            notes.append("🔥%s +2" % "+".join(hot_src))
        p_pts, p_note = SC._PLATFORM_PTS.get(app, (1.0, "平台客单未标定"))
        pts += p_pts
        notes.append("平台 %s" % p_note)
        pts += min(3.0, l2 / 100.0 * 3.0)
        notes.append("题材×剧场 %s：%.0f 分（%s）" % (
            G.APP2NAME.get(app, app), l2,
            "、".join("%s $%.0f" % (THEME_CN.get(t, t), _tval(app, t))
                     for t in themes_sorted[:3]) or "未命中矩阵题材"))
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
        # v1.9.0：高推广人数剧加权——上千 +1.5 分，5000+/3000+/2000+ 再各加 0.5，
        # 并在排序键里前置 promo_hot，确保头部剧浮到同等级前面。
        if pro_hot:
            bonus = 1.5 + (0.5 * sum(1 for edge, _ in G.PROMO_TIERS
                                     if edge > G.PROMO_THOUSAND and pro >= edge))
            pts += bonus
            notes.append("🎯高推广 %d（%s，%s）+%0.1f" % (
                pro, pro_tier or "1000+", pro_src or "广场", bonus))
        if reborn_ev:
            notes.append("⚠重生风险标注（%s；v4.5.1 不否决，正常参排）" % reborn_ev)
        if c["orders"]:
            notes.append("已出单 %d 单（复投口径，不参与新剧）" % c["orders"])

        # 题材新鲜度（观察项，不加分）
        fresh_val, fresh_theme = None, ""
        if themes:
            ft = max(themes, key=lambda t: fresh.get(t) or 0)
            fv = fresh.get(ft)
            if fv:
                fresh_val, fresh_theme = fv, ft
        if fresh_val is not None and fresh_val >= 1.3:
            notes.append("题材新鲜度 %.2fx（%s 近期升温，仅观察不加分）" % (
                fresh_val, THEME_CN.get(fresh_theme, fresh_theme)))

        score = round(min(12.0, max(0.0, pts)), 1)
        grade, grade_why = _grade_new(score, app, hot)
        if app == "netshort" and grade != "S":
            notes.append("NetShort 非 S 弃用（v4.7.3：S 线等效 72→78，预评分至少 %.1f 才发布）"
                         % NETSHORT_S_LINE)
        theme_cn = [THEME_CN.get(t, t) for t in themes_sorted[:3]]
        hook = "被夺「%s」" % loss if loss_hit else ("题材 " + "、".join(theme_cn[:2]) if theme_cn else "—")
        row = {
            "name": name, "app": app, "theater": G.APP2NAME.get(app, app),
            "pub": c["pub"], "age_days": c["age"], "type": "新剧" if c["age"] <= 7 else "近期上线",
            "tags": tags, "themes": [THEME_CN.get(t, t) for t in themes_sorted[:4]],
            "l2": l2, "l2_raw": l2_raw, "l2_rel": l2_rel,
            "rpm_ref": THEATER_RPM.get(app), "rpc": SC.RPC_ANCHOR.get(app),
            "hot": hot, "hot_src": hot_src, "bl": bl, "reborn_flag": bool(reborn_ev),
            "reborn_evidence": reborn_ev,
            "fresh": fresh_val, "fresh_theme": THEME_CN.get(fresh_theme, fresh_theme) if fresh_theme else "",
            "ep": ep or None, "lock": lock, "share": share, "promoter": pro or None,
            "promo_hot": pro_hot, "promo_tier": pro_tier, "promo_src": pro_src,
            "score": score, "grade": grade, "action": _action(grade, app),
            "grade_why": "%s；题材×剧场 %.0f（rel %.0f）" % (grade_why, l2, l2_rel),
            "hook": hook,
            "orders": c["orders"], "order_amount": c["order_amount"],
            "also_on": [G.APP2NAME.get(a, a) for a in c["also_on"]],
            "notes": notes,
        }
        rows.append(row)

    # 4) 排序 + 最低等级过滤
    meta["feishu_hot_count"] = sum(1 for x in rows if "飞书剧单" in (x.get("hot_src") or []))
    rows.sort(key=_sort_key)
    if min_grade in ("S", "A", "B+"):
        allow = {"S": ["S"], "A": ["S", "A"], "B+": ["S", "A", "B+"]}[min_grade]
        rows = [x for x in rows if x["grade"] in allow]
    for i, x in enumerate(rows, 1):
        x["rank"] = i
    meta["total"] = len(rows)
    meta["counts"] = SC._counts(rows)
    meta["excluded_names"] = [e["name"] for e in meta["excluded"]]
    meta["reborn_flagged_count"] = len(meta["reborn_flagged"])
    meta["netshort_non_s"] = sum(1 for x in rows if x["app"] == "netshort" and x["grade"] != "S")
    meta["discovery"] = _discovery(ctx)
    # v1.9.0：高推广人数剧统计（含来源拆分）
    meta["promo_hot_count"] = sum(1 for x in rows if x.get("promo_hot"))
    meta["promo_feishu_count"] = sum(1 for x in rows if x.get("promo_src") == G.PROMO_SRC_FEISHU)
    meta["promo_tier_counts"] = {lab: sum(1 for x in rows if x.get("promo_tier") == lab)
                                 for _, lab in G.PROMO_TIERS if any(x.get("promo_tier") == lab for x in rows)}
    return {"rows": rows, "meta": meta}


# ---------------------------------------------------------------- 人工六判据回填
def apply_manual(res: dict, scores: dict) -> int:
    """把人工六判据分回填到找新剧清单，按 v4.7.3 口径重判等级并重新排序。返回应用条数。"""
    n = 0
    for r in res.get("rows") or []:
        sc = scores.get(G.n3(r["name"]))
        if not sc:
            continue
        r["crit"] = sc
        r["manual"] = True
        total = sum(sc)
        r["score"] = total
        g, why = _grade_new(total, r.get("app") or "", bool(r.get("hot")))
        r["grade"], r["grade_why"] = g, why
        r["action"] = _action(g, r.get("app") or "")
        if g != "S" and r.get("app") == "netshort":
            note = "NetShort 非 S 弃用（v4.7.3：S 线等效 72→78，预评分至少 %.1f 才发布）" % NETSHORT_S_LINE
            if note not in (r.get("notes") or []):
                r.setdefault("notes", []).append(note)
        n += 1
    if n:
        rows = res["rows"]
        rows.sort(key=_sort_key)
        for i, x in enumerate(rows, 1):
            x["rank"] = i
        m = res["meta"]
        m["counts"] = SC._counts(rows)
        m["manual_applied"] = (m.get("manual_applied") or 0) + n
        m["netshort_non_s"] = sum(1 for x in rows if x.get("app") == "netshort" and x["grade"] != "S")
    return n


# ---------------------------------------------------------------- 报告
def _discovery_md(m: dict) -> list:
    """【今日变量发现】+【自更新决定】两节（v4.6 Step -1/-2，报告开头必带）。"""
    L = []
    d = m.get("discovery") or {}
    L.append("【今日变量发现】")
    if not d.get("available"):
        L.append("- 看板逐日数据不可用（%s）；本次未做变量发现，沿用 v4.7.3 固定因素。" % (
            "；".join(d.get("notes") or []) or "无数据"))
    else:
        w = d.get("windows") or {}
        a = w.get("A组") or {}
        b = w.get("B组") or {}
        rc = w.get("recent") or {}
        pv = w.get("prev") or {}
        t = d.get("totals") or {}
        r, p = t.get("recent") or {}, t.get("prev") or {}
        L.append("- 数据窗口：A组看板 %s~%s（%s 天）· B组看板 %s~%s（%s 天）；"
                 "对比窗口 近 %s 天（%s~%s）vs 前 %s 天（%s~%s）。" % (
                     a.get("from") or "—", a.get("to") or "—", a.get("days") or 0,
                     b.get("from") or "—", b.get("to") or "—", b.get("days") or 0,
                     d.get("recent_days") or DISC_DAYS, rc.get("from") or "—", rc.get("to") or "—",
                     d.get("recent_days") or DISC_DAYS, pv.get("from") or "—", pv.get("to") or "—"))
        if r and p:
            def _delta(x, y):
                return (round((x - y) / y * 100.0, 1) if y else 0.0)

            L.append("- 大盘：订单 %d → %d（%+.1f%%）；订单金额 $%s → $%s；客单价 $%s → $%s；"
                     "RPC(佣金/点击) %s → %s。" % (
                         p.get("orders", 0), r.get("orders", 0), _delta(r.get("orders", 0), p.get("orders", 0)),
                         p.get("amount", 0), r.get("amount", 0),
                         p.get("aov", 0), r.get("aov", 0), p.get("rpc", 0), r.get("rpc", 0)))
        ms = d.get("themes") or []
        up = [x for x in ms if x.get("mult", 0) >= 1.2][:4]
        dn = [x for x in reversed(ms) if x.get("mult", 0) <= 0.8][:3]
        if up:
            L.append("- 题材份额升温（近 %s 天占比/前 %s 天，两窗各 ≥%d 单）：%s。" % (
                d.get("recent_days") or DISC_DAYS, d.get("recent_days") or DISC_DAYS, DISC_MIN_ORDERS,
                "；".join("%s %.2fx（%d→%d 单）" % (THEME_CN.get(x["theme"], x["theme"]), x["mult"],
                                                  x["prev_orders"], x["recent_orders"]) for x in up)))
        if dn:
            L.append("- 题材份额降温：%s。" % (
                "；".join("%s %.2fx（%d→%d 单）" % (THEME_CN.get(x["theme"], x["theme"]), x["mult"],
                                                 x["prev_orders"], x["recent_orders"]) for x in dn)))
        if not up and not dn:
            L.append("- 题材份额无显著漂移（样本 ≥ %d 单的题材里没有倍数 ≥1.2 或 ≤0.8）。" % DISC_MIN_ORDERS)
    hc = d.get("hot_cross") or {}
    if hc.get("available"):
        on, off = hc.get("on") or {}, hc.get("off") or {}
        L.append("- 飞书每日爆款剧单交叉（近 %s 天出单剧名 vs 剧单 %d 个剧名）：榜上 %d 部 / %d 单 / $%s"
                 "（部均 %s 单，客单 $%s，RPC %s）；榜下 %d 部 / %d 单 / $%s（部均 %s 单，客单 $%s，RPC %s）。" % (
                     d.get("recent_days") or DISC_DAYS, hc.get("hotlist_n") or 0,
                     on.get("n", 0), on.get("orders", 0), on.get("amount", 0),
                     on.get("orders_per", 0), on.get("aov", 0), on.get("rpc", 0),
                     off.get("n", 0), off.get("orders", 0), off.get("amount", 0),
                     off.get("orders_per", 0), off.get("aov", 0), off.get("rpc", 0)))
    else:
        L.append("- 数据缺口：飞书每日剧单未接入（飞书未配置或拉取失败），本次不做榜上/榜下交叉。")
    L.append("- 固定因素核对：题材×剧场矩阵（20 剧场 × 15 题材）、平台客单价分层、"
             "NetShort 单独 S 线（等效 78）、重生仅标注不否决 —— 与 v4.7.3 一致，本期无推翻性新证据。")
    L.append("- 数据缺口：历史爆款剧单（drama_teardown 316 部）本地无目录，本次不做历史验证。")
    L.append("")
    L.append("【自更新决定】")
    L.append("- 沿用：drama-release-priority v4.7.3 口径与四层权重（L3b 55% / L2 25% / L1 12% / HSD 8%）、"
             "matrix_v2 题材×剧场矩阵、NetShort 单独 S 线、重生仅风险标注。")
    if d.get("available"):
        ms = [x for x in (d.get("themes") or []) if x.get("mult", 0) >= 1.2][:3]
        if ms:
            L.append("- 本期选材倾向：关注升温题材 %s（仅作同分时的观察依据，不自动加分）。" % (
                "、".join("%s %.2fx" % (THEME_CN.get(x["theme"], x["theme"]), x["mult"]) for x in ms)))
        else:
            L.append("- 本期选材倾向：无显著升温题材，按 v4.7.3 原有口径排序。")
    hc = d.get("hot_cross") or {}
    if hc.get("available"):
        on, off = hc.get("on") or {}, hc.get("off") or {}
        L.append("- 飞书每日剧单（选品池参照）：热榜命中 +2 与官方热榜同口径（同一部只加一次）；"
                 "本窗榜上 %d 部部均 %s 单 vs 榜下 %d 部部均 %s 单，仅作观察，不调整权重。"
                 % (on.get("n", 0), on.get("orders_per", 0), off.get("n", 0), off.get("orders_per", 0)))
    else:
        L.append("- 飞书每日剧单未接入，本次无榜上/榜下参考。")
    L.append("- 待观察（不自动改分）：变量需连续 3 天同向 + 样本够 + 人工确认后才回写权重，"
             "本次不调整任何打分参数。")
    L.append("")
    return L


def report(res: dict) -> str:
    """新剧清单报告（drama-release-priority v4.7.3 输出口径）。"""
    rows = res.get("rows") or []
    m = res.get("meta") or {}
    c = m.get("counts") or {}
    L = []
    L.append("# 找新剧清单（drama-release-priority v4.7.3 口径 · BeidouReco v1.9.0）")
    L.append("")
    L.append("口径：drama-release-priority v4.7.3 · 新剧 = 上线 %s 天内且与出单库无交叉；"
             "题材×剧场矩阵 matrix_v2（20 剧场 × 15 题材）；"
             "l2_rel = 命中题材 exp 前二和 ÷ 剧场题材 exp 均值 ×100，饱和曲线 100×(1−e^(−l2_rel/200))；"
             "热榜命中 +2（官方热榜 + 飞书每日爆款剧单，同一部只加一次）。" % (m.get("days") or 14))
    L.append("分级：元数据预评分 ≥8=S / 6-7=A / 4-5=B+ / <4=放弃；"
             "NetShort 单独 S 线 %.1f（v4.7.3 等效 72→78），未达 S 记 A 按「非 S 弃用」不发布；"
             "重生仅风险标注、正常参排（v4.5.1）。" % NETSHORT_S_LINE)
    L.append("台词层（55%）与 HSD 画面层（8%）需本地 ASR/抽帧人工判读，未回填前只作预筛。")
    L.append("")
    L += _discovery_md(m)
    L.append("## 一、数据结构与口径")
    L.append("")
    L.append("- 剧场：" + "、".join("%s %d" % (k, v) for k, v in (m.get("theaters") or {}).items()))
    L.append("- 新剧 %d 部：S %d · A %d · B+ %d · 放弃 %d；跨剧场去重 %d；非英文剔除 %d"
             % (m.get("total") or 0, c.get("S", 0), c.get("A", 0), c.get("B+", 0),
                c.get("放弃", 0), m.get("dup_merged") or 0, m.get("dropped_lang") or 0))
    L.append("- 过滤：超窗口 %d · 无上线日期 %d · 未来日期 %d · 低价值剧场 %d · 老剧复投 %d · 重生标注 %d%s"
             % (m.get("dropped_old") or 0, m.get("dropped_nodate") or 0,
                m.get("dropped_future") or 0, m.get("dropped_low_value") or 0,
                len(m.get("republish") or []), m.get("reborn_flagged_count") or 0,
                "（旧口径标题剔除 %d）" % len(m.get("reborn_vetoed") or []) if m.get("reborn_veto") else ""))
    L.append("- NetShort 单独 S 线：预评分 ≥%.1f 才评 S；非 S 的 NetShort %d 部按「非 S 弃用」不发布（v4.7.3）。"
             % (NETSHORT_S_LINE, m.get("netshort_non_s") or 0))
    L.append("- 题材矩阵：%s" % (m.get("matrix_source") or ""))
    L.append("- 官方热榜：%d 部（生成 %s%s）"
             % (m.get("hotlist_count") or 0, m.get("hotlist_generated") or "—",
                "，沿用缓存" if m.get("hotlist_degraded") else ""))
    L.append("- 飞书每日爆款剧单：%d 个剧名（每日剧单主表），本次新剧命中 %d 部（命中同样 +2，与官方热榜叠加不重复计分）%s"
             % (m.get("feishu_hot_total") or 0, m.get("feishu_hot_count") or 0,
                "" if (m.get("feishu_hot_total") or 0) else "；未接入（飞书未配置或拉取失败）"))
    L.append("- 高推广人数剧（v1.9.0，>=1000）：本次 %d 部（其中飞书 YC 表命中 %d 部）；"
             "推广人数取飞书 YC 一周新剧表优先、广场 promoter_number 回落，上千按头部门槛加权并前置排序。"
             % (m.get("promo_hot_count") or 0, m.get("promo_feishu_count") or 0))
    L.append("")
    L.append("## 一·B、高推广人数剧（>=1000，飞书YC表实测 Top 3% 头部信号）")
    L.append("")
    promo_rows = [r for r in rows if r.get("promo_hot")]
    if promo_rows:
        L.append("| 序 | 剧 | 剧场 | 推广人数 | 档位 | 来源 | 预评分 | 等级 | 建议 |")
        L.append("|---|---|---|---|---|---|---|---|---|")
        for r in promo_rows[:20]:
            L.append("| %d | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                r["rank"], r["name"], r["theater"], r.get("promoter") or "—",
                r.get("promo_tier") or "1000+", r.get("promo_src") or "—",
                r["score"], r["grade"], r["action"]))
        if len(promo_rows) > 20:
            L.append("| …等 %d 部 | | | | | | | | |" % (len(promo_rows) - 20))
    else:
        L.append("本批无推广人数上千的剧（飞书 YC 表与广场均未命中 >=1000）。")
    L.append("")
    L.append("## 二、复投清单（已出单 → 直接复投，不参与新剧评选）")
    L.append("")
    if m.get("republish"):
        L.append("| 剧 | 剧场 | 已出单 | 金额 |")
        L.append("|---|---|---|---|")
        for x in (m["republish"] or [])[:20]:
            L.append("| %s | %s | %d 单 | $%s |" % (x["name"], x.get("theater", "—"),
                                                    x["orders"], x["amount"]))
        if len(m["republish"]) > 20:
            L.append("| …等 %d 部 | | | |" % (len(m["republish"]) - 20))
    else:
        L.append("无")
    L.append("")
    L.append("## 三、首投建议（S 级最多 3 部）")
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
    L.append("## 四、A 级（次发测水）")
    _table(L, [r for r in rows if r["grade"] == "A"], 20)
    L.append("## 五、B+ 备选（小量测）")
    _table(L, [r for r in rows if r["grade"] == "B+"], 15)
    L.append("## 六、风险标注（重生 / NetShort / 低价值剧场）")
    L.append("")
    rf = m.get("reborn_flagged") or []
    if rf:
        L.append("- 重生风险标注 %d 部（v4.5.1：正常参排、不划掉不降级，投不投由用户定）：%s。"
                 % (len(rf), "、".join("%s（%s）" % (x["name"], x.get("evidence", "")) for x in rf[:10])
                    + ("…等" if len(rf) > 10 else "")))
    else:
        L.append("- 本次标题/简介未命中重生关键词；投放前仍可人工核台词。")
    if m.get("reborn_veto") and m.get("reborn_vetoed"):
        L.append("- ⚠ 旧口径（reborn_veto=true）已标题剔除 %d 部：%s —— 与 v4.5.1 冲突，建议关闭。"
                 % (len(m["reborn_vetoed"]), "、".join(x["name"] for x in m["reborn_vetoed"][:8])))
    if m.get("netshort_non_s"):
        L.append("- NetShort 非 S 弃用 %d 部：S 线等效 72→78，预评分 ≥%.1f 才发布（v4.7.3）。"
                 % (m.get("netshort_non_s") or 0, NETSHORT_S_LINE))
    if m.get("dropped_low_value"):
        L.append("- 低价值剧场剔除 %d 部（dramawave RPM 0.01 / moboreels 客单 $1.4）。" % m["dropped_low_value"])
    fr = m.get("freshness") or {}
    hot_fr = sorted(((t, v) for t, v in fr.items() if v >= 1.3), key=lambda x: -x[1])[:5]
    cold_fr = sorted(((t, v) for t, v in fr.items() if v <= 0.7), key=lambda x: x[1])[:3]
    if hot_fr or cold_fr:
        L.append("- 题材新鲜度（v4.7.2，看板首现日口径，仅观察不加分）："
                 + ("升温 " + "、".join("%s %.2fx" % (THEME_CN.get(t, t), v) for t, v in hot_fr) if hot_fr else "")
                 + ("；降温 " + "、".join("%s %.2fx" % (THEME_CN.get(t, t), v) for t, v in cold_fr) if cold_fr else "")
                 + "。")
    L.append("")
    L.append("## 七、测水看什么 / 数据局限")
    L.append("")
    L.append("- 首发 S 级看 **RPM(仅归因) ≥ 0.4** 才加量；0.15-0.4 维持；< 0.05 停。客单价 < $10 不算成功。")
    L.append("- 新剧本身无长尾可借，两个 RPM 口径接近；但本地订单接口不带曝光字段，**无法计算 RPM**，"
             "报告里的剧场 RPM 只是 131 天全量基线参考，不能当收益预测。")
    L.append("- 题材×剧场矩阵含长尾单，绝对值偏高，**同剧场内相对排序可用**，不能跨剧场比绝对金额。")
    L.append("- 题材分最高 ≠ 能剪出料：画面 HSD 与台词钩子需人工判读正片（工具只做元数据预筛）。")
    L.append("- 广场的上线时间可能因平台重新上架被重置；未来日期按 -1 天容差纳入，异常请人工复核。")
    L.append("- 题材新鲜度为看板逐日订单「首现日」口径近似（first_day），只作观察。")
    L.append("- 飞书每日爆款剧单是全市场选品池参照：命中只作热榜 +2 参考，不替代本地出单验证；历史爆款剧单本地未接入。")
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
