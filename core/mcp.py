# -*- coding: utf-8 -*-
"""北斗矩阵发布 MCP 客户端（标准 JSON-RPC over HTTP）。

网关（v2.0.2 新地址）：http://gw-dcl1onmm1hkudbgtrtkg-yizpb0zjkbawwv0t13-cn-beijing.alicloudapi.com/mcp-servers/beidou-matrix-publish
请求头：x-api-key = 用户自己的真实 API Key（bd_ 开头）、Accept-Encoding = identity
        严禁把配置模板里的 YOUR_API_KEY 占位符当作密钥发出
注意：
  - 必须用 {"jsonrpc":"2.0","method":"tools/call"} 信封，裸 {"tool","args"} 会返回 202 空体
  - 工具返回的 content[0].text 是「# 标题\n\n"{json}"」包装，需要二次解包
  - 串行调用，429/504 退避重试
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

# v2.0.2：新 MCP 网关地址（与 mcpServers.beidou-matrix-publish.url 一致）
DEFAULT_URL = ("http://gw-dcl1onmm1hkudbgtrtkg-yizpb0zjkbawwv0t13-cn-beijing"
               ".alicloudapi.com/mcp-servers/beidou-matrix-publish")
# 固定请求头（x-api-key 由用户真实密钥动态注入，绝不使用占位符）
DEFAULT_HEADERS = {"Accept-Encoding": "identity"}
# 历史网关识别特征（不含旧地址字面串）：任意旧 gw-*.alicloudapi.com 北斗网关自动迁移到新地址
LEGACY_PATH = "/mcp-servers/beidou-matrix-publish"
LEGACY_HOST_MARK = "alicloudapi.com"
PLACEHOLDER_KEY_TOKENS = ("YOUR_API_KEY", "YOUR-API-KEY", "BD_XXXXXXXXXXXXXXXX", "XXX")


def is_placeholder_key(key: str) -> bool:
    """判断是否为未填写 / 占位符密钥（含 YOUR_API_KEY），不得用于真实请求。"""
    s = (key or "").strip()
    if not s:
        return True
    up = s.upper()
    return any(tok in up for tok in PLACEHOLDER_KEY_TOKENS)


def normalize_url(url: str = "") -> str:
    """把空地址或任意历史北斗网关地址统一归一到新 DEFAULT_URL。"""
    s = (url or "").strip()
    if not s or "YOUR_MCP_URL" in s.upper():
        return DEFAULT_URL
    if (LEGACY_PATH in s and LEGACY_HOST_MARK in s and s != DEFAULT_URL):
        return DEFAULT_URL
    return s


def mask_key(key: str) -> str:
    """密钥脱敏显示（仅用于日志/界面展示，不用于请求）。"""
    s = (key or "").strip()
    if len(s) <= 8:
        return "***"
    return s[:4] + "***" + s[-4:]


class McpError(Exception):
    pass


def _unwrap(text: str):
    """把 '# 标题\n\n"{...}"' 解成 dict。"""
    if not text:
        return None
    s = text.find('"')
    e = text.rfind('"')
    if s < 0 or e <= s:
        return None
    try:
        x = json.loads(text[s:e + 1])
    except Exception:
        return None
    n = 0
    while isinstance(x, str) and n < 5:
        try:
            x = json.loads(x)
        except Exception:
            return None
        n += 1
    return x if isinstance(x, dict) else None


class Mcp:
    def __init__(self, url: str = DEFAULT_URL, api_key: str = ""):
        self.url = normalize_url(url)
        # 占位符（含 YOUR_API_KEY）一律视为未配置，绝不作为请求密钥发出
        self.api_key = "" if is_placeholder_key(api_key) else (api_key or "").strip()
        self._lock = threading.Lock()
        self._inited = False
        self.calls = 0

    def effective_headers(self, mask: bool = True) -> dict:
        """当前实际请求头（默认脱敏），用于配置一致性与自检核对。"""
        h = dict(DEFAULT_HEADERS)
        h["x-api-key"] = (mask_key(self.api_key) if mask and self.api_key
                          else (self.api_key or "<未设置>"))
        return h

    # ---------- 基础通信 ----------
    def _post(self, payload: dict, timeout: int = 90) -> dict:
        if is_placeholder_key(self.api_key):
            raise McpError("未填写有效 API Key（不能使用 YOUR_API_KEY 占位符，请填入真实 bd_ 开头密钥）")
        data = json.dumps(payload).encode()
        req = urllib.request.Request(self.url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        for hk, hv in DEFAULT_HEADERS.items():
            req.add_header(hk, hv)
        req.add_header("x-api-key", self.api_key)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        if not raw.strip():
            raise McpError("网关返回空响应（检查 API Key 是否有效）")
        return json.loads(raw)

    def _rpc(self, method: str, params: dict, timeout: int = 60) -> dict:
        o = self._post({"jsonrpc": "2.0", "id": 1, "method": method,
                        "params": params or {}}, timeout=timeout)
        if "error" in o:
            raise McpError(str(o["error"])[:300])
        return o.get("result") or {}

    def initialize(self, force: bool = False) -> dict:
        if self._inited and not force:
            return {"ok": True}
        if is_placeholder_key(self.api_key):
            raise McpError("未填写有效 API Key（不能使用 YOUR_API_KEY 占位符，请填入真实 bd_ 开头密钥）")
        self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "beidou-reco", "version": "1.0.0"},
        }, timeout=30)
        self._inited = True
        return {"ok": True}

    def tools(self) -> list:
        self.initialize()
        return (self._rpc("tools/list", {}) or {}).get("tools") or []

    # ---------- 业务调用 ----------
    @staticmethod
    def _transient(msg: str) -> bool:
        """网关/CDN 瞬时故障：504/502/503/429/timeout，值得加长退避重试。"""
        m = (msg or "").lower()
        return any(x in m for x in ("504", "502", "503", "gateway time-out",
                                    "timeout", "timed out", "429"))

    def call(self, tool: str, args: dict | None = None, tries: int = 4,
             timeout: int = 90) -> dict:
        """返回工具业务 body（一般含 data/total/code）。

        网关偶发 504（volc-dcdn/tengine）会当作业务 error 返回，不是 HTTPError，
        因此必须在这里识别并退避重试；orders() 另外再做小页降级。
        """
        args = args or {}
        with self._lock:
            self.initialize()
            last = None
            for i in range(tries):
                self.calls += 1
                transient = False
                try:
                    res = self._rpc("tools/call", {"name": tool, "arguments": args},
                                    timeout=timeout)
                except urllib.error.HTTPError as e:
                    last = "HTTP %s" % e.code
                    transient = self._transient(last)
                except McpError as e:
                    last = str(e)
                    transient = self._transient(last)
                except Exception as e:  # 网络/超时
                    last = repr(e)
                    transient = self._transient(last)
                else:
                    content = res.get("content") or []
                    txt = content[0].get("text", "") if content else ""
                    if res.get("isError"):
                        raise McpError(txt[:300] or "工具调用失败")
                    out = _unwrap(txt)
                    if out is None:
                        last = "返回无法解析: " + txt[:160]
                    elif out.get("code") == 429 or self._transient(str(out.get("msg") or "")):
                        last = str(out.get("msg") or out.get("code"))
                        transient = True
                    else:
                        return out
                if i < tries - 1:
                    time.sleep(min(2 + i * 3, 12) if transient else min(1 + i, 4))
            raise McpError("调用 %s 失败：%s" % (tool, last))

    # ---------- 便捷封装 ----------
    def body(self, tool: str, args: dict | None = None, **kw):
        return (self.call(tool, args, **kw) or {}).get("body") or {}

    def groups(self) -> list:
        rows, page = [], 1
        while True:
            b = self.body("get_api_fb_group_list", {"page": page, "page_size": 50})
            d = b.get("data") or []
            rows.extend(d)
            if len(d) < 50 or page >= 5:
                break
            page += 1
        return [{"id": g.get("id"), "name": g.get("name"),
                 "cat": g.get("category_id"), "pages": g.get("page_count") or 0,
                 "status": g.get("status")} for g in rows]

    def library(self, category_id: int, page_size: int = 50) -> list:
        rows, page = [], 1
        while True:
            b = self.body("get_api_fb_serial_list",
                          {"category_id": category_id, "page_size": page_size, "page": page})
            d = b.get("data") or []
            rows.extend(d)
            if len(d) < page_size or page >= 40:
                break
            page += 1
        return rows

    def page_count(self, group_id: int) -> int:
        try:
            b = self.body("get_api_fb_page_list",
                          {"group_id": group_id, "page": 1, "page_size": 1})
            return int(b.get("total") or 0)
        except Exception:
            return 0

    def orders(self, days: int = 30, page_size: int = 100) -> list:
        """按剧聚合的订单（MCP 自带聚合），含 group_name / order_count / amount。

        该接口网关偶发 504（volc-dcdn/tengine）：先按大页多重试，整页失败再降级
        小页（实测 50 条/页成功率显著更高）；仍失败抛错，由上层沿用上次缓存。
        """
        def _fetch(size: int, tries: int) -> list:
            rows, page = [], 1
            while True:
                b = self.body("get_api_fb_order_sett_list",
                              {"page": page, "page_size": size, "sort_by": "order_count",
                               "order": "desc"}, tries=tries, timeout=120)
                d = b.get("data") or []
                rows.extend(d)
                if len(d) < size or page >= 16:
                    break
                page += 1
            return rows

        try:
            return _fetch(page_size, tries=6)
        except McpError:
            if page_size <= 50:
                raise
            return _fetch(50, tries=6)

    def report_groups(self, start: str, end: str) -> list:
        b = self.body("get_api_fb_report_group_list",
                      {"start_date": start, "end_date": end})
        return b.get("data") or []

    def plaza(self, app_id: str, page_size: int = 100, max_pages: int = 25,
              order_field: str | None = None) -> list:
        out, page = [], 1
        while page <= max_pages:
            args = {"app_id": app_id, "page_size": page_size, "page_num": page}
            if order_field:
                args.update({"order_field": order_field, "order_dir": "desc"})
            b = self.body("get_api_fb_task_page", args)
            d = b.get("data") or []
            if not d:
                break
            out.extend(d)
            tc = (b.get("page") or {}).get("total_count") or 0
            if len(d) < page_size or (tc and page * page_size >= tc):
                break
            page += 1
        return out

    def search_drama(self, title: str, app_id: str, page_size: int = 20) -> list:
        b = self.body("get_api_fb_task_page",
                      {"app_id": app_id, "title": title, "page_size": page_size,
                       "page_num": 1}, tries=2)
        return b.get("data") or []
