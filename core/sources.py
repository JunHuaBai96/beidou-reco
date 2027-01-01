# -*- coding: utf-8 -*-
"""外部数据源：运营看板、上新监控面板、飞书四表（可选，需要飞书应用凭证）。

看板与监控面板是公开页面，无需鉴权；飞书四表需要 tenant_access_token，
用户可在设置里填飞书自建应用 app_id / app_secret（只读权限即可），
不填则自动跳过，推荐逻辑退回 MCP + 看板 + 监控面板三源。
"""
from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# v2.2.2：自营二组短剧数据看板新地址（旧地址 drama-dashboard.app.workbuddy.host 已失效）
# 新页面仍以 window.__DRAMA__ 暴露 {daily, drama_rank, generated_bj, today}，解析口径不变。
DASHBOARD_URL = "https://drama-board-public-72340.app.workbuddy.host/?sharecode=5ZGYXHRYXK"
TEAM_DASHBOARD_URL = "https://my-team-drama-dashboard.app.workbuddy.host/?sharecode=K3D3R6O4XP"
MONITOR_URL = "https://e6efc0c913ac4c26b646abfbb6e6b0e6.app.codebuddy.work"

FEISHU_TABLES = {
    "daily": ("NXNSbK2sLahwQJs2Sb8c6IvTnYb", "tblRRpuSJYMYHPqE"),   # 每日剧单（主）
    "yc_new": ("Px5Ab0oIyaeVMYsgwaGceJPrn9f", "tblPbjDnpw1e1C8V"),  # YC 一周新剧
    "todo": ("X2zHbte8baLRTCsPQjhcTy7xnYb", "tblCqkdiEkFOBzmB"),    # 每日必做&推荐剧单
    "task": ("L2tNbbMUCa9UNjsB7wFcZ1IJnsd", "tblFKikt11z0KXml"),    # 短剧投放任务表（出单）
}


class GatewayError(RuntimeError):
    """网关瞬态错误（502/503/504 等），可重试/可降级。"""


# 网关层瞬态错误：502 Bad Gateway（ CDN / tengine 偶发）、503、504、429
_GATEWAY_CODES = (429, 500, 502, 503, 504)


def _get(url: str, timeout: int = 30, tries: int = 4, vpn: bool = False) -> str:
    """带退避重试的 GET（v2.1.0：请求级代理分流）。

    - vpn=False（默认，二组/三组看板、上新监控等其它榜单）：强制直连，
      忽略环境变量与系统代理，避免 VPN 开启时拖慢或误拦截国内看板。
    - vpn=True：仅订单榜等需 VPN 的源显式走本机 v2rayN/xray 代理。
    看板挂在 WorkBuddy 应用网关后，偶发 502 Bad Gateway（tengine/CDN 层瞬态），
    单次请求会直接抛 HTTPError 502。这里对网关瞬态码做指数退避重试，
    全部失败才抛 GatewayError，交由上层沿用缓存降级。
    """
    from . import orderrank as OR
    opener = OR.vpn_opener() if vpn else OR.direct_opener()
    last = None
    for i in range(max(1, tries)):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = "HTTP %d %s" % (e.code, (e.reason or "")[:40])
            if e.code in _GATEWAY_CODES and i < tries - 1:
                time.sleep(min(1 + i * 1.5, 6))
                continue
            raise GatewayError(last)
        except (urllib.error.URLError, TimeoutError, socket.timeout) as e:
            last = str(e)[:100]
            if i < tries - 1:
                time.sleep(min(1 + i * 1.5, 6))
                continue
            raise GatewayError(last)
    raise GatewayError(last or "请求失败")


# ---------------- 运营看板 ----------------
def fetch_dashboard() -> dict:
    """返回 {generated, today, yesterday:{orders,dramas}, today_data:{...}, rank90}"""
    html = _get(DASHBOARD_URL, 40)
    m = re.search(r"window\.__DRAMA__\s*=\s*(\{.*?\});?\s*</script>", html, re.S)
    if not m:
        raise RuntimeError("看板页面结构变化，未找到数据块")
    data = json.loads(m.group(1))
    daily = data.get("daily") or []
    days = sorted(daily, key=lambda x: x.get("date") or "")
    out = {"generated": data.get("generated_bj"), "today": data.get("today"),
           "year_rank": (data.get("drama_rank") or [])[:20], "days": days}
    if days:
        out["today_data"] = days[-1]
        out["yesterday"] = days[-2] if len(days) > 1 else None
    return out


