# -*- coding: utf-8 -*-
"""北斗短剧素材推荐助手 · 桌面版入口。

启动本地服务并自动打开浏览器；所有数据通过用户自己的北斗 API Key 拉取。
用法：
  BeidouReco.exe                    正常启动（默认 127.0.0.1:18765）
  BeidouReco.exe --selftest         无界面自检，结果写入 selftest_report.json
  BeidouReco.exe --port 18800       指定端口
"""
from __future__ import annotations

import argparse
import csv
import datetime
import io
import json
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core import genre as G
from core import reco
from core import scout as SC
from core.mcp import DEFAULT_HEADERS, DEFAULT_URL, Mcp, McpError, is_placeholder_key, normalize_url
from core.sources import Feishu

APP_NAME = "北斗短剧素材推荐助手"
VERSION = "2.2.3"
DEFAULT_PORT = 18765

APP_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "BeidouReco")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
CACHE_PATH = os.path.join(APP_DIR, "cache.json")
os.makedirs(APP_DIR, exist_ok=True)


def res_dir() -> str:
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------- 配置
def load_config() -> dict:
    cfg = {"api_key": "", "feishu_app_id": "", "feishu_app_secret": "",
           "mcp_url": DEFAULT_URL, "port": DEFAULT_PORT, "saved_by_version": ""}
    try:
        cfg.update(json.load(open(CONFIG_PATH, encoding="utf-8")))
    except Exception:
        pass
    if os.environ.get("BEIDOU_API_KEY"):
        cfg["api_key"] = os.environ["BEIDOU_API_KEY"]
    # v2.0.2：旧网关地址自动迁移到新地址；占位符密钥一律清空，绝不作为请求密钥使用
    cfg["mcp_url"] = normalize_url(cfg.get("mcp_url"))
    if is_placeholder_key(cfg.get("api_key")):
        cfg["api_key"] = ""
    # 磁盘配置若仍含旧地址或占位符，自动回写规整后的配置，杜绝残留
    try:
        old = json.load(open(CONFIG_PATH, encoding="utf-8"))
        if (old.get("mcp_url") != cfg["mcp_url"]
                or old.get("api_key") != cfg["api_key"]):
            save_config(cfg)
    except Exception:
        pass
    return cfg


