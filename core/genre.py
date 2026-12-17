# -*- coding: utf-8 -*-
"""题材 / 类型判定。

类型（类型判定页口径）：
  一周内上线 -> 新剧；推广人数>1000 -> 热门；平台标爆款(sort_tag=recent_hot) -> 爆款；其余 -> 老剧
  判定顺序：爆款 > 新剧 > 热门 > 老剧

题材（11 选，可多选）：
  ABO/狼人、校园/体育、黑帮/犯罪、豪门/总裁、人外/奇幻、娱乐圈/竞技、
  穿越/系统/重生、现实向、女频、男频、男同
"""
from __future__ import annotations

import json
import os
import re
import sys

TAGS = ("ABO/狼人", "校园/体育", "黑帮/犯罪", "豪门/总裁", "人外/奇幻", "娱乐圈/竞技",
        "穿越/系统/重生", "现实向", "女频", "男频", "男同")

# 全量剧场（对齐北斗后台剧场筛选栏：20 家 + YourChannel）。
# 说明：早期版本只拉 8 家，找剧口径扩展后覆盖全部可投放剧场。
THEATERS = [("YourChannel", "yourchannel_drama"), ("ReelShort", "reelshort"),
            ("NetShort", "netshort"), ("DramaBox", "dramabox"),
            ("StardustTV", "stardusttv"), ("Playlet", "playlet"),
            ("KalosTV", "kalostv"), ("MoboReels", "moboreels"),
            ("DramaWave", "dramawave"), ("ShortMax", "shortmax"),
            ("LoveShots", "loveshots"), ("FlickReels", "flickreels"),
            ("GoodShort", "goodshort"), ("FlareFlow", "flareflow"),
            ("HoneyReels", "honeyreels"), ("DreameShort", "dreameshort"),
            ("TopShort", "topshort"), ("StarShort", "starshort"),
            ("Sereal+", "sereal"), ("TouchShort", "touchshort")]
APP2NAME = {a: n for n, a in THEATERS}
NAME2APP = {n: a for n, a in THEATERS}

# 头部剧场（拉全量/深翻页）：其余剧场只浅拉，避免刷新过慢。
HEAD_THEATERS = {"yourchannel_drama", "flickreels", "shortmax", "dramabox",
                 "netshort", "dramawave", "playlet"}


def fmt_pub(v) -> str:
    """把上线时间规范成 YYYY-MM-DD。

    飞书「上线时间/剧上架日期」常是毫秒时间戳（如 1795993440000），
    reco 里 str()[:10] 截断后变成 10 位秒级数字（1795993440），
    前端就显示成一串数字。这里统一识别三类输入：
      13 位毫秒 / 10 位秒级 Unix 时间戳、Excel 日期序号、已是日期字符串。
    """
    s = str(v or "").strip()
    if not s or s in ("—", "-", "None"):
        return ""
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}", s):
        return s[:10]
    m = re.match(r"^(\d{4})/(\d{1,2})/(\d{1,2})", s)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if re.fullmatch(r"\d{10,13}", s):
        n = int(s)
        if len(s) == 13:
            n //= 1000
        try:
            return __import__("datetime").datetime.fromtimestamp(n).strftime("%Y-%m-%d")
        except Exception:
            return ""
    if re.fullmatch(r"\d{5,6}(\.\d+)?", s):     # Excel 1900 日期序号
        try:
            base = __import__("datetime").date(1899, 12, 30)
            return (base + __import__("datetime").timedelta(days=float(s))).strftime("%Y-%m-%d")
        except Exception:
            return ""
    return s[:10]


def norm(s: str) -> str:
    s = s or ""
    for a, b in (("\u2019", "'"), ("\u2018", "'"), ("\u2011", "-"), ("\u2010", "-"),
                 ("\uff1a", ": "), ("\uff08", "("), ("\uff09", ")"), ("\u2026", "...")):
        s = s.replace(a, b)
    return s.strip().lower()