def fetch_team_dashboard() -> dict:
    """三组短剧数据看板（my-team-drama-dashboard，__TEAM_DATA__）。

    与二组 __DRAMA__ 的差异：字段用 revenue / share_amount，出单明细里的
    发布组是「剧目级 groups[]」而不是每行一个 group_name。这里归一成与
    fetch_dashboard 相同的 {today_data, yesterday, year_rank, days} 结构，
    方便推荐层只写一套口径。
    """
    html = _get(TEAM_DASHBOARD_URL, 40)
    m = re.search(r"window\.__TEAM_DATA__\s*=\s*(\{.*?\});?\s*</script>", html, re.S)
    if not m:
        raise RuntimeError("三组看板页面结构变化，未找到 __TEAM_DATA__ 数据块")
    data = json.loads(m.group(1))
    days = sorted(data.get("days") or [], key=lambda x: x.get("date") or "")

    # 归一每行剧目：group_name 取 groups[0].group_name，金额字段对齐二组
    def norm_day(day):
        if not day:
            return None
        out = dict(day)
        dramas = []
        for x in day.get("dramas") or []:
            y = dict(x)
            y["sum_order_amount"] = y.get("sum_order_amount", y.get("revenue", 0))
            y["sum_share_amount"] = y.get("sum_share_amount", y.get("share_amount", 0))
            if not y.get("group_name"):
                gs = y.get("groups") or []
                y["group_name"] = (gs[0].get("group_name") if gs else "") or ""
            y["group_names"] = [g.get("group_name") for g in (y.get("groups") or [])
                                if g.get("group_name")]
            dramas.append(y)
        out["dramas"] = dramas
        # v2.1.0 修复：三组看板 days[].totals 实际是空对象 {}，顶层 totals 才是全期汇总。
        # 若直接用 day.totals 会得到 order_count=null、sum_order_amount=0，
        # 前端就显示「昨日 2026-12-26：null 单 ¥0；今日：- 单 ¥0」。
        # 这里按当日 dramas[] 明细聚合出正确的订单数、订单金额与分成金额。
        t = dict(out.get("totals") or {})
        t["sum_order_amount"] = t.get("sum_order_amount", t.get("revenue", 0))
        t["sum_share_amount"] = t.get("sum_share_amount", t.get("share_amount", 0))
        agg_count = sum(int(x.get("order_count") or 0) for x in dramas)
        agg_amount = round(sum(float(x.get("sum_order_amount") or 0) for x in dramas), 2)
        agg_share = round(sum(float(x.get("sum_share_amount") or 0) for x in dramas), 2)
        t["order_count"] = int(t.get("order_count") or 0) or agg_count
        t["sum_order_amount"] = round(float(t.get("sum_order_amount") or 0), 2) or agg_amount
        t["sum_share_amount"] = round(float(t.get("sum_share_amount") or 0), 2) or agg_share
        t["order_dramas"] = sum(1 for x in dramas if int(x.get("order_count") or 0) > 0)
        out["totals"] = t
        return out

    norm_days = [norm_day(d) for d in days]
    # 剧目榜：跨日聚合
    rank = {}
    for d in norm_days:
        for x in d.get("dramas") or []:
            k = x.get("serial_name") or ""
            if not k:
                continue
            r = rank.setdefault(k, {"serial_name": k, "app_id": x.get("app_id"),
                                    "app_name": x.get("app_name"), "order_count": 0,
                                    "sum_order_amount": 0.0, "sum_share_amount": 0.0})
            r["order_count"] += int(x.get("order_count") or 0)
            r["sum_order_amount"] += float(x.get("sum_order_amount") or 0)
            r["sum_share_amount"] += float(x.get("sum_share_amount") or 0)
    year_rank = sorted(rank.values(), key=lambda r: -r["order_count"])
    out = {"generated": data.get("generated_at"), "today": data.get("today"),
           "user": data.get("user") or {}, "totals": data.get("totals") or {},
           "year_rank": year_rank[:50], "days": days}
    if norm_days:
        out["today_data"] = norm_days[-1]
        out["yesterday"] = norm_days[-2] if len(norm_days) > 1 else None
    return out


# ---------------- 上新监控面板 ----------------
def fetch_monitor() -> dict:
    """返回 {platform: [{date,title}]}，只保留近 14 天。"""
    html = _get(MONITOR_URL, 40)
    starts = [m.start() for m in re.finditer(r'<div class="platform-card ', html)]
    if not starts:
        raise RuntimeError("监控面板结构变化，未找到平台卡片")
    starts.append(len(html))
    out = {}
    for a, b in zip(starts, starts[1:]):
        blk = html[a:b]
        nm = re.search(r'class="name">([^<]+)</span>', blk)
        if not nm:
            continue
        items = []
        for d, t in re.findall(
                r'class="date drama-date[^"]*">([0-9\-]+)</div>\s*'
                r'<div class="title">(.*?)</div>', blk, re.S):
            items.append({"date": d.strip(),
                          "title": re.sub(r"<[^>]+>", "", t).strip()})
        out[nm.group(1).strip()] = items
    return out