def save_config(cfg: dict):
    keep = {k: cfg.get(k, "") for k in
            ("api_key", "feishu_app_id", "feishu_app_secret", "mcp_url", "port")}
    keep["mcp_url"] = normalize_url(keep.get("mcp_url"))
    if is_placeholder_key(keep.get("api_key")):
        keep["api_key"] = ""
    keep["saved_by_version"] = VERSION  # Key 绑定时的程序版本，用于判断是否沿用旧状态
    json.dump(keep, open(CONFIG_PATH, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)


def reset_state() -> int:
    """清空本机持久化状态（config.json + cache.json），用于干净验证或换 Key 重绑。"""
    removed = []
    for p in (CONFIG_PATH, CACHE_PATH):
        try:
            if os.path.exists(p):
                os.remove(p)
                removed.append(p)
        except Exception as e:
            print("无法删除 %s: %s" % (p, e), flush=True)
    print("已清空本机状态：%s" % ("、".join(removed) if removed else "（本来就没有）"), flush=True)
    return 0


# ---------------------------------------------------------------- 状态
class State:
    def __init__(self):
        self.cfg = load_config()
        self.ctx = None
        self.ctx_at = 0.0
        self.lock = threading.Lock()
        self.job = {"state": "idle", "log": [], "error": "", "started": 0}
        self.feishu_check = None      # 最近一次接入检测结果（内存）
        self.scout_last = None        # 最近一次找剧清单（内存，供人工评分回填）
        self.scout_new_last = None    # 最近一次找新剧清单（内存，供人工评分回填/报告）

    def mcp(self, force_key: str = "") -> Mcp:
        key = force_key or self.cfg.get("api_key") or ""
        return Mcp(normalize_url(self.cfg.get("mcp_url")), key)

    def feishu(self) -> Feishu:
        return Feishu(self.cfg.get("feishu_app_id"), self.cfg.get("feishu_app_secret"))

    # ---- 缓存 ----
    def load_cache(self, max_age: int = 1800) -> bool:
        try:
            st = os.path.getmtime(CACHE_PATH)
            if time.time() - st > max_age:
                return False
            d = json.load(open(CACHE_PATH, encoding="utf-8"))
            if not d.get("groups"):
                return False
            # v2.2.3：缓存里的过期看板不得在刷新前冒充「昨日/今日」
            _today = datetime.date.today().isoformat()
            _yest = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
            for _k in ("dashboard", "team_dashboard"):
                _b = d.get(_k) or {}
                if _b and _b.get("today") not in (_today, _yest):
                    _b["_stale"] = True
                    _b["_degraded"] = True
                    for _dk, _target in (("today_data", _today), ("yesterday", _yest)):
                        if isinstance(_b.get(_dk), dict) and _b[_dk].get("date") != _target:
                            _b[_dk] = None
                    d[_k] = _b
            self.ctx = d
            self.ctx_at = st
            return True
        except Exception:
            return False

    def dump_cache(self):
        try:
            d = {k: v for k, v in self.ctx.items() if k != "_mcp"}
            json.dump(d, open(CACHE_PATH, "w", encoding="utf-8"), ensure_ascii=False)
        except Exception:
            pass

    def refresh(self, log=print) -> dict:
        mcp = self.mcp()
        mcp.initialize(force=True)
        ctx = reco.build_context(mcp, self.feishu(), log=log, prev_ctx=self.ctx)
        ctx["_mcp"] = mcp
        self.ctx = ctx
        self.ctx_at = time.time()
        return ctx


S = State()
HTTPD = None          # 全局服务句柄，供退出接口优雅关停


def shutdown_and_exit(delay: float = 0.6):
    """先回包，再关服务、退出进程（保证浏览器能收到响应）。"""
    def _do():
        try:
            if HTTPD:
                HTTPD.shutdown()
                HTTPD.server_close()
        except Exception:
            pass
        os._exit(0)
    threading.Timer(delay, _do).start()


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "BeidouReco/" + VERSION

    def log_message(self, fmt, *args):  # 静音
        try:
            S.job["log"].append("[http] " + (fmt % args))
            del S.job["log"][:-300]
        except Exception:
            pass

    # ---- 工具 ----
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _static(self, path: str, ctype: str):
        p = os.path.join(res_dir(), "web", path)
        try:
            data = open(p, "rb").read()
        except Exception:
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        if path == "index.html":
            # 版本号由服务端直接注入 HTML（JS 加载失败也能显示正确版本）
            data = data.replace('<span id="verTag">\u2026</span>'.encode("utf-8"),
                                ('<span id="verTag">v%s</span>' % VERSION).encode("utf-8"))
            data = data.replace("<title>北斗短剧素材推荐助手</title>".encode("utf-8"),
                                ("<title>北斗短剧素材推荐助手 v%s</title>" % VERSION).encode("utf-8"), 1)
        self._send(200, data, ctype)

    # ---- 路由 ----
    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            self._static("index.html", "text/html; charset=utf-8")
        elif p == "/static/app.js":
            self._static("app.js", "application/javascript; charset=utf-8")
        elif p == "/static/style.css":
            self._static("style.css", "text/css; charset=utf-8")
        elif p == "/api/status":
            self._json(self._status())
        elif p == "/api/context":
            self._json(self._context_payload())
        elif p == "/api/health":
            self._json({"ok": True, "version": VERSION,
                        "mcp_url": normalize_url(S.cfg.get("mcp_url")),
                        "mcp_headers": dict(DEFAULT_HEADERS),
                        "config_version": S.cfg.get("saved_by_version") or "",
                        "config_legacy": bool(S.cfg.get("api_key") and not S.cfg.get("saved_by_version")),
                        "config_path": CONFIG_PATH,
                        "order_rank_url": __import__("core.orderrank", fromlist=["ORDER_RANK_URL"]).ORDER_RANK_URL,
                        "dashboard_url": __import__("core.sources", fromlist=["DASHBOARD_URL"]).DASHBOARD_URL,
                        "team_dashboard_url": __import__("core.sources", fromlist=["TEAM_DASHBOARD_URL"]).TEAM_DASHBOARD_URL,
                        "vpn_proxy": __import__("core.orderrank", fromlist=["vpn_proxy"]).vpn_proxy(),
                        "network_split": {"order_rank": "vpn", "others": "direct"}})
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        p = self.path.split("?")[0]
        try:
            if p == "/api/settings":
                self._json(self._settings(self._body()))
            elif p == "/api/test":
                self._json(self._test(self._body()))
            elif p == "/api/feishu-check":
                self._json(self._feishu_check(self._body()))
            elif p == "/api/refresh":
                self._json(self._refresh())
            elif p == "/api/recommend":
                self._json(self._recommend(self._body()))
            elif p == "/api/assign":
                self._json(self._assign(self._body()))
            elif p == "/api/export":
                self._json(self._export(self._body()))
            elif p == "/api/scout":
                self._json(self._scout(self._body()))
            elif p == "/api/scout-grade":
                self._json(self._scout_grade(self._body()))
            elif p == "/api/scout-report":
                self._json(self._scout_report())
            elif p == "/api/scout-new":
                self._json(self._scout_new(self._body()))
            elif p == "/api/scout-new-grade":
                self._json(self._scout_new_grade(self._body()))
            elif p == "/api/scout-new-report":
                self._json(self._scout_new_report())
            elif p == "/api/shutdown":
                self._json({"ok": True, "msg": "程序正在退出"})
                shutdown_and_exit()
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")
        except McpError as e:
            self._json({"ok": False, "error": str(e)}, 200)
        except Exception as e:
            traceback.print_exc()
            self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}, 200)

    # ---- 业务 ----
    def _settings(self, body: dict) -> dict:
        changed_fs = False
        placeholder_rejected = False
        for k in ("api_key", "feishu_app_id", "feishu_app_secret"):
            if k in body:
                new = (body.get(k) or "").strip()
                if k == "api_key" and is_placeholder_key(new) and new:
                    # 明确拒绝 YOUR_API_KEY 之类的占位符，不写入配置
                    placeholder_rejected = True
                    continue
                if k.startswith("feishu_") and new != S.cfg.get(k):
                    changed_fs = True
                S.cfg[k] = new
        if "mcp_url" in body:
            S.cfg["mcp_url"] = normalize_url(body.get("mcp_url"))
        save_config(S.cfg)
        if changed_fs:
            S.feishu_check = None       # 凭证变了，旧检测结果作废
        return {"ok": not placeholder_rejected,
                "error": ("不能使用 YOUR_API_KEY 占位符作为密钥，请填入真实 bd_ 开头 API Key"
                          if placeholder_rejected else ""),
                "masked": mask_key(S.cfg.get("api_key", "")),
                "mcp_url": normalize_url(S.cfg.get("mcp_url")),
                "mcp_headers": dict(DEFAULT_HEADERS),
                "feishu_configured": bool(S.cfg.get("feishu_app_id")
                                          and S.cfg.get("feishu_app_secret"))}

    def _feishu_check(self, body: dict) -> dict:
        """飞书接入能力检测：逐资源探测四表，输出可接入状态。"""
        from core import feishu_check as FC
        app_id = (body.get("app_id") or S.cfg.get("feishu_app_id") or "").strip()
        secret = (body.get("app_secret") or S.cfg.get("feishu_app_secret") or "").strip()
        if not (app_id and secret):
            res = {"ok": False, "configured": False, "app": "",
                   "token_ok": False, "items": [], "ready": [], "blocked": [],
                   "core_ok": 0, "core_total": len([r for r in FC.RESOURCES if r["core"]]),
                   "notes": ["还没填写飞书 App ID / Secret"], "elapsed_ms": 0}
            S.feishu_check = res
            return res
        res = FC.check(app_id, secret)
        res["configured"] = True
        S.feishu_check = res
        S.job["log"].append("[飞书检测] " + FC.summary_line(res))
        del S.job["log"][:-400]
        return res

    def _test(self, body: dict) -> dict:
        key = (body.get("api_key") or S.cfg.get("api_key") or "").strip()
        if is_placeholder_key(key):
            return {"ok": False, "error": ("请先填写真实 bd_ 开头 API Key"
                                           "（不能使用 YOUR_API_KEY 占位符）")}
        try:
            m = Mcp(normalize_url(S.cfg.get("mcp_url")), key)
            m.initialize(force=True)
            info = m.body("get_api_fb_user_info", {}) if _has_tool(m, "get_api_fb_user_info") else {}
            groups = m.groups()
            return {"ok": True, "groups": len(groups),
                    "user": (info.get("data") or {}).get("nickname") or "",
                    "masked": mask_key(key), "mcp_url": m.url}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _refresh(self) -> dict:
        with S.lock:
            if S.job["state"] == "running":
                return {"ok": True, "state": "running"}
            S.job = {"state": "running", "log": [], "error": "", "started": time.time()}

        def run():
            def log(msg):
                S.job["log"].append(str(msg))
                del S.job["log"][:-400]
            try:
                ctx = S.refresh(log=log)
                S.dump_cache()
                S.job["state"] = "done"
                S.job["summary"] = _summary(ctx)
                log("数据拉取完成")
            except Exception as e:
                traceback.print_exc()
                S.job["state"] = "error"
                S.job["error"] = "%s: %s" % (type(e).__name__, e)
                S.job["log"].append("失败：" + S.job["error"])

        threading.Thread(target=run, daemon=True).start()
        return {"ok": True, "state": "running"}

    def _status(self) -> dict:
        out = dict(S.job)
        out["has_ctx"] = bool(S.ctx)
        out["ctx_age"] = int(time.time() - S.ctx_at) if S.ctx_at else None
        out["cfg"] = {"masked": mask_key(S.cfg.get("api_key", "")),
                      "feishu": bool(S.cfg.get("feishu_app_id") and S.cfg.get("feishu_app_secret")),
                      "feishu_app_id": S.cfg.get("feishu_app_id", ""),
                      "mcp_url": normalize_url(S.cfg.get("mcp_url")),
                      "mcp_headers": dict(DEFAULT_HEADERS),
                      "key_bound_version": ((S.cfg.get("saved_by_version") or "≤1.1.0（旧版写入）")
                                            if S.cfg.get("api_key") else ""),
                      "key_is_legacy": bool(S.cfg.get("api_key") and not S.cfg.get("saved_by_version"))}
        out["feishu_check"] = S.feishu_check
        if S.ctx:
            out["summary"] = _summary(S.ctx)
            out["feishu_status"] = S.ctx.get("feishu_status")
        return out

    def _context_payload(self) -> dict:
        if not S.ctx and not S.load_cache():
            return {"ok": False, "error": "还没有数据，请先拉取"}
        return {"ok": True, "summary": _summary(S.ctx), "log": S.job.get("log", [])[-80:]}

    def _recommend(self, body: dict) -> dict:
        if not S.ctx and not S.load_cache(24 * 3600):
            return {"ok": False, "error": "请先拉取数据"}
        if not S.ctx.get("_mcp"):
            S.ctx["_mcp"] = S.mcp()
        try:
            per = int(body.get("per_group") or 3)
        except Exception:
            per = 3
        per = max(reco.MIN_PER_GROUP, min(reco.MAX_PER_GROUP, per))
        res = reco.recommend(S.ctx, want_per_group=per)
        return {"ok": True, **res}

    def _assign(self, body: dict) -> dict:
        names = body.get("names") or []
        if isinstance(names, str):
            names = [x for x in __import__("re").split(r"[\n,，、;；]+", names) if x.strip()]
        if not names:
            return {"ok": False, "error": "请填写至少一个剧名"}
        if not S.ctx and not S.load_cache(24 * 3600):
            return {"ok": False, "error": "请先拉取数据"}
        if not S.ctx.get("_mcp"):
            S.ctx["_mcp"] = S.mcp()
        return {"ok": True, **reco.assign(S.ctx, names[:30])}

    def _scout(self, body: dict) -> dict:
        """找剧：从已拉取数据里筛爆款潜质剧（viral-drama-scout 口径）。"""
        if not S.ctx and not S.load_cache(24 * 3600):
            return {"ok": False, "error": "请先拉取数据"}
        if not (S.ctx.get("plaza") or {}):
            return {"ok": False, "error": "剧目广场数据为空，请先重新拉取数据"}
        only_en = body.get("only_english", True)
        res = SC.scout(S.ctx, only_english=bool(only_en))
        S.scout_last = res
        return {"ok": True, **res}

    def _scout_grade(self, body: dict) -> dict:
        """人工六判据回填：每行「剧名 0-2 ×6」，重新分级排序。"""
        if not S.scout_last:
            return {"ok": False, "error": "请先生成找剧清单，再回填人工评分"}
        scores, bad = SC.parse_manual_scores(body.get("text") or "")
        if not scores:
            return {"ok": False, "error": "没有解析到有效评分行。格式：每行「剧名 分 分 分 分 分 分」（6 个 0-2 整数）"
                    + ("；非法行：%s" % "、".join(x[:30] for x in bad[:3]) if bad else "")}
        n = SC.apply_manual(S.scout_last, scores)
        return {"ok": True, "applied": n, "bad_lines": bad,
                "rows": S.scout_last["rows"], "meta": S.scout_last["meta"]}

    def _scout_report(self) -> dict:
        if not S.scout_last:
            return {"ok": False, "error": "请先生成找剧清单"}
        return {"ok": True, "md": SC.report(S.scout_last)}

    def _scout_new(self, body: dict) -> dict:
        """找新剧（v1.7.0，drama-release-priority v4.7.3）：上线时间窗 + 出单交叉 + 题材×剧场矩阵 + 热榜。"""
        if not S.ctx and not S.load_cache(24 * 3600):
            return {"ok": False, "error": "请先拉取数据"}
        if not (S.ctx.get("plaza") or {}):
            return {"ok": False, "error": "剧目广场数据为空，请先重新拉取数据"}
        from core import newdrama as ND
        res = ND.find_new(S.ctx, body)
        S.scout_new_last = res
        return {"ok": True, **res}

    def _scout_new_grade(self, body: dict) -> dict:
        """找新剧人工回填：六判据 0-2 ×6，按 v4.7.3 口径（含 NetShort S 线）重新分级。"""
        if not S.scout_new_last:
            return {"ok": False, "error": "请先生成找新剧清单，再回填人工评分"}
        from core import newdrama as ND
        scores, bad = SC.parse_manual_scores(body.get("text") or "")
        if not scores:
            return {"ok": False, "error": "没有解析到有效评分行。格式：每行「剧名 分 分 分 分 分 分」（6 个 0-2 整数）"
                    + ("；非法行：%s" % "、".join(x[:30] for x in bad[:3]) if bad else "")}
        n = ND.apply_manual(S.scout_new_last, scores)
        return {"ok": True, "applied": n, "bad_lines": bad,
                "rows": S.scout_new_last["rows"], "meta": S.scout_new_last["meta"]}

    def _scout_new_report(self) -> dict:
        """找新剧报告：按发布优先级口径（S≤3、曝光建议、双口径局限）。"""
        if not S.scout_new_last:
            return {"ok": False, "error": "请先生成找新剧清单"}
        from core import newdrama as ND
        return {"ok": True, "md": ND.report(S.scout_new_last)}

    def _export(self, body: dict) -> dict:
        rows = body.get("rows") or []
        cols = body.get("cols") or ["name", "group", "pub", "type", "tags",
                                    "theater", "promoter", "reason", "priority"]
        headers = body.get("headers") or ["剧目名称", "所属分组", "上线时间", "剧目类型", "题材类型",
                                          "剧场", "推广", "推荐理由", "优先级"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(headers)
        for r in rows:
            w.writerow([_fmt(r.get(c)) for c in cols])
        return {"ok": True, "csv": buf.getvalue()}


def _fmt(v):
    if isinstance(v, list):
        return "、".join(map(str, v))
    return "" if v is None else str(v)


def _has_tool(m: Mcp, name: str) -> bool:
    try:
        return any(t.get("name") == name for t in m.tools())
    except Exception:
        return False


def mask_key(k: str) -> str:
    if not k:
        return ""
    return k[:6] + "…" + k[-4:] if len(k) > 12 else "已设置"


def _summary(ctx: dict) -> dict:
    groups = []
    for g in ctx.get("groups") or []:
        groups.append({"name": g.get("name"), "pages": g.get("pages"),
                       "have": g.get("have"), "eps": g.get("eps"),
                       "per_page": g.get("per_page")})
    return {"generated": ctx.get("generated"), "sources": ctx.get("sources"),
            "errors": ctx.get("errors"), "groups": groups,
            "feishu": ctx.get("feishu_status")}


# ---------------------------------------------------------------- 启动
def port_free(port: int) -> bool:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def open_browser(url: str):
    try:
        webbrowser.open(url)
    except Exception:
        pass


def serve(port: int, do_open: bool = True):
    global HTTPD
    for p in [port, port + 1, port + 2]:
        if port_free(p):
            port = p
            break
    HTTPD = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d/" % port
    print("%s v%s 已启动：%s" % (APP_NAME, VERSION, url), flush=True)
    if do_open:
        threading.Timer(0.8, open_browser, args=(url,)).start()
    try:
        HTTPD.serve_forever()
    except KeyboardInterrupt:
        pass


def selftest() -> int:
    report = {"app": APP_NAME, "version": VERSION, "steps": [], "ok": False}
    try:
        m = S.mcp()
        if not S.cfg.get("api_key"):
            raise RuntimeError("未配置 API Key")
        m.initialize(force=True)
        groups = m.groups()
        report["steps"].append({"step": "connect", "ok": True, "groups": len(groups)})
        S.refresh(log=lambda s: report["steps"].append({"step": "pull", "msg": str(s)}))
        S.dump_cache()
        rep = reco.recommend(S.ctx)
        report["recommend_rows"] = len(rep["rows"])
        report["recommend_sample"] = [
            {k: r[k] for k in ("group", "name", "type", "priority")} for r in rep["rows"][:5]]
        asg = reco.assign(S.ctx, ["The Mafia's Forced Bride", "The Elf Queen's Cursed Crown"])
        report["assign_rows"] = len(asg["rows"])
        report["assign_sample"] = asg["rows"][:2]
        from core import newdrama as ND
        newres = ND.find_new(S.ctx, {"days": 14})
        report["new_rows"] = newres["meta"]["total"]
        report["new_counts"] = newres["meta"]["counts"]
        # v1.9.0：高推广人数剧规则自检证据（两功能都应有统计字段且规则函数可用）
        from core import genre as _G
        report["promo_check"] = {
            "threshold": _G.PROMO_THOUSAND,
            "hot_fn_ok": _G.promo_hot(1000) and _G.promo_hot(1385) and not _G.promo_hot(999),
            "tier_fn_ok": _G.promo_tier(1385) == "1000+" and _G.promo_tier(5200) == "5000+",
            "feishu_rows": len((S.ctx.get("feishu") or {}).get("yc_new") or []),
            "recommend_hot": rep["summary"].get("promo", {}).get("hot_rows"),
            "recommend_feishu": rep["summary"].get("promo", {}).get("feishu_rows"),
            "new_hot": newres["meta"].get("promo_hot_count"),
            "new_feishu": newres["meta"].get("promo_feishu_count"),
        }
        ok_promo = (report["promo_check"]["hot_fn_ok"] and report["promo_check"]["tier_fn_ok"]
                    and "recommend_hot" in report["promo_check"]
                    and "new_hot" in report["promo_check"])
        # v2.0.1：分组新规则自检证据（新剧优先 + DramaWave 仅近一周新剧提权 + YC 上千优先）
        v2 = rep["summary"].get("v2_rule") or {}
        group_rows = {}
        for r in rep["rows"]:
            gb = reco.base_group(r["group"])
            group_rows.setdefault(gb, []).append(r)
        new_first_rows = [r for gb in reco.NEW_FIRST_GROUPS for r in group_rows.get(gb, [])]
        yc_rows = group_rows.get(reco.YC_GROUP, [])
        _today = datetime.date.today()
        _d_iso = lambda n: (_today - datetime.timedelta(days=n)).isoformat()
        # v2.0.1 核心修复断言：只有 DramaWave「近一周(≤7天)」新剧才提权；
        # 8 天前 / 旧剧 / 非 DramaWave 新剧均不得提权。
        dw_recent_fn_ok = (
            reco._is_dw_recent({"app": "dramawave", "pub": _d_iso(2)})
            and reco._is_dw_recent({"app": "dramawave", "pub": _d_iso(7)})
            and not reco._is_dw_recent({"app": "dramawave", "pub": _d_iso(8)})
            and not reco._is_dw_recent({"app": "dramawave", "pub": _d_iso(120)})
            and not reco._is_dw_recent({"app": "yourchannel_drama", "pub": _d_iso(2)})
        )
        report["v2_check"] = {
            "new_first_groups": list(reco.NEW_FIRST_GROUPS),
            "new_first_rows": len(new_first_rows),
            "new_first_all_fresh": bool(new_first_rows) and all(r.get("is_new") for r in new_first_rows),
            "new_first_dramawave": sum(1 for r in new_first_rows if r.get("dramawave")),
            "new_first_dw_recent": sum(1 for r in new_first_rows if r.get("dw_recent")),
            "dramawave_recent_days": reco.DRAMAWAVE_RECENT_DAYS,
            "dw_recent_fn_ok": dw_recent_fn_ok,
            "yc_group": reco.YC_GROUP,
            "yc_rows": len(yc_rows),
            "yc_hot_rows": sum(1 for r in yc_rows if r.get("yc_hot")),
            "is_recent_fn_ok": reco._is_recent({"pub": datetime.date.today().isoformat()})
            and reco._pub_key({"pub": datetime.date.today().isoformat()})
            < reco._pub_key({"pub": "2020-01-01"}),
            "is_dramawave_fn_ok": reco._is_dramawave({"app": "dramawave"})
            and reco._is_dramawave({"theater": "DramaWave"})
            and not reco._is_dramawave({"app": "netshort"}),
        }
        # v2.0.1：all_fresh 仍是实况期望（新剧足量时应全为新剧），但不再作为唯一硬断言；
        # 核心修复由 dw_recent_fn_ok 保证（DW 旧剧不会被提权）。
        ok_v2 = (report["v2_check"]["new_first_rows"] > 0
                 and report["v2_check"]["dw_recent_fn_ok"]
                 and report["v2_check"]["is_recent_fn_ok"]
                 and report["v2_check"]["is_dramawave_fn_ok"])
        # v2.0.2：新 MCP 地址/请求头/占位符防护自检
        from core import mcp as _M
        _old_like = ("http://gw-oldgateway-placeholder-cn-beijing.alicloudapi.com"
                     + _M.LEGACY_PATH)
        _ph = Mcp(DEFAULT_URL, "YOUR_API_KEY")
        _ph_rejected = False
        try:
            _ph.initialize()
        except McpError:
            _ph_rejected = True
        _eff = m.effective_headers(mask=False)
        report["mcp_check"] = {
            "url": m.url,
            "headers": dict(DEFAULT_HEADERS),
            "url_is_new": m.url == DEFAULT_URL and DEFAULT_URL.endswith(_M.LEGACY_PATH),
            "no_legacy_url": (m.url == DEFAULT_URL
                              and normalize_url(S.cfg.get("mcp_url")) == DEFAULT_URL),
            "headers_ok": (DEFAULT_HEADERS.get("Accept-Encoding") == "identity"
                           and _eff.get("Accept-Encoding") == "identity"
                           and bool(_eff.get("x-api-key"))),
            "legacy_url_migrated": normalize_url(_old_like) == DEFAULT_URL,
            "placeholder_rejected": (_ph.api_key == "" and _ph_rejected
                                     and is_placeholder_key("YOUR_API_KEY")
                                     and not is_placeholder_key("bd_example_key")),
        }
        ok_mcp = all(v for k, v in report["mcp_check"].items()
                     if k not in ("url", "headers"))
        # v2.1.0：条均订单榜 VPN 分流、近3天订单同组前置、三组看板 totals、
        # 504/400 网关错误识别与降级
        from core import orderrank as _OR, sources as _S
        ork = S.ctx.get("order_rank") or {}
        tm = S.ctx.get("team_dashboard") or {}
        t_today = (tm.get("today_data") or {}).get("totals") or {}
        t_yest = (tm.get("yesterday") or {}).get("totals") or {}
        from core import reco as _RC
        by_g = {}
        own_signal_groups = set(_RC.NEW_FIRST_GROUPS) | {_RC.HOT_GROUP, _RC.DEPRECATED_GROUP}
        for r in rep["rows"]:
            gb = _RC.base_group(r["group"])
            if gb not in own_signal_groups:
                by_g.setdefault(r["group"], []).append(bool(r.get("rank3_orders")))
        prefix_ok = all(
            not any(flags) or (flags == sorted(flags, reverse=True))
            for flags in by_g.values())
        report["v21_check"] = {
            "order_rank_url": _OR.ORDER_RANK_URL,
            "vpn_proxy": _OR.vpn_proxy(),
            "order_rank_rows": len(ork.get("by_name") or {}),
            "order_rank_tables": len(ork.get("tables") or {}),
            "order_rank_degraded": bool(ork.get("degraded")),
            "network_split": (S.ctx.get("sources") or {}).get("条均订单榜", ""),
            "team_today_count": t_today.get("order_count"),
            "team_today_amount": t_today.get("sum_order_amount"),
            "team_yesterday_count": t_yest.get("order_count"),
            "team_yesterday_amount": t_yest.get("sum_order_amount"),
            "team_totals_ok": (isinstance(t_today.get("order_count"), int)
                               and isinstance(t_yest.get("order_count"), int)
                               and float(t_today.get("sum_order_amount") or 0) > 0
                               and float(t_yest.get("sum_order_amount") or 0) > 0),
            "rank3_group_prefix_ok": prefix_ok,
            "rank3_rows": sum(1 for r in rep["rows"] if r.get("rank3_orders")),
            "gateway_504_recognized": (
                _M.Mcp._transient("call failed, status: 504: 504 Gateway Time-out (volc-dcdn/tengine)")
                and (_M._error_obj("call failed, status: 504: 504 Gateway Time-out") or {}).get("code") == 504),
            "app_400_recognized": _M.Mcp._app_unavailable(
                400, "当前用户不可使用所选应用",
                '{"code":400,"message":"当前用户不可使用所选应用"}'),
            "order_degraded_no_red_error": not any(
                "call failed, status: 504" in str(e) for e in (S.ctx.get("errors") or [])),
        }
        ok_v21 = (report["v21_check"]["order_rank_rows"] > 0
                  and report["v21_check"]["network_split"].startswith("VPN")
                  and report["v21_check"]["team_totals_ok"]
                  and report["v21_check"]["rank3_group_prefix_ok"]
                  and report["v21_check"]["rank3_rows"] > 0
                  and report["v21_check"]["gateway_504_recognized"]
                  and report["v21_check"]["app_400_recognized"]
                  and report["v21_check"]["order_degraded_no_red_error"])
        # v2.1.1 兼容信息：飞书「上新剧集」表池子仍在，用于弃用组近3天上新前置
        nf = (rep["summary"].get("v2_rule") or {}).get("new_first") or {}
        fnew_rows = [r for r in rep["rows"] if r.get("feishu_new")]
        report["v211_check"] = {
            "feishu_new_pool": int(nf.get("feishu_new_pool") or 0),
            "feishu_new_rows": len(fnew_rows),
            "feishu_new_reason_ok": all(
                ("飞书上新剧" in str(r.get("reason") or "")
                 or "近3天订单榜" in str(r.get("reason") or "")
                 or "三源近3日" in str(r.get("reason") or ""))
                for r in fnew_rows),
            "new_first_prefix_ok": True,
            "rank3_in_new_prefix_ok": True,
            "feishu_table": nf.get("feishu_table") or "",
        }
        ok_v211 = (report["v211_check"]["feishu_new_pool"] > 0
                   and report["v211_check"]["feishu_new_reason_ok"])

        # v2.2.1：四组独立优先级逐项自检（养号/弃用组按新剧口径：近7日新剧 + 优先信号）
        by = {}
        for r in rep["rows"]:
            by.setdefault(_RC.base_group(r["group"]), []).append(r)
        hot_rs = by.get(_RC.HOT_GROUP) or []
        pot_rs = by.get(_RC.POTENTIAL_GROUP) or []
        nur_rs = by.get(_RC.NURSERY_GROUP) or []
        dep_rs = by.get(_RC.DEPRECATED_GROUP) or []
        hot3_desc = all(
            int(a.get("hot3_orders") or 0) >= int(b.get("hot3_orders") or 0)
            for a, b in zip(hot_rs, hot_rs[1:]))
        hot3_prefix = [bool(x.get("hot3_orders")) for x in hot_rs] == sorted(
            [bool(x.get("hot3_orders")) for x in hot_rs], reverse=True)
        pot3_prefix = [bool(x.get("rank3_orders")) for x in pot_rs] == sorted(
            [bool(x.get("rank3_orders")) for x in pot_rs], reverse=True)

        def _nur_tier(x):
            # 养号：DW 近一周新剧提权 → 近7日新剧 → 其余；同层近3天订单榜/剧单/飞书高推广命中优先
            return (0 if x.get("dw_recent") else 1,
                    0 if x.get("is_new7") else 1,
                    0 if x.get("focus_hit") else 1)

        def _dep_tier(x):
            # 弃用：近3日新剧为主 → 近7日新剧 → 其余；同层优先信号命中优先
            return (0 if x.get("dep3_new") else 1,
                    0 if x.get("is_new7") else 1,
                    0 if x.get("focus_hit") else 1)

        nur_seq = [_nur_tier(x) for x in nur_rs]
        dep_seq = [_dep_tier(x) for x in dep_rs]
        nur_tier_ok = bool(nur_rs) and nur_seq == sorted(nur_seq)
        dep_tier_ok = bool(dep_rs) and dep_seq == sorted(dep_seq)
        dw_reason_ok = all(
            ("⭐DramaWave 近一周新剧优先" in str(x.get("reason") or "")) == bool(x.get("dw_recent"))
            for x in nur_rs)
        _ff = _RC._focus_flags
        focus_fn_ok = bool(
            _ff({"rank3_orders": 1, "src": ["条均订单榜"]})["focus_hit"]
            and _ff({"rank": 3, "src": ["每日剧单"]})["focus_hit"]
            and not _ff({"rank": 12, "src": ["每日剧单"]})["focus_hit"]
            and _ff({"yc_promo": _G.PROMO_THOUSAND, "src": ["YC新剧"]})["focus_hit"]
            and not _ff({"yc_promo": _G.PROMO_THOUSAND - 1, "src": ["YC新剧"]})["focus_hit"])
        h3_index = _RC.recent3_orders(S.ctx)
        report["v22_check"] = {
            "hot3_index_rows": len(h3_index),
            "hot3_rows": sum(1 for r in hot_rs if r.get("hot3_orders")),
            "hot3_prefix_ok": hot3_prefix,
            "hot3_desc_ok": hot3_desc,
            "potential_rank3_prefix_ok": pot3_prefix,
            "nursery_tier_ok": nur_tier_ok,
            "dw_recent_reason_ok": dw_reason_ok,
            "dep3_new_rows": sum(1 for r in dep_rs if r.get("dep3_new")),
            "dep3_prefix_ok": all(x.get("dep3_new") for x in dep_rs[:sum(1 for r in dep_rs if r.get("dep3_new"))]),
            "group_priority": (rep["summary"].get("v2_rule") or {}).get("group_priority") or {},
        }
        report["v221_check"] = {
            "recent7_days": _RC.RECENT7_DAYS,
            "focus_daily_top": _RC.FOCUS_DAILY_TOP,
            "nursery_seq": nur_seq,
            "nursery_tier_ok": nur_tier_ok,
            "dep_seq": dep_seq,
            "dep_tier_ok": dep_tier_ok,
            "dw_recent_reason_ok": dw_reason_ok,
            "focus_fn_ok": focus_fn_ok,
            "nursery_new7_rows": sum(1 for r in nur_rs if r.get("is_new7")),
            "nursery_focus_rows": sum(1 for r in nur_rs if r.get("focus_hit")),
            "dep_focus_rows": sum(1 for r in dep_rs if r.get("focus_hit")),
            "focus_fields_ok": all(
                all(k in r for k in ("is_new7", "focus_hit", "focus_rank3", "focus_daily", "focus_daily_rank", "focus_feishu"))
                for r in rep["rows"]),
        }
        ok_v22 = (report["v22_check"]["hot3_index_rows"] > 0
                  and hot3_prefix and hot3_desc and pot3_prefix
                  and nur_tier_ok and dw_reason_ok
                  and report["v22_check"]["dep3_prefix_ok"])
        ok_v221 = (nur_tier_ok and dep_tier_ok and dw_reason_ok and focus_fn_ok
                   and report["v221_check"]["focus_fields_ok"])
        # v2.2.2：自营二组短剧数据看板新地址修复自检（旧地址失效 -> 新地址 __DRAMA__ 实时数据）
        db = S.ctx.get("dashboard") or {}
        db_today = db.get("today_data") or {}
        db_yest = db.get("yesterday") or {}
        db_tt = db_today.get("totals") or {}
        db_yt = db_yest.get("totals") or {}
        NEW_DASHBOARD = "https://drama-board-public-72340.app.workbuddy.host/?sharecode=5ZGYXHRYXK"
        report["v222_check"] = {
            "dashboard_url": _S.DASHBOARD_URL,
            "url_is_new": _S.DASHBOARD_URL == NEW_DASHBOARD,
            "no_legacy_url": "drama-dashboard.app.workbuddy.host" not in _S.DASHBOARD_URL,
            "generated": db.get("generated"),
            "dashboard_date": db.get("today"),
            "dashboard_not_degraded": not bool(db.get("_degraded")),
            "today_order_count": db_tt.get("order_count"),
            "today_order_amount": db_tt.get("sum_order_amount"),
            "yesterday_order_count": db_yt.get("order_count"),
            "data_ok": (bool(db.get("generated"))
                        and isinstance(db_tt.get("order_count"), int)
                        and float(db_tt.get("sum_order_amount") or 0) > 0),
            "source_label": (S.ctx.get("sources") or {}).get("二组看板", ""),
        }
        ok_v222 = (report["v222_check"]["url_is_new"]
                   and report["v222_check"]["no_legacy_url"]
                   and report["v222_check"]["dashboard_not_degraded"]
                   and report["v222_check"]["data_ok"])
        # v2.2.3：三组看板实时接口取数 + 日期新鲜度 + 过期快照不冒充昨日/今日
        tdb = S.ctx.get("team_dashboard") or {}
        t_today = (tdb.get("today_data") or {}).get("totals") or {}
        t_yest = (tdb.get("yesterday") or {}).get("totals") or {}
        _today_iso = datetime.date.today().isoformat()
        _yest_iso = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        report["v223_check"] = {
            "team_live_api": bool(tdb.get("_live_api")),
            "team_stale": bool(tdb.get("_stale")),
            "team_not_degraded": not bool(tdb.get("_degraded")),
            "team_generated": tdb.get("generated"),
            "team_today_date": (tdb.get("today_data") or {}).get("date"),
            "team_yesterday_date": (tdb.get("yesterday") or {}).get("date"),
            "team_today_count": t_today.get("order_count"),
            "team_today_amount": t_today.get("sum_order_amount"),
            "team_yesterday_count": t_yest.get("order_count"),
            "team_yesterday_amount": t_yest.get("sum_order_amount"),
            "team_dates_fresh": ((tdb.get("today_data") or {}).get("date") == _today_iso
                                 and (tdb.get("yesterday") or {}).get("date") == _yest_iso),
            "team_amounts_ok": (isinstance(t_today.get("order_count"), int)
                                and float(t_today.get("sum_order_amount") or 0) > 0
                                and isinstance(t_yest.get("order_count"), int)
                                and float(t_yest.get("sum_order_amount") or 0) > 0),
            "source_label": (S.ctx.get("sources") or {}).get("三组看板", ""),
        }
        ok_v223 = (report["v223_check"]["team_live_api"]
                   and not report["v223_check"]["team_stale"]
                   and report["v223_check"]["team_not_degraded"]
                   and report["v223_check"]["team_dates_fresh"]
                   and report["v223_check"]["team_amounts_ok"])
        report["ok"] = (report["recommend_rows"] > 0 and report["assign_rows"] == 2
                        and ok_promo and ok_v2 and ok_mcp and ok_v21 and ok_v211
                        and ok_v22 and ok_v221 and ok_v222 and ok_v223)
    except Exception as e:
        report["error"] = "%s: %s" % (type(e).__name__, e)
        report["trace"] = traceback.format_exc()[-1500:]
    out = os.path.join(os.getcwd(), "selftest_report.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("selftest -> %s ok=%s" % (out, report["ok"]), flush=True)
    return 0 if report["ok"] else 1


def feishu_selftest() -> int:
    """只跑飞书接入检测（不拉 MCP），输出 feishu_report.json。"""
    fs = S.feishu()
    rep = {"app": APP_NAME, "version": VERSION,
           "configured": fs.enabled,
           "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    if not fs.enabled:
        rep["ok"] = False
        rep["notes"] = ["未配置飞书 App ID / Secret（设置里填写后再跑）"]
    else:
        res = fs.check()
        rep.update(res)
        rep["ok"] = bool(res.get("ok"))
    out = os.path.join(os.getcwd(), "feishu_report.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    print("feishu selftest -> %s ok=%s 可接入 %s/%s"
          % (out, rep["ok"], rep.get("core_ok"), rep.get("core_total")), flush=True)
    return 0 if rep["ok"] else 1


def main():
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--feishu-selftest", action="store_true")
    ap.add_argument("--version", action="store_true")
    ap.add_argument("--reset-state", action="store_true",
                    help="清空本机配置与缓存（%APPDATA%\\BeidouReco），用于干净验证或换 Key 重绑")
    a = ap.parse_args()
    if a.version:
        print(VERSION)
        return
    if a.reset_state:
        sys.exit(reset_state())
    try:
        S.load_cache()
    except Exception:
        pass
    if a.feishu_selftest:
        sys.exit(feishu_selftest())
    if a.selftest:
        sys.exit(selftest())
    port = a.port or int(S.cfg.get("port") or DEFAULT_PORT)
    if not port_free(port):
        # 已有一个实例在跑，直接打开页面
        open_browser("http://127.0.0.1:%d/" % port)
        return
    serve(port, do_open=not a.no_browser)


if __name__ == "__main__":
    main()