def n3(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", norm(s))


def base_dir() -> str:
    """PyInstaller 下资源在 sys._MEIPASS。"""
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name: str) -> dict:
    p = os.path.join(base_dir(), "assets", name)
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return {}


_GMAP = {n3(k): v for k, v in _load("genre_map.json").items()}
_WMAP = {n3(k): v for k, v in _load("worldview_map.json").items()}


def classify_type(pub: str, promoter: int | None, sort_tag: str) -> tuple[str, str]:
    """返回 (类型, 依据)。"""
    today = __import__("datetime").date.today()
    week_ago = (today - __import__("datetime").timedelta(days=6)).isoformat()
    if sort_tag == "recent_hot":
        return "爆款", "平台标 recent_hot"
    if pub and len(pub) >= 10 and pub[:10] >= week_ago:
        return "新剧", "上线 %s（一周内）" % pub[:10]
    if (promoter or 0) > 1000:
        return "热门", "推广 %d（>1000）" % promoter
    return "老剧", ("推广 %s" % promoter) if promoter else "推广低/无数据"


def genre_of(name: str, fallback_tags: str = "", summary: str = "") -> list:
    k = n3(name)
    tags = []
    if k in _WMAP:
        tags += [t for t in _WMAP[k] if t in TAGS]
    if k in _GMAP and _GMAP[k] in TAGS:
        tags.append(_GMAP[k])
    blob = norm(name) + " " + norm(fallback_tags) + " " + norm(summary)
    kw = []
    if re.search(r"wolf|lycan|alpha|omega|luna|mate|moon|beast|savage|pack", blob):
        kw.append("ABO/狼人")
    if re.search(r"dragon|witch|wizard|fairy|elf|vampire|magic|demon|god\b|immortal|"
                 r"cultivat|mermaid|serpent|medusa|phoenix|alien|titan|elf|curse|"
                 r"kingdom|realm|soul|spirit|guardian", blob):
        kw.append("人外/奇幻")
    if re.search(r"mafia|\bdon\b|cartel|crime|mob\b|throne|godfather|gang", blob):
        kw.append("黑帮/犯罪")
    if re.search(r"billionaire|ceo|tycoon|heir|heiress|tyrant|queen|princess|prince|"
                 r"royal|bride|wife|husband|empire|mansion|fortune|rich", blob):
        kw.append("豪门/总裁")
    if re.search(r"school|campus|college|classroom|bully|cheer|athlete|football|"
                 r"basketball|hockey|coach", blob):
        kw.append("校园/体育")
    if re.search(r"star\b|idol|celebrity|hollywood|actress|actor|singer|band\b", blob):
        kw.append("娱乐圈/竞技")
    if re.search(r"reborn|rebirth|transmigr|system\b|time.?travel|second chance|"
                 r"return(s|ed)? to (the )?past", blob):
        kw.append("穿越/系统/重生")
    if re.search(r"family|daughter|son\b|mother|father|neighbor|wedding|housewife|"
                 r"poverty|poor|village|street|home\b|divorce|pregnan|lodge|cabin|"
                 r"farm|ranch|land\b|homestead|neighbor", blob):
        kw.append("现实向")
    for t in kw:
        if t not in tags:
            tags.append(t)
    if not tags:
        tags = ["女频"]
    if not any(t in ("女频", "男频", "男同") for t in tags):
        tags.insert(0, "女频")
    return tags[:4]


# 题材 -> 默认发布组（男同/男频无专属组，按归组口径走养号）
GENRE2GROUP = {
    "人外/奇幻": "人外/奇幻",
    "现实向": "热门",   # 现实向组 11-30 已删（9 主页迁热门）
    "ABO/狼人": "女频",
    "豪门/总裁": "女频",
    "黑帮/犯罪": "女频",
    "校园/体育": "女频",
    "娱乐圈/竞技": "女频",
    "穿越/系统/重生": "女频",
    "女频": "女频",
    "男同": "养号",
    "男频": "养号",
}