# ---------------- 飞书（可选） ----------------
class Feishu:
    """飞书四表（只读）。

    与 v1.0 的差别：失败不再被静默吞掉。``self.status`` 保留逐资源结论
    （ok / fail + 错误码 + 中文原因 + 修复动作 + 缺失 scope），
    供界面与推荐理由如实标注数据源降级。
    """

    def __init__(self, app_id: str = "", app_secret: str = ""):
        self.app_id = (app_id or "").strip()
        self.app_secret = (app_secret or "").strip()
        self._cli = None
        self.error = ""
        self.status = {}
        self.last_check = None

    @property
    def enabled(self) -> bool:
        return bool(self.app_id and self.app_secret)

    def _client(self):
        from . import feishu_check as FC
        if self._cli is None:
            self._cli = FC.Client(self.app_id, self.app_secret)
        return self._cli

    def token(self) -> str:
        return self._client().token()

    # ---- 全量读取 ----
    def records(self, app_token: str, table_id: str) -> list:
        cli = self._client()
        rows, pt = [], None
        while True:
            p = {"page_size": 500}
            if pt:
                p["page_token"] = pt
            data = cli.get(
                "/bitable/v1/apps/%s/tables/%s/records" % (app_token, table_id), p)
            for it in data.get("items") or []:
                f = it.get("fields") or {}
                row = {k: _flat(v) for k, v in f.items()}
                row["_id"] = it.get("record_id")
                rows.append(row)
            if not data.get("has_more"):
                break
            pt = data.get("page_token")
        return rows

    def all_tables(self) -> dict:
        """拉四表；逐资源记状态，单张失败不影响其他表。"""
        if not self.enabled:
            return {}
        from . import feishu_check as FC
        out, self.error = {}, ""
        for r in FC.RESOURCES:
            st = time.time()
            try:
                rows = self.records(r["app"], r["table"])
                out[r["key"]] = rows
                self.status[r["key"]] = {
                    "key": r["key"], "name": r["name"], "core": r["core"],
                    "status": "ok", "code": 0, "msg": "", "category": "",
                    "reason": "", "fix": [], "need": [], "rows": len(rows),
                    "ms": int((time.time() - st) * 1000),
                }
            except FC.FeishuError as e:
                info = FC.explain(e.code, e.msg)
                out[r["key"]] = []
                st_item = FC.enrich({
                    "key": r["key"], "name": r["name"], "core": r["core"],
                    "status": "fail", "code": e.code, "msg": e.msg,
                    "category": info["category"], "reason": info["reason"],
                    "fix": info["fix"], "link": info.get("link", ""),
                    "need": [r["scope"]] if r.get("scope") else [],
                    "rows": 0, "ms": int((time.time() - st) * 1000),
                }, self.app_id)
                self.status[r["key"]] = st_item
                self.error = (self.error + "；" if self.error else "") + \
                    "%s：%s" % (r["name"], info["reason"])
            except Exception as e:
                out[r["key"]] = []
                self.status[r["key"]] = {
                    "key": r["key"], "name": r["name"], "core": r["core"],
                    "status": "fail", "code": -1, "msg": str(e),
                    "category": "unknown", "reason": "异常：%s" % e,
                    "fix": ["把该信息发我"], "need": [], "rows": 0,
                    "ms": int((time.time() - st) * 1000),
                }
        return out

    def status_summary(self) -> dict:
        """给上下文/界面用的轻量摘要。"""
        items = list(self.status.values())
        if not items:
            return {"ok": False, "configured": self.enabled, "ready": [],
                    "blocked": [], "core_ok": 0, "core_total": 4, "items": []}
        core = [x for x in items if x.get("core")]
        return {
            "ok": all(x["status"] == "ok" for x in core) and not
                  [x for x in items if x["status"] != "ok"],
            "configured": True,
            "ready": [x["name"] for x in items if x["status"] == "ok"],
            "blocked": [x["name"] for x in items if x["status"] != "ok"],
            "core_ok": len([x for x in core if x["status"] == "ok"]),
            "core_total": len(core),
            "error": self.error,
            "items": items,
        }

    def check(self) -> dict:
        """完整接入检测（发请求，逐资源探测）。"""
        from . import feishu_check as FC
        self.last_check = FC.check(self.app_id, self.app_secret)
        return self.last_check


def _flat(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, list):
        if not v:
            return ""
        if isinstance(v[0], str):
            return "/".join(v)
        parts = []
        for x in v:
            if isinstance(x, dict):
                parts.append(str(x.get("text") or x.get("name") or x.get("value") or ""))
            else:
                parts.append(str(x))
        return "/".join([p for p in parts if p])
    if isinstance(v, dict):
        for k in ("text", "value", "name", "date"):
            if k in v:
                return _flat(v[k])
        return json.dumps(v, ensure_ascii=False)
    return str(v)