def suggest_group(tags: list, name: str = "") -> str:
    k = n3(name)
    if k in _GMAP and _GMAP[k] in ("男同", "男频"):
        return GENRE2GROUP[_GMAP[k]]
    for t in tags:
        if t in GENRE2GROUP:
            return GENRE2GROUP[t]
    return "女频"


# ---------------------------------------------------------------- 高推广人数剧（v1.9.0）
# 数据依据：飞书「YC 一周新剧」表 tblPbjDnpw1e1C8V 实测推广达人数分布
# （305 部去重：中位 544、>1000 仅 7 部占 2.3%、>=1000 共 9 部占 3.0%）。
# 上千 = 头部稀缺信号，同时接入「找新剧」与「按发布组推荐」，作为推荐倾向加权项。
PROMO_THOUSAND = 1000          # 上千阈值（含 1000：飞书表里正好 1000 的 2 部也计入）
PROMO_TIERS = ((5000, "5000+"), (3000, "3000+"), (2000, "2000+"), (1000, "1000+"))
PROMO_SRC_FEISHU = "飞书YC表"
PROMO_SRC_PLAZA = "广场"


def promo_hot(n) -> bool:
    """推广人数是否达「上千」头部门槛（>=1000）。"""
    try:
        return int(n or 0) >= PROMO_THOUSAND
    except Exception:
        return False


def promo_tier(n) -> str:
    """推广人数档位标签：5000+ / 3000+ / 2000+ / 1000+ / 空。"""
    try:
        v = int(n or 0)
    except Exception:
        return ""
    for edge, label in PROMO_TIERS:
        if v >= edge:
            return label
    return ""


def feishu_promo_index(rows: list) -> dict:
    """飞书 YC 新剧表 → {n3(剧名): 推广达人数} 索引，带省略号剧名另存前缀。

    同一部取最大推广人数（多周同步表按最新/最高计）。
    返回 {"exact": {...}, "prefixes": [(前缀, 人数), ...]}。
    """
    exact, prefixes = {}, []
    for r in rows or []:
        name = str(r.get("剧名") or "").strip()
        if not name or "----" in name or name.strip("-— ") in ("剧名", "name", "title"):
            continue
        try:
            v = int(r.get("推广达人数") or 0)
        except Exception:
            v = 0
        if v <= 0:
            continue
        k = n3(name)
        if k:
            if v > exact.get(k, 0):
                exact[k] = v
            continue
        s = norm(name)
        if s.endswith("..."):
            p = s[:-3].strip()
            if p:
                prefixes.append((p, v))
    # 前缀合并取最大
    pmap = {}
    for p, v in prefixes:
        if v > pmap.get(p, 0):
            pmap[p] = v
    return {"exact": exact, "prefixes": sorted(pmap.items(), key=lambda x: -len(x[0]))}


def promo_of(name: str, plaza_n, fpromo: dict | None) -> tuple:
    """取一部剧的推广人数与来源：飞书 YC 表优先，回落广场 promoter_number。

    返回 (人数 int, 来源 str)。飞书表按 n3 全等 / 省略号前缀匹配；
    两源都有时取较大值（避免飞书表滞后一周期时低估）。
    """
    try:
        plaza = int(plaza_n or 0)
    except Exception:
        plaza = 0
    fs = 0
    idx = fpromo or {}
    k = n3(name)
    if k:
        fs = int((idx.get("exact") or {}).get(k) or 0)
    if not fs:
        s = norm(name)
        for p, v in (idx.get("prefixes") or []):
            if s.startswith(p):
                fs = int(v or 0)
                break
    if fs >= plaza and fs > 0:
        return fs, PROMO_SRC_FEISHU
    if plaza > 0:
        return plaza, PROMO_SRC_PLAZA
    return 0, ""
