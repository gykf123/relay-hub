#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
relay_hub.py —— all-api-hub 浏览器插件的通用命令行版
管理 one-api / new-api / Veloera / one-hub 系 AI 中转站账号:
查余额、自动签到、列出 API Key、一键导出配置。

用法:
    python3 relay_hub.py init                          # 生成 sites.json 配置模板
    python3 relay_hub.py list                          # 所有站点余额看板
    python3 relay_hub.py checkin                       # 全站自动签到 (可挂 cron)
    python3 relay_hub.py checkin 站名                  # 只签指定站
    python3 relay_hub.py tokens <站名>                 # 列出该站 API Key
    python3 relay_hub.py export <站名> -f 9router      # 导出为 9router/new-api 可用的 env 片段
    python3 relay_hub.py export <站名> -f json         # 导出为 JSON

sites.json 示例:
{
  "sites": [
    {"name": "站点A", "base_url": "https://api.example.com",
     "username": "user", "password": "pass",
     "access_token": "",              // 有 token 可免账密, 填后台生成的系统访问令牌
     "check_in": true,                // 参与自动签到
     "check_in_paths": []             // 可选: 自定义签到端点, 留空则尝试常见端点
    }
  ]
}
"""

import argparse
import json
import glob
import os
import re
import shutil
import sys
import threading
import time

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites.json")

_cfg_write_lock = threading.Lock()

def _cfg_backup():
    """写前备份 sites.json 到 .cache/backups/, 保留最近 10 份。"""
    try:
        bdir = os.path.join(os.path.dirname(CONFIG_FILE), ".cache", "backups")
        os.makedirs(bdir, exist_ok=True)
        shutil.copyfile(CONFIG_FILE, os.path.join(bdir, f"sites_{time.strftime('%Y%m%d_%H%M%S')}.json"))
        olds = sorted(glob.glob(os.path.join(bdir, "sites_*.json")))[:-10]
        for f in olds:
            os.remove(f)
    except OSError:
        pass

def _cfg_write(cfg: dict):
    """配置安全写入: 备份 -> 临时文件 -> 原子 rename (进程中断/磁盘满也不会写坏 sites.json)。"""
    with _cfg_write_lock:
        _cfg_backup()
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)

def _turnstile_sitekey() -> str:
    """读取 Turnstile sitekey (未配置返回空 = 前端不渲染/后端不校验)。"""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return ((json.load(f).get("turnstile") or {}).get("sitekey") or "").strip()
    except (OSError, ValueError):
        return ""

def _turnstile_verify(response: str, ip: str = "") -> bool:
    """CF Turnstile 校验。未配置 secret 时直接放行 (向后兼容); siteverify 异常时保守拒绝。"""
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            secret = ((json.load(f).get("turnstile") or {}).get("secret") or "").strip()
    except (OSError, ValueError):
        return True
    if not secret:
        return True
    if not response:
        return False
    try:
        r = requests.post("https://challenges.cloudflare.com/turnstile/v0/siteverify",
                          data={"secret": secret, "response": response, "remoteip": ip},
                          timeout=10)
        return bool(r.json().get("success"))
    except (requests.RequestException, ValueError):
        return False

# one-api 系: quota 是内部积分, 500000 = $1
QUOTA_PER_DOLLAR = 500000

# 常见签到端点 (new-api / Veloera / one-hub 等各 fork 不同, 依次尝试)
DEFAULT_CHECKIN_PATHS = [
    "/api/user/check_in",
    "/api/user/sign_in",
    "/api/user/checkin",
    "/api/user/clock_in",
]

TEMPLATE = {
    "users": [
        {"name": "admin", "password": "请修改我", "role": "admin"}
    ],
    "sites": [
        {
            "name": "示例站",
            "base_url": "https://api.example.com",
            "owner": "",                     # 留空=所有人可见; 填账号名=仅该账号(及admin)可见
            "username": "",
            "password": "",
            "access_token": "",
            "check_in": True,
            "check_in_paths": [],
        }
    ]
}


_cfg_lock = threading.Lock()

def _checkin_already(msg) -> bool:
    """已签到/频控类响应 = 今天其实已签成功, 自动签到不应记为失败重试。"""
    m = str(msg or "").lower()
    return any(k in m for k in ("已签", "已经签", "频繁", "已领取", "重复签", "重复操作",
                                "已存在", "already", "checked in", "稍后再试"))

class Site:
    def __init__(self, cfg: dict):
        self.name = cfg.get("name") or cfg["base_url"]
        self.cfg = cfg
        self.uid = cfg.get("uid") or ("n:%s:%s" % (self.name, cfg.get("owner") or ""))
        self.base = cfg["base_url"].rstrip("/")
        self.api_prefix = (cfg.get("api_prefix") or "").rstrip("/")
        self.site_type = cfg.get("type") or "oneapi"   # oneapi | sub2api | apikey
        if self.site_type == "sub2api" and not self.api_prefix:
            self.api_prefix = "/api/v1"   # Sub2API 适配器的路径 (/auth/login /keys 等) 都挂在 /api/v1 下, 默认补齐
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA, "Referer": self.base + "/"})
        # apikey 直连模式: 无账号密码, 仅端点+Key, 只支持查阅/聚合, 不能签到
        if self.site_type == "apikey":
            key = (cfg.get("api_key") or "").strip()
            if key:
                self.session.headers["Authorization"] = f"Bearer {key}"
                self.logged_in = True
            else:
                self.logged_in = False
                self.login_error = "未配置 API Key"
        else:
            self.logged_in = False
            self.login_error = None
            # cookie 落盘恢复: 重启后先复用上次会话, 免全量重新登录 (防风控)
            self._cookie_restored = self._restore_cookies()

    # ---------- 登录态落盘: cookie 存 .cache/sessions/, 重启不重新登录 ----------
    def _cfg_sig(self) -> str:
        return "|".join([self.base, self.api_prefix, str(self.cfg.get("username") or "")])

    def _cookie_file(self) -> str:
        import hashlib
        d = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache", "sessions")
        return os.path.join(d, hashlib.md5(self.uid.encode()).hexdigest() + ".json")

    def _restore_cookies(self) -> bool:
        try:
            with open(self._cookie_file(), encoding="utf-8") as f:
                d = json.load(f)
            if d.get("sig") == self._cfg_sig() and isinstance(d.get("cookies"), dict) and d["cookies"]:
                for k, v in d["cookies"].items():
                    self.session.cookies.set(k, v)
                return True
        except (OSError, ValueError):
            pass
        return False

    def _save_cookies(self):
        try:
            os.makedirs(os.path.dirname(self._cookie_file()), exist_ok=True)
            with open(self._cookie_file(), "w", encoding="utf-8") as f:
                json.dump({"sig": self._cfg_sig(), "ts": time.time(),
                           "cookies": self.session.cookies.get_dict()}, f)
        except (OSError, ValueError):
            pass

    # ---------- 登录 ----------
    def _auth_headers(self) -> dict:
        h = {}
        tok = (self.cfg.get("access_token") or "").strip()
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        # NewAPI 系 (如维云): 余额/签到必须带用户 ID 头, cookie 会话同样需要
        uid = self.cfg.get("new_api_user_id")
        if uid:
            h["New-Api-User"] = str(uid)
        return h

    # ---------- PoW 工作量证明 (vsllm.cc 等 NewAPI 魔改站) ----------
    # 协议: GET /api/pow/challenge?purpose=x -> {enabled, seed, difficulty, token}
    # 解: 找 nonce 使 SHA256(seed:nonce) 前 difficulty 个比特为 0
    # 提交: 请求头 X-Pow-Token + X-Pow-Nonce (前端 powWorker 同款算法)
    def _pow_solve(self, seed: str, bits: int) -> str:
        import hashlib, time as _t
        whole, rem = divmod(bits, 8)
        # rem 个高位零: 该字节的值必须小于 1<<(8-rem) (如 rem=4 -> <0x10)
        limit = (1 << (8 - rem)) if rem else 256
        t0 = _t.time()
        n = 0
        while _t.time() - t0 < 20:   # 与前端 Worker 一致的 20s 超时
            h = hashlib.sha256(f"{seed}:{n}".encode()).digest()
            if h[:whole] == b"\x00" * whole and h[whole] < limit:
                return str(n)
            n += 1
        return ""

    def _pow_headers(self, purpose: str) -> dict:
        try:
            r = self._get(f"/api/pow/challenge?purpose={purpose}")
            d = _safe_json(r)
            data = d.get("data") if isinstance(d.get("data"), dict) else {}
            if not (d.get("success") and data.get("enabled")):
                return {}
            nonce = self._pow_solve(str(data["seed"]), int(data.get("difficulty") or 0))
            if not nonce:
                return {}
            return {"X-Pow-Token": str(data.get("token")), "X-Pow-Nonce": nonce}
        except Exception:
            return {}

    def login(self) -> bool:
        if self.site_type == "apikey":
            return self.logged_in  # __init__ 已挂 Key
        if (self.cfg.get("access_token") or "").strip():
            self.session.headers["Authorization"] = f"Bearer {self.cfg['access_token'].strip()}"
            self.logged_in = True
            return True
        if self.site_type == "sub2api":
            return self._login_sub2api()
        # cookie 复用: 落盘会话仍有效则免登录 (进程重启不重新登录, 降低风控特征)
        if getattr(self, "_cookie_restored", False):
            self._cookie_restored = False
            d = _safe_json(self._get("/api/user/self"))
            if d.get("success") or str(d.get("code")) == "0":
                self.logged_in = True
                return True
            self.session.cookies.clear()   # 会话已失效, 清掉走完整登录
        # NewAPI 魔改系: PoW (vsllm.cc 等) + 可选 Turnstile (?turnstile= 查询参数)
        payload = {"username": self.cfg.get("username"),
                   "password": self.cfg.get("password")}
        d, ok, ts = {}, False, ""
        for _ in range(4):
            h = self._pow_headers("login")
            url = f"{self.base}{self.api_prefix}/api/user/login" + (f"?turnstile={ts}" if ts else "")
            r = self.session.post(url, json=payload,
                                  headers={**self._auth_headers(), **h}, timeout=15)
            if self.cf_shield_detected(r):
                self.login_error = "CF 人机验证拦截, 点「🛡 过盾」后重试"
                self.logged_in = False
                return False
            d = _safe_json(r)
            if str(d.get("code")) == "pow_failed":
                continue   # 换新 challenge 再试
            ok = bool(d.get("success"))
            if ok:
                # NewAPI 系: 记录用户 ID, 后续余额/签到都要带 New-Api-User 头
                data = d.get("data") if isinstance(d.get("data"), dict) else {}
                uid = data.get("id")
                if uid is not None and str(uid) != self.cfg.get("new_api_user_id"):
                    self.cfg["new_api_user_id"] = str(uid)
                    self._persist_fields(new_api_user_id=str(uid))
                break
            msg = str(d.get("message") or "")
            if "turnstile" in msg.lower() and not ts:
                if time.time() < getattr(self, "_ts_cooldown_until", 0):
                    self.login_error = "站点开启 Turnstile 人机验证 (自动解题冷却中); 稍后自动重试, 或浏览器登录后填 access_token 免密"
                    self.logged_in = False
                    return False
                ts = self._turnstile_solve(timeout=30) or ""
                if ts:
                    continue   # 带上解题结果重登一轮
                # 解题失败 (CF 风控约半数概率忽略点击): 10 分钟冷却, 点「重试连接」可立即再试
                self._ts_cooldown_until = time.time() + 600
                self.login_error = "Turnstile 自动解题未通过 (下次自动重试); 或浏览器登录后填 access_token 免密"
                self.logged_in = False
                return False
            break
        if not ok:
            msg = d.get("message") or f"HTTP {r.status_code}"
            print(f"  [x] {self.name}: 登录失败 -> {msg}")
        else:
            self._save_cookies()   # 登录成功: cookie 落盘, 重启后免登录
        self.logged_in = ok
        return ok

    def _get(self, path: str, **kw):
        return self.session.get(f"{self.base}{self.api_prefix}{path}",
                                headers=self._auth_headers(), timeout=15, **kw)

    def _post(self, path: str, **kw):
        return self.session.post(f"{self.base}{self.api_prefix}{path}",
                                 headers=self._auth_headers(), timeout=15, **kw)

    def _put(self, path: str, **kw):
        return self.session.put(f"{self.base}{self.api_prefix}{path}",
                                headers=self._auth_headers(), timeout=15, **kw)

    def _delete(self, path: str, **kw):
        return self.session.delete(f"{self.base}{self.api_prefix}{path}",
                                   headers=self._auth_headers(), timeout=15, **kw)

    # ---------- 余额 ----------
    def _login_sub2api(self) -> bool:
        r = self._post("/auth/login",
                       json={"email": self.cfg.get("username"),
                             "password": self.cfg.get("password")})
        if self.cf_shield_detected(r):
            self.login_error = "CF 人机验证拦截, 点「🛡 过盾」后重试"
            self.logged_in = False
            return False
        d = _safe_json(r)
        data = d.get("data") if isinstance(d.get("data"), dict) else d
        tok = (data or {}).get("access_token") or (data or {}).get("token")
        if not tok:
            # Turnstile 人机验证: 用无头浏览器解 token 后重试登录
            msg = str((data or {}).get("message") or d.get("message") or "")
            if "turnstile" in msg.lower():
                # 失败冷却: 交互式验证码自动解题大概率失败, 10 分钟内不再硬试拖慢刷新
                if time.time() < getattr(self, "_ts_cooldown_until", 0):
                    self.login_error = "站点开启 Turnstile 人机验证 (自动解题冷却中); 请填 access_token 免密登录"
                    self.logged_in = False
                    return False
                ttok = self._turnstile_solve(timeout=30)
                if ttok:
                    r = self._post("/auth/login",
                                   json={"email": self.cfg.get("username"),
                                         "password": self.cfg.get("password"),
                                         "turnstile_token": ttok})
                    d = _safe_json(r)
                    data = d.get("data") if isinstance(d.get("data"), dict) else d
                    tok = (data or {}).get("access_token") or (data or {}).get("token")
                    if tok:
                        self.session.headers["Authorization"] = f"Bearer {tok}"
                        self.cfg["access_token"] = tok   # 过盾登录成功也要存 token, 重启免密
                        self._persist_token(tok)
                        self.logged_in = True
                        return True
                self.login_error = ("站点开启 Turnstile 交互式人机验证, 自动过验证被拦截; "
                                    "请浏览器登录星驰后从 localStorage 复制 access_token 填到站点配置里")
                self._ts_cooldown_until = time.time() + 21600   # 解题失败, 6 小时冷却 (交互式验证码基本不可能自动解出)
                self.logged_in = False
                return False
            self.login_error = (data or {}).get("message") or d.get("message") or f"HTTP {r.status_code}"
            self.logged_in = False
            return False
        self.session.headers["Authorization"] = f"Bearer {tok}"
        self.cfg["access_token"] = tok   # 密码登录成功: 存住 token, 下次免密直连
        self._persist_token(tok)
        return True

    def _persist_token(self, tok: str):
        """密码登录成功后把 access_token 写回 sites.json (跨重启免密, 不再触发解题)。"""
        self._persist_fields(access_token=tok)

    def _persist_fields(self, **fields):
        """把若干字段写回 sites.json 里本站点条目 (凭据持久化)。"""
        try:
            with _cfg_lock:
                with open(CONFIG_FILE, encoding="utf-8") as f:
                    cfg = json.load(f)
                for sc in cfg.get("sites") or []:
                    if (sc.get("uid") and sc.get("uid") == self.uid) or \
                       (sc.get("name") == self.name and sc.get("owner") == self.cfg.get("owner")):
                        sc.update(fields)
                        break
                _cfg_write(cfg)
        except (OSError, ValueError):
            pass

    def _turnstile_solve(self, timeout: int = 30):
        """用 Camoufox (反指纹 Firefox) 打开站点真实登录页, 拟人点击 Turnstile 复选框拿 token。
        普通无头 Chromium 会被 CF 在 JS 层忽略点击, 必须用内核级反检测浏览器。"""
        try:
            from camoufox.sync_api import Camoufox
        except ImportError:
            return None
        try:
            with Camoufox(headless=True, humanize=True, locale=["zh-CN"]) as browser:
                ctx = browser.new_context(ignore_https_errors=True)
                pg = ctx.new_page()
                pg.goto(f"{self.base}/login", timeout=40000, wait_until="domcontentloaded")
                pg.wait_for_timeout(2000)
                # 关掉 Cookie 同意横幅 (可能盖住/挡住 Turnstile 复选框)
                for txt in ("接受全部", "全部接受", "Accept all", "仅必要", "同意"):
                    try:
                        btn = pg.get_by_text(txt, exact=False)
                        if btn.count():
                            btn.first.click(timeout=2000)
                            pg.wait_for_timeout(500)
                            break
                    except Exception:
                        pass
                # 等 Turnstile widget 出现并拿到位置
                try:   # 先滚到底, 确保登录页底部的盾进入可视区 (坐标按滚后视口计算)
                    pg.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                    pg.wait_for_timeout(400)
                except Exception:
                    pass
                box = None
                for _ in range(12):
                    for f in pg.frames:
                        if "challenges.cloudflare.com" in (f.url or ""):
                            try:
                                b = f.frame_element().bounding_box()
                                if b and b.get("width", 0) > 20:
                                    box = b
                            except Exception:
                                pass
                    if box:
                        break
                    pg.wait_for_timeout(1000)
                if not box:
                    return None
                # 拟人点击复选框 (widget 左侧); CF 风控约半数概率忽略点击, 最多重试 4 次
                deadline = time.time() + timeout
                for _ in range(4):
                    if time.time() >= deadline:
                        break
                    # 每次点击前重新定位 (失败后 CF 可能刷新 widget)
                    box = None
                    for f in pg.frames:
                        if "challenges.cloudflare.com" in (f.url or ""):
                            try:
                                b2 = f.frame_element().bounding_box()
                                if b2 and b2.get("width", 0) > 20:
                                    box = b2
                            except Exception:
                                pass
                    if not box:
                        return None
                    pg.mouse.click(box["x"] + 30, box["y"] + box["height"] / 2)
                    for _ in range(8):
                        tok = pg.evaluate("""() => {
                            const i = document.querySelector("input[name='cf-turnstile-response']");
                            if (i && i.value) return i.value;
                            try { if (window.turnstile) { const r = turnstile.getResponse(); if (r) return r; } } catch(e){}
                            return null;
                        }""")
                        if tok:
                            return tok
                        if time.time() >= deadline:
                            break
                        pg.wait_for_timeout(1000)
                    pg.wait_for_timeout(2000)
                return None
        except Exception:
            return None

    def balance(self) -> dict:
        if self.site_type == "apikey":
            return self._balance_apikey()
        if self.site_type == "sub2api":
            return self._balance_sub2api()
        r = self._get("/api/user/self")
        if self.cf_shield_detected(r):
            return {"ok": False, "error": "CF 人机验证拦截, 点「🛡 过盾」后重试", "cf": True}
        d = _safe_json(r)
        if not d.get("success"):
            return {"ok": False, "error": d.get("message") or "接口失败"}
        u = d["data"]
        quota = float(u.get("quota") or 0)
        used = float(u.get("used_quota") or 0)
        return {
            "ok": True,
            "user": u.get("display_name") or u.get("username"),
            "balance_usd": round(quota / QUOTA_PER_DOLLAR, 2),
            "used_usd": round(used / QUOTA_PER_DOLLAR, 2),
            "raw_quota": quota,
        }

    def _balance_apikey(self) -> dict:
        """Key 直连: 走 OpenAI 兼容计费接口 (new-api/one-api 系均支持)。"""
        try:
            r = self._get("/v1/dashboard/billing/subscription")
        except requests.RequestException as e:
            return {"ok": False, "error": f"额度接口请求失败: {e}"}
        if self.cf_shield_detected(r):
            return {"ok": False, "error": "CF 人机验证拦截, 点「🛡 过盾」后重试", "cf": True}
        if r.status_code == 401:
            return {"ok": False, "error": "API Key 无效或已停用"}
        d = _safe_json(r)
        total = float(d.get("hard_limit_usd") or d.get("system_hard_limit_usd") or 0)
        used = 0.0
        try:
            u = _safe_json(self._get("/v1/dashboard/billing/usage"))
            used = float(u.get("total_usage") or 0) / 100.0  # 该接口单位是美分
        except (requests.RequestException, ValueError):
            pass
        if total <= 0 and used <= 0:
            return {"ok": False, "error": "站点未提供计费查询接口, 仅可聚合调用"}
        return {"ok": True, "user": "Key 直连",
                "balance_usd": round(max(total - used, 0), 2),
                "used_usd": round(used, 2), "raw_quota": max(total - used, 0)}

    def _balance_sub2api(self) -> dict:
        pr = _safe_json(self._get("/user/profile"))
        data = pr.get("data") if isinstance(pr.get("data"), dict) else (pr or {})
        if not data:
            return {"ok": False, "error": pr.get("message") or "接口失败"}
        # 防呆: 接口通了但没有余额字段 = 登录态已失效, 报错而不是把 0 当真余额
        if "balance" not in data and "quota" not in data:
            code = pr.get("code") or pr.get("message") or ""
            return {"ok": False, "error": f"登录态失效 (token 过期?), 站点返回: {str(code)[:60]}"}
        quota = float(data.get("balance") or data.get("quota") or 0)
        user = data.get("display_name") or data.get("username") or data.get("email")
        # 订阅额度补充 (total_used_usd 单位就是美元)
        sub = _safe_json(self._get("/subscriptions/summary"))
        sdata = sub.get("data") if isinstance(sub.get("data"), dict) else {}
        used = float(sdata.get("total_used_usd") or 0)
        return {"ok": True, "user": user,
                "balance_usd": round(quota, 2), "used_usd": round(used, 2),
                "raw_quota": quota, "subscription": sdata}

    # ---------- 签到 ----------
    # Sub2API 各版本签到端点不同 (小破家: /checkin, LinkAI 等: /user/checkin)
    SUB2API_CHECKIN_PATHS = ["/checkin", "/user/checkin"]

    def _checkin_sub2api(self) -> dict:
        # 配置里允许: 内置端点 / "!/..." 域名根绝对路径 / 任意自定义路径 (如 AI福利站的 /redeem/checkin)
        # 过滤掉 oneapi 风格残留 (/api/user/... 会拼成 /api/v1/api/user/... 必 404), 过滤后为空回落默认
        cfg_paths = [p for p in (self.cfg.get("check_in_paths") or [])
                     if isinstance(p, str) and p.startswith("!/")
                     or isinstance(p, str) and p.startswith("/")
                     and not p.startswith("/api/user/")]
        paths = cfg_paths or self.SUB2API_CHECKIN_PATHS
        last_msg = "无可用签到端点"
        for p in paths:
            url = (f"{self.base}{p[1:]}" if p.startswith("!/")
                   else f"{self.base}{self.api_prefix}{p}")
            try:
                r = self.session.post(url, json={}, headers=self._auth_headers(), timeout=15)
            except requests.RequestException as e:
                last_msg = str(e)
                continue
            if self.cf_shield_detected(r):
                return {"ok": False, "message": "CF 人机验证拦截, 点「🛡 过盾」后重试", "cf": True}
            d = _safe_json(r)
            # 404 或非 JSON 响应 (网关错误页) => 端点不存在, 继续尝试下一个
            if r.status_code == 404 or ((not d.get("success") and d.get("code") != 0)
                                        and str(d.get("message", "")).startswith("非 JSON 响应")):
                last_msg = d.get("message") or f"HTTP {r.status_code}"
                continue
            data = d.get("data") if isinstance(d.get("data"), dict) else {}
            ok = d.get("code") == 0 or d.get("success") is True
            if ok:
                amt = data.get("amount", data.get("reward"))
                bal = data.get("new_balance", data.get("balance"))
                msg = "签到成功"
                if amt is not None:
                    try:
                        msg = f"签到成功 +${float(amt):.2f}"
                    except (TypeError, ValueError):
                        pass
                if bal is not None:
                    try:
                        msg += f", 余额 ${float(bal):.2f}"
                    except (TypeError, ValueError):
                        pass
                return {"ok": True, "endpoint": p, "message": msg}
            # 端点存在但业务失败 (如"今日已签到") -> 不再尝试其他端点; 已签/频控类视为成功
            msg = d.get("message") or (data.get("message") if data else None) or f"HTTP {r.status_code}"
            if _checkin_already(msg):
                return {"ok": True, "endpoint": p, "message": msg}
            return {"ok": False, "endpoint": p, "message": msg}
        if last_msg.startswith("非 JSON"):
            last_msg = "站点无签到接口 (该 Sub2API 版本未内置签到, 仅魔改版支持)"
        if _checkin_already(last_msg):
            return {"ok": True, "message": last_msg}
        return {"ok": False, "message": last_msg}

    def check_in(self) -> dict:
        if self.site_type == "apikey":
            return {"ok": False, "message": "Key 直连站没有账号, 不支持签到"}
        if self.site_type == "sub2api":
            return self._checkin_sub2api()
        paths = self.cfg.get("check_in_paths") or DEFAULT_CHECKIN_PATHS
        last_msg = "无可用签到端点"
        ts = ""   # Turnstile token (解出一次后复用)
        for p in paths:
            url = p
            r = None
            for _attempt in range(2):
                try:
                    r = self.session.post(
                        f"{self.base}{self.api_prefix}{url}", json={}, timeout=15,
                        headers={**self._auth_headers(), **self._pow_headers("checkin")})
                except requests.RequestException as e:
                    last_msg = str(e)
                    break
                d = _safe_json(r)
                msg_l = str(d.get("message") or "").lower()
                if "turnstile" in msg_l and not ts:
                    ts = self._turnstile_solve(timeout=30) or ""
                    if ts:
                        url = f"{p}?turnstile={ts}"
                        continue   # 带盾重试一次
                break
            if r is None:
                continue
            d = _safe_json(r)
            if r.status_code == 404 or d.get("message") in ("无权进行此操作，权限不足", None) and r.status_code >= 400:
                continue
            if d.get("success"):
                return {"ok": True, "endpoint": p, "message": d.get("message") or "签到成功"}
            if r.status_code < 400:
                # 端点存在但业务失败 (如"今日已签到") -> 已签/频控类视为成功
                msg = d.get("message") or "已失败"
                if _checkin_already(msg):
                    return {"ok": True, "endpoint": p, "message": msg}
                return {"ok": False, "endpoint": p, "message": msg}
            last_msg = d.get("message") or f"HTTP {r.status_code}"
        if _checkin_already(last_msg):
            return {"ok": True, "message": last_msg}
        return {"ok": False, "message": last_msg}

    # ---------- 令牌 ----------
    # Sub2API Keys 接口实测: 小破家/LinkAI 均为 /keys (旧文档路径 /user/api-keys 作回退)
    def _sub2api_keys(self) -> list:
        last_err = None
        for pref in ("/keys", "/user/api-keys"):
            d = _safe_json(self._get(f"{pref}?page=1&page_size=100"))
            data = d.get("data") if isinstance(d.get("data"), dict) else {}
            items = data.get("items") or (d.get("data") if isinstance(d.get("data"), list) else []) or []
            if d.get("code") == 0 or items:
                out = []
                for t in items:
                    key = t.get("key") or t.get("api_key") or ""
                    st = t.get("status")
                    enabled = st in (1, "active", "enabled", True) if not isinstance(st, int) else st == 1
                    try:
                        remain = float(t.get("quota")) if t.get("quota") is not None else None
                        used = float(t.get("quota_used")) if t.get("quota_used") is not None else None
                    except (TypeError, ValueError):
                        remain = used = None
                    out.append({"id": t.get("id"), "name": t.get("name"),
                                "sk": key if key.startswith("sk-") else (f"sk-{key}" if key else ""),
                                "status": "启用" if enabled else "停用",
                                "remain_usd": remain, "used_usd": used})
                return out
            last_err = d.get("message") or f"HTTP {d.get('status_code', '?')}"
        return []

    def groups(self) -> list:
        """Sub2API: 可用分组列表 [{id, name, rate}] (其它类型返回空)。"""
        if self.site_type != "sub2api":
            return []
        d = _safe_json(self._get("/groups/available"))
        if d.get("code") != 0:
            return []
        return [{"id": g.get("id"), "name": g.get("name") or f"分组#{g.get('id')}",
                 "rate": g.get("rate_multiplier")} for g in d.get("data") or []]

    def tokens(self) -> list:
        if self.site_type == "apikey":
            key = (self.cfg.get("api_key") or "").strip()
            return ([{"id": "key", "name": "直连 Key", "sk": key,
                      "status": "启用", "remain_usd": None, "used_usd": None}]
                    if key else [])
        if self.site_type == "sub2api":
            return self._sub2api_keys()
        out = []
        for path in ("/api/token/?p=1&size=100", "/api/token/?p=0&size=100"):
            d = _safe_json(self._get(path))
            if d.get("success"):
                data = d.get("data")
                items = data.get("items") if isinstance(data, dict) else (data or [])
                for t in items:
                    key = t.get("key", "")
                    sk = key if key.startswith("sk-") else f"sk-{key}"
                    out.append({
                        "id": t.get("id"),
                        "name": t.get("name"),
                        "sk": sk,
                        "status": "启用" if t.get("status") == 1 else "停用",
                        "remain_usd": (None if t.get("unlimited_quota")
                                       else round((t.get("remain_quota") or 0) / QUOTA_PER_DOLLAR, 2)),
                        "used_usd": round((t.get("used_quota") or 0) / QUOTA_PER_DOLLAR, 2),
                    })
                break
        return out

    def create_token(self, name: str, remain_usd=None, expire_days=None, group_id=None) -> dict:
        if self.site_type == "apikey":
            return {"ok": False, "message": "Key 直连站没有账号, 无法创建 Key (可把已配的 Key 用于聚合)"}
        if self.site_type == "sub2api":
            if group_id is None:
                gs = self.groups()
                if not gs:
                    return {"ok": False, "message": "创建失败: 未获取到可用分组 (刷新重试)"}
                group_id = gs[0]["id"]
            d = _safe_json(self._post("/keys", json={"name": name, "group_id": int(group_id)}))
            ok = d.get("code") == 0 or bool(d.get("data"))
            return {"ok": ok, "message": d.get("message") or ("创建成功" if ok else "创建失败")}
        """新建 API Key (new-api 系)。remain_usd=None → 无限额度。"""
        import datetime as _dt
        body = {
            "name": name,
            "remain_quota": int((remain_usd or 0) * QUOTA_PER_DOLLAR),
            "unlimited_quota": remain_usd is None,
            "expired_time": -1 if not expire_days else int(
                _dt.datetime.now().timestamp() + expire_days * 86400),
            "model_limits_enabled": False,
            "model_limits": "",
            "allow_ips": "",
            "group": "",
        }
        d = _safe_json(self._post("/api/token/", json=body))
        return {"ok": bool(d.get("success")), "message": d.get("message") or ("创建成功" if d.get("success") else "创建失败")}

    def delete_token(self, tid) -> dict:
        if self.site_type == "apikey":
            return {"ok": False, "message": "Key 直连站没有账号, 无法管理站内 Key"}
        if self.site_type == "sub2api":
            d = _safe_json(self._delete(f"/keys/{tid}"))
            ok = d.get("code") == 0
            return {"ok": ok, "message": d.get("message") or ("已删除" if ok else "删除失败")}
        d = _safe_json(self.session.delete(f"{self.base}{self.api_prefix}/api/token/{tid}",
                                           headers=self._auth_headers(), timeout=15))
        return {"ok": bool(d.get("success")), "message": d.get("message") or ("已删除" if d.get("success") else "删除失败")}

    def toggle_token(self, tid, enable: bool) -> dict:
        if self.site_type == "apikey":
            return {"ok": False, "message": "Key 直连站没有账号, 无法管理站内 Key"}
        if self.site_type == "sub2api":
            # 实测: 小破家版 status 取值 active/inactive ("disabled" 会 400 校验失败)
            d = _safe_json(self._put(f"/keys/{tid}",
                                     json={"status": "active" if enable else "inactive"}))
            ok = d.get("code") == 0
            return {"ok": ok, "message": d.get("message") or ("已启用" if ok else ("已停用" if enable is False and ok else "更新失败"))}
        d = _safe_json(self._post("/api/token/?status_only=true",
                                  json={"id": tid, "status": 1 if enable else 2}))
        return {"ok": bool(d.get("success")), "message": d.get("message") or ("已启用" if enable else "已停用")}

    # ---------- 模型价格 ----------
    def pricing(self) -> dict:
        """模型价格: 按量 $/1M = 倍率*2*分组倍率; 按次直接 $/次。"""
        if self.site_type == "sub2api":
            return self._pricing_sub2api()
        d = _safe_json(self._get("/api/pricing"))
        if not d.get("success"):
            if self.site_type == "apikey":
                return self._pricing_models_fallback()
            return {"ok": False, "error": d.get("message") or "站点不支持价格接口"}
        group_ratio = (d.get("group_ratio") or {})
        ratio_default = group_ratio.get("default", 1) or 1
        models = []
        for m in d.get("data") or []:
            quota_type = m.get("quota_type", 0)
            mr = m.get("model_ratio") or 0
            models.append({
                "model": m.get("model_name"),
                "type": "按次" if quota_type else "按量",
                "price": (round((m.get("model_price") or 0), 4) if quota_type
                          else round(mr * 2 * ratio_default, 4)),
                "unit": "$/次" if quota_type else "$/1M tokens",
                "groups": ", ".join(m.get("enable_groups") or []),
            })
        models.sort(key=lambda x: x["model"] or "")
        return {"ok": True, "models": models}

    def _pricing_models_fallback(self) -> dict:
        """兜底: 用站内全部启用 Key 逐个拉 OpenAI /v1/models 并合并 (不同 Key 分组可见的模型不同)。"""
        if self.site_type != "apikey":
            try:
                keys = [(t.get("name") or f"Key#{t.get('id') or i + 1}", t["sk"])
                        for i, t in enumerate(self.tokens())
                        if t.get("status") == "启用" and t.get("sk")]
            except requests.RequestException:
                keys = []
        else:
            sk = (self.cfg.get("api_key") or "").strip()
            keys = [("直连 Key", sk)] if sk else []
        if not keys:
            return {"ok": False, "error": "站点没有可用 Key, 无法拉取模型列表 (先在 Keys 里建一个)"}
        seen, models = {}, []
        for kname, sk in keys:
            try:
                r = requests.get(f"{self.base}/v1/models",
                                 headers={"Authorization": f"Bearer {sk}", "User-Agent": UA}, timeout=15)
                d2 = r.json()
            except (requests.RequestException, ValueError):
                continue
            for m in (d2.get("data") or []):
                mid = m.get("id")
                if not mid:
                    continue
                if mid in seen:
                    if kname and kname not in seen[mid]["groups"]:
                        seen[mid]["groups"] += f", {kname}"
                    continue
                e = {"model": mid, "type": "API", "price": None, "unit": "", "groups": kname or ""}
                seen[mid] = e
                models.append(e)
        models.sort(key=lambda x: x["model"] or "")
        if not models:
            return {"ok": False, "error": f"{len(keys)} 个 Key 都没拉到模型列表 (网络错误或 Key 全部无效)"}
        return {"ok": True, "models": models}

    def _pricing_sub2api(self) -> dict:
        """Sub2API: 先试模型广场(含价格), 没有则用站点 Key 拉 OpenAI /v1/models (无价格)。"""
        d = _safe_json(self._get("/model-plaza"))
        models = []
        if (d.get("code") == 0) and isinstance(d.get("data"), dict):
            for g in d["data"].get("groups") or []:
                for m in g.get("models") or []:
                    name = m.get("model_name") or m.get("model") or m.get("name") or m.get("id")
                    # 价格字段两种形态: 顶层 price (已按 $/1M) 或 pricing.input_price (按 $/token)
                    pr = m.get("pricing") if isinstance(m.get("pricing"), dict) else {}
                    price = m.get("price")
                    if price is None and (pr.get("input_price") is not None):
                        ip, op = pr.get("input_price"), pr.get("output_price")
                        f = lambda v: f"{v * 1e6:g}"
                        price = (f"入 {f(ip)} / 出 {f(op)}" if op is not None else f(ip * 1e6))
                    models.append({
                        "model": name,
                        "type": "广场",
                        "price": price,
                        "unit": m.get("unit") or "$/1M tokens",
                        "groups": g.get("name") or "",
                    })
        if models:
            models.sort(key=lambda x: x["model"] or "")
            return {"ok": True, "models": models}
        # 兜底: 用站内第一个可用 Key 调 /v1/models
        return self._pricing_models_fallback()

    # ---------- 兑换码 ----------
    def redeem(self, code: str) -> dict:
        if self.site_type == "apikey":
            return {"ok": False, "message": "Key 直连站没有账号, 无法在线兑换"}
        last = "兑换失败 (站点可能不支持在线兑换)"
        for path in ("/api/user/redemption", "/api/user/topup"):
            d = _safe_json(self._post(path, json={"key": code}))
            if d.get("success"):
                return {"ok": True, "message": d.get("message") or "兑换成功"}
            last = d.get("message") or last
            if "无权" in last:      # 未登录/权限不足说明端点存在但请求无效, 继续会没意义
                return {"ok": False, "message": last}
        return {"ok": False, "message": last}

    # ---------- API 可用性测试 ----------
    def test_key(self, sk: str) -> dict:
        """用该 Key 发一次最小请求验证连通性 (先查模型列表选可用模型)。"""
        try:
            t0 = time.time()
            r = self.session.get(f"{self.base}/v1/models",
                                 headers={"Authorization": f"Bearer {sk}"}, timeout=15)
            model = None
            try:
                ids = [m.get("id") for m in r.json().get("data") or []]
                model = next((m for m in ids if m and "mini" in m.lower()), ids[0] if ids else None)
            except ValueError:
                pass
            if not model:
                model = "gpt-4o-mini"
            r2 = self.session.post(
                f"{self.base}/v1/chat/completions",
                headers={"Authorization": f"Bearer {sk}"},
                json={"model": model, "max_tokens": 5,
                      "messages": [{"role": "user", "content": "hi"}]},
                timeout=40)
            dt = time.time() - t0
            if r2.status_code != 200 and chat_is_responses_rejected(r2.text, r2.status_code):
                # 该站只支持 Responses API: 自动转格式重试
                try:
                    r3 = self.session.post(
                        f"{self.base}/v1/responses",
                        headers={"Authorization": f"Bearer {sk}", **_codex_fp_headers()},
                        json=_chat_to_responses({"model": model, "max_tokens": 5,
                                                 "messages": [{"role": "user", "content": "hi"}]},
                                                force_stream=True),
                        timeout=40)
                    dt = time.time() - t0
                    if r3.status_code == 200:
                        _fin = _responses_sse_final(r3)
                        if isinstance(_fin, dict):
                            return {"ok": True, "latency": round(dt, 2), "model": model,
                                    "models_count": len(ids) if ids else None,
                                    "message": "测试通过 (该站仅支持 Responses API, 已自动适配 Codex 门禁)"}
                        return {"ok": False, "latency": round(dt, 2), "model": model,
                                "message": "Responses API 流式响应异常"}
                    try:
                        e3 = r3.json().get("error", {}) or {}
                    except ValueError:
                        e3 = {}
                    low3 = str(e3.get("message") or "").lower()
                    if "client_not_allowed" in str(e3.get("code") or "").lower() or "交互式编程客户端" in low3:
                        return {"ok": False, "latency": round(dt, 2), "model": model,
                                "message": "该站 OpenAI 模型仅限官方 Codex CLI 等交互式编程客户端使用, 面板无法代测 (余额/Keys/签到不受影响)"}
                    msg = f"HTTP {r3.status_code} (Responses API 也失败)"
                except requests.RequestException as e:
                    msg = f"Responses API 请求失败: {str(e)[:120]}"
                return {"ok": False, "latency": round(dt, 2), "model": model, "message": msg[:200]}
            if r2.status_code == 200:
                return {"ok": True, "latency": round(dt, 2), "model": model,
                        "models_count": len(ids) if ids else None}
            try:
                msg = r2.json().get("error", {}).get("message") or f"HTTP {r2.status_code}"
            except ValueError:
                msg = f"HTTP {r2.status_code}"
            return {"ok": False, "latency": round(dt, 2), "model": model, "message": msg[:200]}
        except requests.RequestException as e:
            return {"ok": False, "message": str(e)[:200]}

    # ---------- 站点自动识别 ----------
    def detect(self) -> dict:
        """探测站点类型/系统名/签到端点 (无需登录)。"""
        out = {"ok": False, "system_name": None, "version": None,
               "check_in_paths": [], "cf_shield": False}
        # Sub2API 探测
        try:
            rr = self.session.get(f"{self.base}/api/v1/settings/public", timeout=15)
            if rr.status_code == 200 and _safe_json(rr).get("data") is not None:
                out["ok"] = True
                out["site_type"] = "sub2api"
                out["api_prefix"] = "/api/v1"
                # Sub2API 签到端点探测 (各版本不同): 401=存在未登录, 200=存在
                for cp in self.SUB2API_CHECKIN_PATHS:
                    try:
                        rc = self.session.post(f"{self.base}/api/v1{cp}", json={}, timeout=10)
                        if rc.status_code in (401, 403, 200):
                            out["check_in_paths"].append(cp)
                    except requests.RequestException:
                        pass
                return out
        except requests.RequestException:
            pass
        prefix_found = ""
        r = None
        for pref in ("", "/dashboard", "/console", "/panel"):
            try:
                r = self.session.get(f"{self.base}{pref}/api/status", timeout=15)
                if r.status_code == 200:
                    prefix_found = pref
                    break
                if self.cf_shield_detected(r):
                    out["cf_shield"] = True
                    r = None
                    break
            except requests.RequestException:
                continue
        if r is None:
            if not out["cf_shield"]:
                out["error"] = "未找到管理接口 (/api/status), 可能不是 one-api 系站点"
            return out
        out["api_prefix"] = prefix_found
        if "Just a moment" in r.text[:500] or r.headers.get("cf-mitigated") == "challenge":
            out["cf_shield"] = True
        d = _safe_json(r)
        if d.get("success"):
            data = d.get("data") or {}
            out["ok"] = True
            out["site_type"] = "oneapi"
            out["system_name"] = data.get("system_name")
            out["version"] = data.get("version")
            if data.get("check_in_enabled") is not None:
                out["check_in_enabled"] = data.get("check_in_enabled")
        # 签到端点探测: 401/403=存在(未登录), 404=不存在
        for p in DEFAULT_CHECKIN_PATHS:
            try:
                rr = self.session.post(f"{self.base}{prefix_found}{p}", json={}, timeout=10)
                if rr.status_code in (401, 403, 200):
                    out["check_in_paths"].append(p)
            except requests.RequestException:
                pass
        return out

    # ---------- Cloudflare 过盾 ----------
    def cf_shield_detected(self, r: requests.Response) -> bool:
        if r.headers.get("cf-mitigated") == "challenge":
            return True
        return "Just a moment" in (r.text or "")[:800] or "challenge-platform" in (r.text or "")[:2000]

    def bypass_cf(self, timeout: int = 45) -> dict:
        """无头浏览器过 CF JS 质询, 把 clearance cookie 灌回 session。UA 必须与请求一致。"""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return {"ok": False, "message": "需要 playwright: pip3 install playwright && playwright install chromium"}
        cleared = False
        try:
            with sync_playwright() as p:
                b = p.chromium.launch(headless=True, args=["--no-sandbox"])
                ctx = b.new_context(user_agent=UA, viewport={"width": 1280, "height": 800})
                pg = ctx.new_page()
                pg.goto(self.base, timeout=35000, wait_until="domcontentloaded")
                deadline = time.time() + timeout
                while time.time() < deadline:
                    if any(c["name"] == "cf_clearance" for c in ctx.cookies()):
                        cleared = True
                        break
                    pg.wait_for_timeout(1200)
                cookies = ctx.cookies()
                b.close()
        except Exception as e:
            return {"ok": False, "message": f"过盾失败: {str(e)[:150]}"}
        if not cleared:
            return {"ok": False, "message": "未取得 cf_clearance (盾可能需要人工点选, 请换不套盾的站点或手动处理)"}
        for c in cookies:
            self.session.cookies.set(c["name"], c["value"], domain=c.get("domain"))
        return {"ok": True, "message": "过盾成功, clearance cookie 已注入"}


def _safe_json(r: requests.Response) -> dict:
    try:
        return r.json()
    except ValueError:
        return {"success": False, "message": f"非 JSON 响应 (HTTP {r.status_code})"}


# ---------- OpenAI Responses API 适配 (部分站已停用 /v1/chat/completions, 仅支持 /v1/responses) ----------
def chat_is_responses_rejected(txt: str, status: int) -> bool:
    """上游错误是否表示该站只支持 /v1/responses (或要求官方 Codex 客户端)。"""
    low = (txt or "").lower()
    if status < 500 and ("/v1/responses" in low or
                         ("responses api" in low and "chat/completions" in low)):
        return True
    # 401/403 客户端白名单门禁 (如 "unauthorized client" / "client_not_allowed"): 带指纹头走 Responses 再试
    if status in (401, 403) and ("unauthorized client" in low or "client_not_allowed" in low):
        return True
    return False


def _codex_fp_headers() -> dict:
    """Codex CLI 客户端指纹头: 过星驰等站的 codex_cli_only 门禁 (请求头级检测)。"""
    import uuid as _uuid
    return {
        "User-Agent": "codex_cli_rs/0.164.0 (Windows 10.0.19045; x86_64) WindowsTerminal",
        "originator": "codex_cli_rs",
        "OpenAI-Beta": "responses=experimental",
        "Accept": "text/event-stream",
        "session_id": str(_uuid.uuid4()),
    }


def _responses_sse_final(resp) -> dict:
    """聚合 Responses API SSE 流, 返回 response.completed/incomplete 里的最终 response 对象。"""
    final = None
    for raw in resp.iter_lines(chunk_size=None, decode_unicode=False):
        if not raw:
            continue
        line = raw.decode("utf-8", "ignore").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            ev = json.loads(payload)
        except ValueError:
            continue
        if (ev.get("type") or "") in ("response.completed", "response.incomplete"):
            final = ev.get("response") or {}
            break
    return final


# 上游 200 但内容是营销/额度广告文案 (如肖恩AI "免费额度已用完...限时立减"), 不是真回答
_AD_MARKERS = ("免费额度已用完", "额度已用完", "限时立减", "无限月卡", "免登录直充", "充值续聊", "立减¥")


def _looks_like_ad(text: str) -> bool:
    t = text or ""
    return any(m in t for m in _AD_MARKERS)


def _chat_to_responses(body: dict, force_stream: bool = False) -> dict:
    """chat/completions 请求体 -> Responses API 请求体 (带 Codex CLI 门禁所需字段)。"""
    sys_txt = "\n".join(
        (m.get("content") if isinstance(m.get("content"), str) else "")
        for m in body.get("messages") or [] if (m.get("role") or "") == "system"
    ).strip()
    inp = []
    for m in body.get("messages") or []:
        role = m.get("role") or "user"
        if role == "system":
            continue   # system 已并入 instructions
        typ = "output_text" if role == "assistant" else "input_text"
        c = m.get("content")
        parts = []
        if isinstance(c, str):
            parts = [{"type": typ, "text": c}]
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"):
                    parts.append({"type": typ, "text": p.get("text", "")})
        if parts:
            inp.append({"role": role, "content": parts})
    rb = {"model": body.get("model"), "input": inp,
          "instructions": sys_txt or "You are Codex.",
          "store": False,
          "stream": True if force_stream else bool(body.get("stream"))}
    if body.get("max_tokens") is not None:
        rb["max_output_tokens"] = body["max_tokens"]
    for k in ("temperature", "top_p"):
        if body.get(k) is not None:
            rb[k] = body[k]
    return rb


def _responses_to_chat(d: dict, model: str) -> dict:
    """Responses API 响应 -> chat.completion 格式。"""
    text, finish = [], "stop"
    for o in d.get("output") or []:
        if not isinstance(o, dict):
            continue
        if o.get("status") and o["status"] != "completed":
            finish = "length" if o["status"] == "incomplete" else finish
        for c in o.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "output_text":
                text.append(c.get("text") or "")
    u = d.get("usage") or {}
    it, ot = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    return {"id": d.get("id") or f"chatcmpl-{int(time.time())}", "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": "".join(text)},
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": it, "completion_tokens": ot, "total_tokens": it + ot}}


def _responses_stream_to_chat(resp, model: str):
    """Responses API SSE -> chat.completion.chunk SSE 生成器。"""
    cid = f"chatcmpl-{int(time.time())}"
    import json as _json
    for raw in resp.iter_lines(chunk_size=None, decode_unicode=False):
        if not raw:
            continue
        line = raw.decode("utf-8", "ignore").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            ev = _json.loads(payload)
        except ValueError:
            continue
        et = ev.get("type") or ""
        if et == "response.output_text.delta":
            delta = ev.get("delta") or ""
            if delta:
                yield (_json.dumps({"id": cid, "object": "chat.completion.chunk",
                                    "created": int(time.time()), "model": model,
                                    "choices": [{"index": 0, "delta": {"content": delta},
                                                 "finish_reason": None}]}
                                   , ensure_ascii=False) + "\n\n").encode("utf-8")
        elif et in ("response.completed", "response.incomplete"):
            yield (_json.dumps({"id": cid, "object": "chat.completion.chunk",
                                "created": int(time.time()), "model": model,
                                "choices": [{"index": 0, "delta": {},
                                             "finish_reason": "stop" if et == "response.completed" else "length"}]}
                               , ensure_ascii=False) + "\n\n").encode("utf-8")
    yield b"data: [DONE]\n\n"


def load_sites() -> list:
    if not os.path.exists(CONFIG_FILE):
        sys.exit(f"[x] 没找到 {CONFIG_FILE}, 先跑: python3 {sys.argv[0]} init")
    with open(CONFIG_FILE, encoding="utf-8") as f:
        cfg = json.load(f)
    return [Site(s) for s in cfg.get("sites") or []]


def pick_site(sites, name, safe=False):
    """按 uid 优先、name 其次定位站点。safe=True 找不到返回 None (面板用, 避免 sys.exit 杀进程)。"""
    for s in sites:
        if name and getattr(s, "uid", "") and s.uid == name:
            return s
    for s in sites:
        if s.name == name:
            return s
    if safe:
        return None
    sys.exit(f"[x] 没找到站点 '{name}', 现有: {', '.join(s.name for s in sites)}")


def cmd_list(sites):
    if not sites:
        print("[i] 还没有站点, 编辑 sites.json 后直接在面板里看")
        return
    print(f"{'站点':<14}{'账号':<14}{'余额($)':>10}{'已用($)':>10}   状态")
    print("-" * 60)
    total = 0.0
    for s in sites:
        try:
            if not s.login():
                continue
            b = s.balance()
        except requests.RequestException as e:
            print(f"{s.name:<14}-  网络错误: {e}")
            continue
        if b.get("ok"):
            total += b["balance_usd"]
            print(f"{s.name:<14}{str(b.get('user')):<14}{b['balance_usd']:>10}{b['used_usd']:>10}   OK")
        else:
            print(f"{s.name:<14}-  失败: {b.get('error')}")
    print("-" * 60)
    print(f"合计可用余额: ${total:.2f}")


def cmd_checkin(sites, only=None):
    if not sites:
        print("[i] 还没有站点可签, 先编辑 sites.json")
        return
    for s in sites:
        if only and s.name != only:
            continue
        if not s.cfg.get("check_in", True):
            print(f"  [skip] {s.name}: 配置里未启用签到")
            continue
        print(f"  -> {s.name}: ", end="", flush=True)
        try:
            if not s.login():
                continue
        except requests.RequestException as e:
            print(f"网络错误 {e}")
            continue
        r = s.check_in()
        mark = "✓" if r.get("ok") else ("!" if "已" in (r.get("message") or "") else "✗")
        print(f"{mark} {r.get('message')}  ({r.get('endpoint', '-')})")


def cmd_tokens(site):
    if not site.login():
        return
    ts = site.tokens()
    if not ts:
        print(f"  [!] {site.name}: 没拿到令牌 (可能站点接口不同)")
        return
    print(f"{site.name} 共 {len(ts)} 个 Key:")
    for t in ts:
        remain = f"${t['remain_usd']}" if t["remain_usd"] is not None else "无限"
        print(f"  [{t['status']}] {t['name']:<16} {t['sk'][:18]}...  剩余 {remain} / 已用 ${t['used_usd']}")


def cmd_export(site, fmt):
    if not site.login():
        return
    ts = site.tokens()
    active = [t for t in ts if t["status"] == "启用"] or ts
    if not active:
        print(f"[x] {site.name}: 无可用 Key")
        return
    if fmt == "9router":
        # 9router/new-api 添加 OpenAI 兼容渠道所需
        for t in active:
            print(f"# {site.name} - {t['name']}")
            print(f"OPENAI_BASE_URL={site.base}/v1")
            print(f"OPENAI_API_KEY={t['sk']}")
            print()
    else:
        print(json.dumps({
            "name": site.name, "base_url": f"{site.base}/v1",
            "keys": [{"name": t["name"], "key": t["sk"]} for t in active],
        }, ensure_ascii=False, indent=2))


# ============================================================
# Web 面板: python3 relay_hub.py serve --port 18080
# ============================================================

# Turnstile 前端初始化块 (登录页按 sitekey 动态注入; 未配置验证时整块替换为空)
_TS_INIT_TEMPLATE = """
<script>window.__TSK='__TS_SITEKEY__';
var _tsW={};
function _tsRender(id){if(!window.turnstile||!window.__TSK||_tsW[id]!==undefined)return;try{_tsW[id]=turnstile.render('#'+id,{sitekey:window.__TSK});}catch(e){}}
function _tsOnload(){_tsRender('ts-login');_tsRender('ts-reg');}
function _tsTok(id){try{return window.turnstile?turnstile.getResponse(_tsW[id]):''}catch(e){return ''}}
</script>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=_tsOnload&render=explicit" async defer></script>
"""

LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · Relay Hub</title>
<style>
:root{
  --bg:#070b16; --card:#161c25; --card2:#151b24; --border:rgba(148,163,184,.16);
  --fg:#e6eaf2; --dim:#8a94ab; --green:#34d399; --red:#f87171; --blue:#7da2ff;
}
*{box-sizing:border-box;margin:0;padding:0}
body{
  background:
    radial-gradient(900px 500px at 20% -10%, rgba(76,110,245,.16), transparent 60%),
    radial-gradient(700px 450px at 110% 20%, rgba(139,92,246,.12), transparent 55%),
    var(--bg);
  color:var(--fg);font:14px/1.6 -apple-system,'PingFang SC','Microsoft YaHei',sans-serif;
  min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px;
  -webkit-font-smoothing:antialiased;
}
.login{
  background:linear-gradient(160deg,rgba(30,38,50,.55),rgba(22,28,37,.45)) padding-box,
    linear-gradient(150deg,rgba(148,163,184,.25),rgba(148,163,184,.06) 55%) border-box;
  border:1px solid transparent;border-radius:18px;
  padding:38px 34px;width:min(360px,94vw);
  box-shadow:0 24px 80px -20px rgba(0,0,0,.7);backdrop-filter:blur(12px);
}
h1{font-size:23px;font-weight:700;margin-bottom:4px;letter-spacing:.3px;
  background:linear-gradient(120deg,#e4eaf1 30%,var(--blue) 75%);
  -webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
.sub{color:var(--dim);font-size:13px;margin-bottom:24px}
label{display:block;font-size:12px;color:var(--dim);margin:14px 0 6px}
input{width:100%;background:rgba(148,163,184,.07);border:1px solid var(--border);border-radius:10px;
  color:var(--fg);padding:11px 13px;font-size:14px;outline:none;transition:.16s}
input:focus{border-color:var(--blue);box-shadow:0 0 0 3px rgba(96,165,250,.12)}
button{width:100%;margin-top:24px;background:linear-gradient(135deg,#4c6ef5,#8b5cf6);border:none;border-radius:10px;
  color:#fff;font-size:15px;font-weight:600;padding:12px;cursor:pointer;transition:.16s;
  box-shadow:0 4px 16px -6px rgba(14,165,233,.5)}
button:hover{filter:brightness(1.12);transform:translateY(-1px)}
.err{background:rgba(248,113,113,.1);border:1px solid rgba(248,113,113,.35);color:var(--red);
  border-radius:9px;padding:8px 12px;font-size:13px;margin-bottom:6px;display:none}
.err.show{display:block}
.err.good{background:rgba(52,211,153,.1);border-color:rgba(52,211,153,.35);color:var(--green)}
.alt{text-align:center;font-size:13px;color:var(--dim);margin-top:18px}
.alt a{color:var(--blue);text-decoration:none;cursor:pointer;font-weight:600}
.alt a:hover{text-decoration:underline}
#f-reg button{background:linear-gradient(135deg,#6366f1,#8b5cf6);box-shadow:0 4px 16px -6px rgba(139,92,246,.5)}
</style>
</head>
<body>
<form class="login" id="f-login" method="POST" action="/login">
  <h1>Relay Hub</h1>
  <div class="sub">中转站账号管理面板</div>
  <div class="err" id="err"><!--ERR--></div>
  <label>账号</label>
  <input name="username" autocomplete="username" autofocus required>
  <label>密码</label>
  <input name="password" type="password" autocomplete="current-password" required>
  <input type="hidden" name="cf-turnstile-response" id="ts-input">
  <div id="ts-login" style="margin:12px 0;display:flex;justify-content:center"></div>
  <button type="submit">登 录</button>
  <div class="alt">没有账号? <a id="go-reg">申请内测资格</a></div>
</form>
<div class="login" id="f-reg" style="display:none">
  <h1>申请内测资格</h1>
  <div class="sub">提交后由管理员审核, 通过后即可登录</div>
  <div class="err" id="rerr"></div>
  <label>账号名</label>
  <input id="rg-name" placeholder="2-32 位字母 / 数字 / 中文 / 下划线">
  <label>QQ号 (审核用)</label>
  <input id="rg-qq" inputmode="numeric" placeholder="请使用此QQ号进群 1131835986">
  <div style="font-size:12px;color:var(--dim);margin-top:5px">💡 请先使用此 QQ 号加入群 1131835986, 管理员会核对进群情况</div>
  <label>密码 (至少 6 位)</label>
  <input id="rg-pass" type="password" autocomplete="new-password">
  <label>确认密码</label>
  <input id="rg-pass2" type="password" autocomplete="new-password">
  <label>备注 (选填, 给管理员的话)</label>
  <input id="rg-note" placeholder="如: 想聚合自用, 找 XXX 内推">
  <div id="ts-reg" style="margin:12px 0;display:flex;justify-content:center"></div>
  <button id="rg-go" type="button">提交申请</button>
  <div class="alt"><a id="go-login">← 返回登录</a></div>
</div>
__TS_INIT__
<script>
const errBox=document.getElementById('err');
if(errBox.textContent.trim())errBox.classList.add('show');
const fL=document.getElementById('f-login'),fR=document.getElementById('f-reg'),
      rerr=document.getElementById('rerr');
document.getElementById('go-reg').onclick=()=>{fL.style.display='none';fR.style.display='';rerr.className='err';rerr.style.display='none';window._tsRender&&_tsRender('ts-reg');};
if(location.search.indexOf('reg=1')>-1){document.getElementById('go-reg').click();}
document.getElementById('go-login').onclick=()=>{fR.style.display='none';fL.style.display='';window._tsRender&&_tsRender('ts-login');};
fL.addEventListener('submit',(e)=>{
  if(!window.__TSK)return;                       // 未配置人机验证 → 不拦截
  const t=_tsTok('ts-login');
  document.getElementById('ts-input').value=t;
  if(!t){e.preventDefault();errBox.textContent='请先完成人机验证';errBox.classList.add('show');}
});
document.getElementById('rg-go').onclick=async()=>{
  const btn=document.getElementById('rg-go');
  rerr.classList.remove('good');rerr.style.display='none';
  const tt=window.__TSK?_tsTok('ts-reg'):'';
  if(window.__TSK&&!tt){rerr.textContent='请先完成人机验证';rerr.style.display='block';return;}
  btn.disabled=true;btn.textContent='提交中…';
  try{
    const r=await fetch('/api/register',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({name:document.getElementById('rg-name').value.trim(),
        qq:document.getElementById('rg-qq').value.trim(),
        password:document.getElementById('rg-pass').value,
        password2:document.getElementById('rg-pass2').value,
        note:document.getElementById('rg-note').value,
        turnstile:tt})});
    const d=await r.json();
    if(d.ok){
      rerr.textContent='✓ '+d.message; rerr.classList.add('good'); rerr.style.display='block';
      document.getElementById('rg-go').textContent='已提交';
      setTimeout(()=>{document.getElementById('go-login').click();},1600);
    }else{
      rerr.textContent=d.message||'提交失败'; rerr.style.display='block';
    }
  }catch(e){rerr.textContent='网络错误: '+e.message;rerr.style.display='block';}
  btn.disabled=false;btn.textContent='提交申请';
};
</script>
</body>
</html>"""

# 公开首页: 营销落地页 (参考 new-api 官网规格), 兼容旧内核 (ES5 / flex 双前缀 / 渐变双写)
HOME_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Relay Hub - AI 中转站聚合网关</title>
<meta name="description" content="自托管 AI 中转站聚合网关: 多站点聚合、统一密钥、智能调度、自动签到">
<link rel="icon" href="/favicon.ico">
<style>
*{margin:0;padding:0;box-sizing:border-box;-webkit-box-sizing:border-box}
body{
  background:#070b16;color:#e6eaf2;
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",Helvetica,Arial,sans-serif;
  line-height:1.6;-webkit-font-smoothing:antialiased;overflow-x:hidden;
}
a{text-decoration:none;color:inherit}
.wrap{max-width:1120px;margin:0 auto;padding:0 24px;position:relative;z-index:2}
/* ---- 背景装饰: 网格 + 光晕 ---- */
.bg{position:absolute;top:0;left:0;right:0;bottom:0;overflow:hidden;pointer-events:none;z-index:1}
.grid{position:absolute;top:0;left:0;right:0;height:520px;
  background-image:-webkit-linear-gradient(rgba(99,130,255,.07) 1px,transparent 1px),-webkit-linear-gradient(90deg,rgba(99,130,255,.07) 1px,transparent 1px);
  background-image:linear-gradient(rgba(99,130,255,.07) 1px,transparent 1px),linear-gradient(90deg,rgba(99,130,255,.07) 1px,transparent 1px);
  background-size:44px 44px;
  -webkit-mask-image:-webkit-linear-gradient(#000 0%,transparent 100%);
  mask-image:-webkit-linear-gradient(#000 0%,transparent 100%);
}
.orb{position:absolute;border-radius:50%;filter:blur(110px);-webkit-filter:blur(110px);opacity:.5}
.orb1{width:520px;height:520px;top:-160px;left:-140px;background:#2743b8}
.orb2{width:460px;height:460px;top:60px;right:-160px;background:#6d28d9;opacity:.35}
/* ---- nav ---- */
nav{
  display:-webkit-flex;display:flex;
  -webkit-align-items:center;align-items:center;
  -webkit-justify-content:space-between;justify-content:space-between;
  padding:20px 0;position:relative;z-index:3;
}
.brand{display:-webkit-flex;display:flex;-webkit-align-items:center;align-items:center;font-size:20px;font-weight:800;letter-spacing:.4px}
.brand svg{margin-right:10px;display:block}
.nav-r{display:-webkit-flex;display:flex;-webkit-align-items:center;align-items:center}
.nav-r .ghost{color:#aeb9d4;font-size:14.5px;margin-right:22px;-webkit-transition:color .2s;transition:color .2s}
.nav-r .ghost:hover{color:#fff}
.btn{
  display:inline-block;padding:10px 24px;border-radius:11px;font-size:14.5px;font-weight:700;
  -webkit-transition:opacity .2s,-webkit-transform .2s,-webkit-box-shadow .2s;
  transition:opacity .2s,transform .2s,box-shadow .2s;cursor:pointer;border:0;text-align:center;
}
.btn-primary{background:-webkit-linear-gradient(135deg,#4c6ef5,#8b5cf6);background:linear-gradient(135deg,#4c6ef5,#8b5cf6);color:#fff;
  -webkit-box-shadow:0 8px 26px -8px rgba(92,110,255,.55);box-shadow:0 8px 26px -8px rgba(92,110,255,.55)}
.btn-ghost{border:1px solid #2c3550;color:#c3cbdd;background:rgba(18,24,40,.6)}
.btn:hover{opacity:.92;-webkit-transform:translateY(-1px);transform:translateY(-1px)}
.btn:active{-webkit-transform:scale(.97);transform:scale(.97)}
/* ---- hero ---- */
.hero{text-align:center;padding:96px 0 64px}
.hero-badge{
  display:inline-block;font-size:12.5px;color:#8fa3ff;border:1px solid #33407a;
  border-radius:999px;padding:6px 18px;margin-bottom:28px;letter-spacing:2px;
  -webkit-animation:fadeUp .7s .05s ease backwards;animation:fadeUp .7s .05s ease backwards;
}
.hero h1{font-size:62px;line-height:1.18;font-weight:900;letter-spacing:1px;
  -webkit-animation:fadeUp .8s .15s ease backwards;animation:fadeUp .8s .15s ease backwards}
.hero h1 .grad{
  background:-webkit-linear-gradient(135deg,#7da2ff 10%,#c493ff 90%);
  background:linear-gradient(135deg,#7da2ff 10%,#c493ff 90%);
  -webkit-background-clip:text;background-clip:text;
  -webkit-text-fill-color:transparent;color:#7da2ff;
}
.hero p.sub{color:#9aa5bd;font-size:17px;margin:24px auto 40px;max-width:600px;
  -webkit-animation:fadeUp .8s .25s ease backwards;animation:fadeUp .8s .25s ease backwards}
.hero-btns{-webkit-animation:fadeUp .8s .35s ease backwards;animation:fadeUp .8s .35s ease backwards}
.hero-btns .btn{padding:14px 36px;font-size:15.5px;margin:6px 8px;border-radius:13px}
/* ---- 统计条 ---- */
.stats{
  display:-webkit-flex;display:flex;-webkit-flex-wrap:wrap;flex-wrap:wrap;
  -webkit-justify-content:center;justify-content:center;
  border:1px solid #1c2440;border-radius:20px;background:rgba(13,18,34,.72);
  max-width:860px;margin:44px auto 0;
  -webkit-animation:fadeUp .8s .45s ease backwards;animation:fadeUp .8s .45s ease backwards;
}
.stat{-webkit-flex:1 1 180px;flex:1 1 180px;padding:26px 14px;text-align:center;border-left:1px solid #1c2440}
.stat:first-child{border-left:0}
.stat .num{font-size:34px;font-weight:800;letter-spacing:1px;
  background:-webkit-linear-gradient(135deg,#8fb0ff,#c9a4ff);background:linear-gradient(135deg,#8fb0ff,#c9a4ff);
  -webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;color:#8fb0ff}
.stat .lab{color:#77809b;font-size:13px;margin-top:4px;letter-spacing:1px}
/* ---- 跑马灯 ---- */
.sect-tag{text-align:center;color:#6f7a95;font-size:13px;letter-spacing:3px;margin:78px 0 26px}
.marq{overflow:hidden;white-space:nowrap;position:relative;z-index:2;
  border-top:1px solid #151c30;border-bottom:1px solid #151c30;padding:20px 0;
  -webkit-mask-image:-webkit-linear-gradient(90deg,transparent,#000 12%,#000 88%,transparent);
  mask-image:-webkit-linear-gradient(90deg,transparent,#000 12%,#000 88%,transparent);}
.marq-track{display:inline-block;-webkit-animation:marq 32s linear infinite;animation:marq 32s linear infinite}
@-webkit-keyframes marq{from{-webkit-transform:translateX(0)}to{-webkit-transform:translateX(-50%)}}
@keyframes marq{from{transform:translateX(0)}to{transform:translateX(-50%)}}
.chip{
  display:inline-block;margin:0 12px;padding:10px 22px;border-radius:12px;
  background:#0f1526;border:1px solid #1e2742;color:#a7b2cc;font-size:14.5px;font-weight:600;
}
/* ---- 区块标题 ---- */
.sec{padding:78px 0 8px;text-align:center}
.sec h2{font-size:36px;font-weight:800;letter-spacing:.5px}
.sec p.d{color:#8a94ab;font-size:15.5px;margin-top:14px}
.sec h2 .grad{
  background:-webkit-linear-gradient(135deg,#7da2ff,#c493ff);background:linear-gradient(135deg,#7da2ff,#c493ff);
  -webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;color:#7da2ff}
/* ---- 特性卡 ---- */
.feats{
  display:-webkit-flex;display:flex;-webkit-flex-wrap:wrap;flex-wrap:wrap;
  -webkit-justify-content:center;justify-content:center;padding:36px 0 8px;
}
.card{
  width:340px;margin:10px;padding:30px 28px;border-radius:18px;
  background:rgba(18,24,40,.85);border:1px solid #222b45;text-align:left;
  -webkit-transition:opacity .65s ease,-webkit-transform .65s ease;
  transition:opacity .65s ease,transform .65s ease,-webkit-transform .65s ease;
}
.reveal{opacity:0;-webkit-transform:translateY(26px);transform:translateY(26px);
  -webkit-transition:opacity .7s ease,-webkit-transform .7s ease;
  transition:opacity .7s ease,transform .7s ease,-webkit-transform .7s ease}
.reveal.in{opacity:1;-webkit-transform:none;transform:none}
.reveal.card.in:hover{-webkit-transform:translateY(-6px);transform:translateY(-6px);border-color:#3a4a7d;
  -webkit-box-shadow:0 18px 44px -12px rgba(76,110,245,.4);box-shadow:0 18px 44px -12px rgba(76,110,245,.4)}
.card .ico{
  width:46px;height:46px;border-radius:13px;padding:11px;
  background:-webkit-linear-gradient(135deg,#22305e,#3b2f6e);background:linear-gradient(135deg,#22305e,#3b2f6e);
  border:1px solid #33407a;
}
.card h3{font-size:17px;margin:16px 0 8px;font-weight:700}
.card p{color:#8a94ab;font-size:14px;line-height:1.8}
/* ---- API 演示 ---- */
.api-demo{
  display:-webkit-flex;display:flex;-webkit-flex-wrap:wrap;flex-wrap:wrap;
  -webkit-align-items:center;align-items:center;-webkit-justify-content:center;justify-content:center;
  padding:40px 0 8px;gap:0;
}
.api-txt{width:420px;max-width:100%;text-align:left;padding:12px}
.api-txt h3{font-size:24px;font-weight:800;margin-bottom:12px}
.api-txt p{color:#8a94ab;font-size:14.5px;line-height:1.85}
.api-txt .pill{display:inline-block;margin:14px 6px 0 0;padding:6px 14px;border-radius:999px;
  font-size:12.5px;color:#8fa3ff;border:1px solid #2c3a6e;background:rgba(76,110,245,.08);font-family:ui-monospace,Consolas,monospace}
pre.code{
  width:520px;max-width:100%;margin:16px;padding:24px 26px;border-radius:16px;text-align:left;
  background:#0b1020;border:1px solid #222b45;overflow:auto;
  font-family:ui-monospace,Consolas,Menlo,monospace;font-size:13px;line-height:1.9;color:#b8c2dc;
}
pre.code .c1{color:#5a6685}
pre.code .k1{color:#7ee0a3}
pre.code .k2{color:#8fa3ff}
/* ---- 三步 ---- */
.steps{display:-webkit-flex;display:flex;-webkit-flex-wrap:wrap;flex-wrap:wrap;-webkit-justify-content:center;justify-content:center;padding:34px 0 6px}
.step{width:320px;margin:10px;padding:30px 26px;border-radius:18px;background:rgba(18,24,40,.85);border:1px solid #222b45;text-align:left}
.step .n{font-size:15px;font-weight:800;color:#070b16;width:38px;height:38px;line-height:38px;text-align:center;border-radius:11px;
  background:-webkit-linear-gradient(135deg,#4c6ef5,#8b5cf6);background:linear-gradient(135deg,#4c6ef5,#8b5cf6)}
.step h3{font-size:17px;margin:16px 0 8px}
.step p{color:#8a94ab;font-size:14px;line-height:1.8}
/* ---- CTA ---- */
.cta{
  max-width:860px;margin:80px auto 0;padding:56px 34px;text-align:center;border-radius:24px;
  background:rgba(15,21,38,.9);border:1px solid #2a3560;position:relative;overflow:hidden;
}
.cta .orb3{position:absolute;width:340px;height:340px;border-radius:50%;background:#4c6ef5;filter:blur(100px);-webkit-filter:blur(100px);opacity:.3;top:-120px;left:50%;margin-left:-170px}
.cta h2{font-size:34px;font-weight:900;position:relative}
.cta p{color:#9aa5bd;margin:14px 0 30px;position:relative}
.cta .btn{position:relative;padding:14px 40px;font-size:15.5px;border-radius:13px}
/* ---- footer ---- */
footer{border-top:1px solid #151c30;margin-top:80px;padding:30px 0 38px;text-align:center;color:#5c6680;font-size:13px;position:relative;z-index:2}
footer a{color:#8fa3ff}
/* ---- 响应式 ---- */
@media (max-width:960px){
  .hero{padding:64px 0 48px}
  .hero h1{font-size:44px}
  .sec h2{font-size:29px}
  .stat{-webkit-flex:1 1 40%;flex:1 1 40%}
  .stat:nth-child(3){border-left:0;border-top:1px solid #1c2440}
  .stat:nth-child(4){border-top:1px solid #1c2440}
  .api-txt,.api-demo pre.code{width:100%}
}
@media (max-width:640px){
  .hero{padding:46px 0 36px}
  .hero h1{font-size:33px;letter-spacing:0}
  .hero p.sub{font-size:14.5px;margin:16px auto 28px}
  .sec{padding:52px 0 6px}
  .sec h2{font-size:24px}
  .card,.step{width:100%;margin:9px 0;padding:24px 22px}
  .hero-btns .btn{display:block;width:88%;margin:9px auto}
  .stat{-webkit-flex:1 1 50%;flex:1 1 50%;padding:20px 8px}
  .stat .num{font-size:26px}
  .cta{padding:40px 24px}
  .cta h2{font-size:25px}
  nav{padding:15px 0}
  .brand{font-size:17.5px}
  .nav-r .ghost{display:none}
}
@media (max-width:380px){ .hero h1{font-size:27px} }
</style>
</head>
<body>
<div class="bg"><div class="grid"></div><div class="orb orb1"></div><div class="orb orb2"></div></div>
<div class="wrap">
  <nav>
    <div class="brand">
      <svg width="32" height="32" viewBox="0 0 512 512" xmlns="http://www.w3.org/2000/svg">
        <defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stop-color="#1E2952"/><stop offset="1" stop-color="#4C6EF5"/>
        </linearGradient></defs>
        <rect width="512" height="512" rx="110" fill="url(#lg)"/>
        <g stroke="#fff" stroke-width="30" stroke-linecap="round">
          <line x1="120" y1="152" x2="305" y2="256"/><line x1="100" y1="256" x2="305" y2="256"/>
          <line x1="120" y1="360" x2="305" y2="256"/><line x1="305" y1="256" x2="404" y2="196"/>
          <line x1="305" y1="256" x2="404" y2="316"/>
        </g>
        <circle cx="120" cy="152" r="34" fill="#fff"/><circle cx="100" cy="256" r="34" fill="#fff"/>
        <circle cx="120" cy="360" r="34" fill="#fff"/><circle cx="404" cy="196" r="28" fill="#fff"/>
        <circle cx="404" cy="316" r="28" fill="#fff"/>
        <circle cx="305" cy="256" r="86" fill="#fff"/>
        <path d="M299 222 L325 222 L307 252 L327 252 L289 290 L301 262 L281 262 Z" fill="#6D28D9"/>
      </svg>
      Relay Hub
    </div>
    <div class="nav-r">
      <a class="ghost" href="/login?reg=1">申请内测</a>
      <a class="btn btn-primary" href="__PANEL_URL__">__NAV_TXT__</a>
    </div>
  </nav>

  <div class="hero">
    <div class="hero-badge">SELF-HOSTED AI GATEWAY</div>
    <h1>一个入口,万站通行<br><span class="grad">一把密钥,聚合全部模型</span></h1>
    <p class="sub">让 Claude 写一段代码, 再让 GPT 来审查, 换 Gemini 补一份测试——<br>它们在你自己的聚合密钥里相遇, 中转站的余额、签到与调度交给面板打理。</p>
    <div class="hero-btns">
      <a class="btn btn-primary" href="__PANEL_URL__">进入面板 →</a>
      <a class="btn btn-ghost" href="/login?reg=1">申请内测</a>
    </div>
    <div class="stats">
      <div class="stat"><div class="num" id="st-sites">—</div><div class="lab">接入中转站</div></div>
      <div class="stat"><div class="num" id="st-models">—</div><div class="lab">聚合可用模型</div></div>
      <div class="stat"><div class="num">4<span style="-webkit-text-fill-color:#c493ff">轮</span></div><div class="lab">签到失败自动重试</div></div>
      <div class="stat"><div class="num">7×24</div><div class="lab">全天候余额监控</div></div>
    </div>
  </div>
</div>

<div class="sect-tag">OPENAI &amp; ANTHROPIC COMPATIBLE · 开箱即用的客户端</div>
<div class="marq"><div class="marq-track" id="marq">
  <span class="chip">Cherry Studio</span><span class="chip">ChatBox</span><span class="chip">NextChat</span><span class="chip">LobeChat</span><span class="chip">Open WebUI</span><span class="chip">Cline</span><span class="chip">沉浸式翻译</span><span class="chip">LibreChat</span><span class="chip">Dify</span><span class="chip">n8n</span>
</div></div>

<div class="wrap">
  <div class="sec">
    <h2>一套 <span class="grad">API 端点</span>,覆盖全部中转站</h2>
    <p class="d">100% 兼容 OpenAI / Anthropic 协议——把 base_url 指过来, 其余什么都不用改。</p>
  </div>
  <div class="api-demo">
    <div class="api-txt">
      <h3>统一 API 接入</h3>
      <p>一个聚合密钥打通全部上游站点: 按余额与可用性智能调度, 失败自动降级重试, 粘性会话与并发控制开箱即用。</p>
      <span class="pill">/v1/chat/completions</span><span class="pill">/v1/messages</span><span class="pill">/v1/models</span>
    </div>
    <pre class="code"><span class="c1"># 任意支持 OpenAI 协议的客户端</span>
base_url = <span class="k1">"https://hub.fesui67.de5.net/v1"</span>
api_key  = <span class="k1">"sk-rh-聚合密钥"</span>

<span class="c1"># 或者直接 curl</span>
curl <span class="k2">https://hub.fesui67.de5.net/v1/chat/completions</span> \
  -H <span class="k1">"Authorization: Bearer sk-rh-***"</span> \
  -d <span class="k1">'{"model":"claude-sonnet-4-5","messages":[...]}'</span></pre>
  </div>

  <div class="sec">
    <h2>把杂活交给<span class="grad">面板</span>, 你只管用</h2>
    <p class="d">为「手里一把中转站」的玩家设计的自动化管家。</p>
  </div>
  <div class="feats">
    <div class="card">
      <div class="ico"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#a5b8ff" stroke-width="2" stroke-linecap="round"><path d="M4 6h6M4 12h6M4 18h6"/><circle cx="18" cy="12" r="3.2"/><path d="M10 6c4 0 3 6 4.8 6M10 18c4 0 3-6 4.8-6"/></svg></div>
      <h3>多站点聚合</h3>
      <p>各类中转站统一接入, 余额自动轮询, 死站自动休眠与一键唤醒, 状态一眼看清。</p>
    </div>
    <div class="card">
      <div class="ico"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#a5b8ff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 L5 13 h6 l-2 9 8-11 h-6 z"/></svg></div>
      <h3>统一网关密钥</h3>
      <p>一个 sk- 密钥打通全部上游, 完整兼容 OpenAI / Anthropic 协议, 客户端零改造。</p>
    </div>
    <div class="card">
      <div class="ico"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#a5b8ff" stroke-width="2" stroke-linecap="round"><rect x="3" y="4" width="18" height="14" rx="2"/><path d="M8 21h8M12 18v3M7 9l3 3-3 3M12 15h5"/></svg></div>
      <h3>智能调度</h3>
      <p>按余额与可用性自动选站转发, 失败自动降级重试, 支持粘性会话与并发控制。</p>
    </div>
    <div class="card">
      <div class="ico"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#a5b8ff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"/><path d="M8 16v-5M12 16V8M16 16v-3"/></svg></div>
      <h3>用量统计</h3>
      <p>Token 级计费明细, 按模型 / 按站点 / 按密钥多维统计, 模型价格一目了然。</p>
    </div>
    <div class="card">
      <div class="ico"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#a5b8ff" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/></svg></div>
      <h3>自动签到</h3>
      <p>每日定时全自动签到, 失败智能重试, 登录态持久化, 免频繁风控。</p>
    </div>
    <div class="card">
      <div class="ico"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="#a5b8ff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l9 16H3z"/><path d="M12 10v4M12 17h.01"/></svg></div>
      <h3>安全防护</h3>
      <p>人机验证拦截爆破, 会话签名防串号, 配置原子写入与自动备份。</p>
    </div>
  </div>

  <div class="sec">
    <h2>三步, 开始<span class="grad">聚合</span></h2>
  </div>
  <div class="steps">
    <div class="step"><div class="n">01</div><h3>加入内测</h3><p>提交注册申请, 管理员审核通过后获得面板账号。</p></div>
    <div class="step"><div class="n">02</div><h3>配置中转站</h3><p>添加你手里的中转站, 粘贴 Key 即自动登录、监控余额。</p></div>
    <div class="step"><div class="n">03</div><h3>接入任意客户端</h3><p>生成聚合密钥, Cherry Studio / Cline / 沉浸式翻译直接用。</p></div>
  </div>

  <div class="cta">
    <div class="orb3"></div>
    <h2>管好你手里的每一个中转站</h2>
    <p>申请内测名额, 五分钟把散落的中转站收进一块面板。</p>
    <a class="btn btn-primary" href="/login?reg=1">立即申请内测 →</a>
  </div>

  <footer>
    Relay Hub · 自托管 AI 网关聚合方案<br><br>
    <a href="__PANEL_URL__">面板登录</a> &nbsp;·&nbsp; <a href="/login?reg=1">申请内测</a>
  </footer>
</div>
<script>
(function(){
  // 客户端跑马灯: 内容复制一份实现无缝循环
  var t = document.getElementById('marq');
  if (t) t.innerHTML += t.innerHTML;
  // 统计数字: 公开接口 + 回落
  function set(id, v){ var e = document.getElementById(id); if(e) e.textContent = v; }
  try {
    var x = new XMLHttpRequest();
    x.open('GET', '/api/public/stats', true);
    x.onreadystatechange = function(){
      if (x.readyState === 4 && x.status === 200){
        try {
          var d = JSON.parse(x.responseText);
          set('st-sites', (d.sites || 0) + '+');
          set('st-models', (d.models > 0 ? d.models : 100) + '+');
        } catch(e){}
      }
    };
    x.send();
  } catch(e){}
  set('st-sites', '10+'); set('st-models', '100+');   // 回落默认值
  // 滚动渐入 (旧内核无 IntersectionObserver 则直接显示)
  if(!window.IntersectionObserver) return;
  var els = document.querySelectorAll('.card, .step, .sec, .api-demo, .cta, footer');
  for(var i = 0; i < els.length; i++){
    var el = els[i];
    if(el.className.indexOf('reveal') > -1) continue;
    el.className += ' reveal';
    el.style.transitionDelay = ((i % 3) * 70) + 'ms';
  }
  var ob = new IntersectionObserver(function(entries){
    for(var j = 0; j < entries.length; j++){
      if(entries[j].isIntersecting){
        entries[j].target.className += ' in';
        ob.unobserve(entries[j].target);
      }
    }
  }, {threshold: 0.1});
  for(var k = 0; k < els.length; k++) ob.observe(els[k]);
})();
</script>
</body>
</html>"""

PANEL_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Relay Hub · 中转站管理面板</title>
<style>
:root{
  --bg:#070b16; --card:rgba(22,28,37,.72); --card2:#151b24; --solid:#171d24;
  --border:rgba(148,163,184,.13); --border2:rgba(148,163,184,.28);
  --fg:#e6eaf2; --dim:#8a94ab; --green:#34d399; --red:#f87171;
  --amber:#fbbf24; --blue:#7da2ff; --violet:#c493ff;
  --mono:'ui-monospace','SF Mono',Consolas,monospace;
  --shadow:0 10px 40px -12px rgba(0,0,0,.55);
  --ok-glow:0 0 8px 1px rgba(52,211,153,.45);
  --err-glow:0 0 8px 1px rgba(248,113,113,.45);
}
*{box-sizing:border-box;margin:0;padding:0}
::selection{background:rgba(96,165,250,.35)}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-thumb{background:#2a3542;border-radius:6px;border:2px solid transparent;background-clip:content-box}
::-webkit-scrollbar-track{background:transparent}
body{
  background:
    radial-gradient(1100px 560px at 10% -8%, rgba(76,110,245,.16), transparent 60%),
    radial-gradient(900px 520px at 108% 4%, rgba(139,92,246,.12), transparent 55%),
    radial-gradient(700px 420px at 50% 115%, rgba(76,110,245,.08), transparent 60%),
    var(--bg);
  color:var(--fg);font:14px/1.65 -apple-system,'PingFang SC','Microsoft YaHei',sans-serif;
  min-height:100vh;-webkit-font-smoothing:antialiased;
}
/* 顶部网格线渐隐 (首页同款) */
body::before{
  content:'';position:fixed;top:0;left:0;right:0;height:560px;pointer-events:none;z-index:0;
  background-image:
    linear-gradient(rgba(99,130,255,.06) 1px,transparent 1px),
    linear-gradient(90deg,rgba(99,130,255,.06) 1px,transparent 1px);
  background-size:44px 44px;
  -webkit-mask-image:linear-gradient(#000 0%,transparent 100%);
  mask-image:linear-gradient(#000 0%,transparent 100%);
}
.pubbar,.wrap{position:relative;z-index:1}
.wrap{max-width:1100px;margin:0 auto;padding:0 20px 48px}
header{
  display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:22px;padding:14px 18px;
  position:sticky;top:12px;z-index:50;
  background:rgba(13,18,30,.78);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  border:1px solid rgba(58,74,125,.4);border-radius:16px;box-shadow:var(--shadow);
}
.logo{display:block;filter:drop-shadow(0 4px 12px rgba(76,110,245,.5))}
h1{font-size:19px;font-weight:800;letter-spacing:.3px;
  background:linear-gradient(120deg,#e6eaf2 25%,var(--blue) 70%,var(--violet));
  -webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
h1 .sub{font-size:12px;color:var(--dim);font-weight:400;margin-left:8px;
  -webkit-text-fill-color:var(--dim);letter-spacing:0}
.spacer{flex:1}
.total{
  font-family:var(--mono);font-size:17px;font-weight:600;color:var(--green);
  background:rgba(52,211,153,.08);border:1px solid rgba(52,211,153,.22);
  padding:5px 14px;border-radius:99px;white-space:nowrap;
}
.total small{color:var(--dim);font-size:11px;margin-right:6px;font-weight:400}
button{
  cursor:pointer;border:1px solid var(--border2);background:rgba(148,163,184,.06);color:var(--fg);
  padding:7px 14px;border-radius:10px;font-size:13px;transition:all .16s ease;
  backdrop-filter:blur(6px);
}
button:hover{border-color:var(--blue);color:var(--blue);background:rgba(96,165,250,.1);transform:translateY(-1px)}
button:active{transform:translateY(0)}
button:disabled{opacity:.4;cursor:not-allowed;transform:none}
button.primary{
  background:linear-gradient(135deg,#4c6ef5,#8b5cf6);border:none;color:#fff;font-weight:600;
  box-shadow:0 6px 22px -8px rgba(92,110,255,.6);
}
button.primary:hover{filter:brightness(1.12);color:#fff;transform:translateY(-1px)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:16px}
.card{
  background:linear-gradient(160deg,rgba(30,38,50,.5),rgba(22,28,37,.4)) padding-box,
    linear-gradient(150deg,rgba(148,163,184,.2),rgba(148,163,184,.05) 55%) border-box;
  border:1px solid transparent;border-radius:16px;padding:18px;
  transition:transform .18s ease,box-shadow .18s ease;
}
.card:hover{transform:translateY(-3px);box-shadow:var(--shadow)}
.card .name{font-size:15px;font-weight:600;display:flex;align-items:center;gap:9px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--dim);flex-shrink:0}
.dot.ok{background:var(--green);box-shadow:var(--ok-glow);animation:pulse 2.6s ease infinite}
.dot.err{background:var(--red);box-shadow:var(--err-glow)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.55}}
.chip{color:var(--dim);font-size:11px;border:1px solid var(--border);border-radius:99px;
  padding:1px 8px;white-space:nowrap}
.bal{font-family:var(--mono);font-size:26px;font-weight:600;margin:12px 0 2px;
  font-variant-numeric:tabular-nums;letter-spacing:-.5px}
.bal small{font-size:12px;color:var(--dim);font-family:inherit;font-weight:400}
.used{color:var(--dim);font-size:12px;font-family:var(--mono)}
.err{color:var(--red);font-size:12px;margin:12px 0}
.acts{display:flex;gap:7px;margin-top:14px;flex-wrap:wrap}
.acts button{padding:5px 11px;font-size:12px;border-radius:8px}
#toast{position:fixed;right:20px;bottom:20px;display:flex;flex-direction:column;gap:8px;z-index:99}
.toast{
  background:rgba(21,27,36,.92);backdrop-filter:blur(10px);border:1px solid var(--border2);
  border-left:3px solid var(--green);padding:10px 16px;border-radius:10px;font-size:13px;
  box-shadow:var(--shadow);animation:in .22s ease;
}
.toast.bad{border-left-color:var(--red)} .toast.warn{border-left-color:var(--amber)}
@keyframes in{from{transform:translateY(10px);opacity:0}}
dialog{
  background:rgba(19,25,33,.92);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);
  border:1px solid var(--border2);border-radius:18px;color:var(--fg);
  padding:22px;width:min(680px,92vw);margin:auto;max-height:88vh;overflow:auto;
  box-shadow:0 24px 80px -20px rgba(0,0,0,.7);
}
.dlg-x{position:sticky;top:-6px;float:right;margin:-8px -8px 0 10px;width:32px;height:32px;
  background:rgba(148,163,184,.08);border:1px solid var(--border);border-radius:9px;color:var(--dim);
  font-size:14px;cursor:pointer;z-index:5;flex-shrink:0;transition:.15s}
.dlg-x:hover{color:var(--fg);border-color:var(--border2)}
dialog[open]{animation:dpop .2s cubic-bezier(.2,.9,.3,1.2)}
@keyframes dpop{from{opacity:0;transform:translateY(12px) scale(.97)}to{opacity:1;transform:none}}
dialog::backdrop{background:rgba(4,7,11,.65);backdrop-filter:blur(3px);animation:dfade .18s ease}
@keyframes dfade{from{opacity:0}to{opacity:1}}
dialog h2{font-size:16px;margin-bottom:4px;letter-spacing:.2px}
dialog .url{color:var(--dim);font-size:12px;font-family:var(--mono);margin-bottom:14px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{color:var(--dim);text-align:left;font-weight:500;padding:7px 8px;border-bottom:1px solid var(--border);font-size:12px}
td{padding:7px 8px;border-bottom:1px solid rgba(148,163,184,.08);font-family:var(--mono);font-variant-numeric:tabular-nums}
td.name{font-family:inherit}
.sk{display:inline-block;vertical-align:middle;max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer}
.sk:hover{color:var(--blue)}
.empty{color:var(--dim);text-align:center;padding:48px 0}
.dlg-acts{margin-top:16px;display:flex;gap:8px;justify-content:flex-end}
.pubbar{
  max-width:1100px;margin:14px auto 0;background:rgba(96,165,250,.08);
  border:1px solid rgba(96,165,250,.28);border-radius:12px;padding:9px 16px;
  font-size:13px;color:var(--fg);backdrop-filter:blur(8px);
}
.pubbar a{color:var(--blue);font-weight:600;text-decoration:none}
.frm label{display:block;font-size:12px;color:var(--dim);margin:12px 0 5px}
.frm input,.frm select{
  width:100%;background:rgba(148,163,184,.06);border:1px solid var(--border2);border-radius:10px;
  color:var(--fg);padding:9px 12px;font-size:13px;outline:none;transition:border-color .15s;
}
.frm input:focus,.frm select:focus{border-color:var(--blue);box-shadow:0 0 0 3px rgba(96,165,250,.12)}
.frm .row{display:flex;gap:12px}
.frm .row>div{flex:1}
.frm .chk{display:flex;align-items:center;gap:8px;margin-top:10px;font-size:13px}
.frm .chk input{width:auto;accent-color:var(--green)}
.frm .hint{color:var(--dim);font-size:11px;margin-top:4px}
.frm .ferr{color:var(--red);font-size:12px;margin-top:8px;display:none}
.user-tb td.name{font-family:var(--mono)}
.help-box{font-size:13px;line-height:1.75}
.help-sec{margin:14px 0;padding-bottom:12px;border-bottom:1px solid var(--border)}
.help-sec:last-child{border-bottom:none}
.help-sec p{color:var(--dim);margin:6px 0}
.help-sec code{background:rgba(148,163,184,.09);border:1px solid var(--border);border-radius:5px;
  padding:1px 6px;font-family:var(--mono);font-size:12px;color:var(--amber)}
.help-box pre{background:#0a0e12;border:1px solid var(--border);border-radius:10px;padding:12px;
  font-family:var(--mono);font-size:11px;color:var(--fg);white-space:pre-wrap;word-break:break-all;
  max-height:180px;overflow:auto;margin:8px 0 0}
/* 上游健康芯片 (聚合弹窗) */
.up-wrap{display:flex;flex-wrap:wrap;gap:7px;margin-top:12px}
.up-chip{
  display:inline-flex;align-items:center;gap:5px;font-size:11.5px;font-family:var(--mono);
  color:var(--fg);border:1px solid var(--border);border-radius:99px;padding:3px 11px;
  background:rgba(148,163,184,.05);
}
.up-chip b{font-weight:600}
.up-chip .hm{width:7px;height:7px;border-radius:50%;display:inline-block}
#btn-gw-add{margin-top:10px}
</style>
</head>
<body>
<div class="pubbar" id="pubbar" style="display:none">当前为 3000 端口实例 · 配置了 PUBLIC_URL 时显示前往正式站</div>
<div class="wrap">
  <header>
    <svg class="logo" width="36" height="36" viewBox="0 0 512 512" xmlns="http://www.w3.org/2000/svg">
      <defs><linearGradient id="lgp" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#1E2952"/><stop offset="1" stop-color="#4C6EF5"/>
      </linearGradient></defs>
      <rect width="512" height="512" rx="110" fill="url(#lgp)"/>
      <g stroke="#fff" stroke-width="30" stroke-linecap="round">
        <line x1="120" y1="152" x2="305" y2="256"/><line x1="100" y1="256" x2="305" y2="256"/>
        <line x1="120" y1="360" x2="305" y2="256"/><line x1="305" y1="256" x2="404" y2="196"/>
        <line x1="305" y1="256" x2="404" y2="316"/>
      </g>
      <circle cx="120" cy="152" r="34" fill="#fff"/><circle cx="100" cy="256" r="34" fill="#fff"/>
      <circle cx="120" cy="360" r="34" fill="#fff"/><circle cx="404" cy="196" r="28" fill="#fff"/>
      <circle cx="404" cy="316" r="28" fill="#fff"/>
      <circle cx="305" cy="256" r="86" fill="#fff"/>
      <path d="M299 222 L325 222 L307 252 L327 252 L289 290 L301 262 L281 262 Z" fill="#6D28D9"/>
    </svg>
    <h1>Relay Hub<span class="sub">中转站账号管理</span></h1>
    <span class="sub" id="who" style="margin-left:0"></span>
    <span class="total"><small>合计余额</small>$<span id="total">--</span></span>
    <div class="spacer"></div>
    <button id="btn-add" style="display:none">+ 添加站点</button>
    <button id="btn-users" style="display:none">👥 账号</button>
    <button id="btn-gateway" style="display:none">🔗 聚合 API</button>
    <button id="btn-plaza" style="display:none">🧠 模型广场</button>
    <button id="btn-stats" style="display:none">📊 统计</button>
    <button id="btn-help" title="常见问题">❓ 帮助</button>
    <button id="btn-settings">⚙ 设置</button>
    <button id="btn-redeem">🎁 兑换码</button>
    <button id="btn-all" class="primary">⚡ 一键全部签到</button>
    <button id="btn-refresh">↻ 刷新余额</button>
    <button id="btn-logout" title="退出登录">↪ 退出</button>
  </header>
  <div class="grid" id="grid"><div class="empty">加载中…</div></div>
</div>

<dialog id="dlg">
  <h2 id="dlg-title"></h2>
  <div class="url" id="dlg-url"></div>
  <div class="frm" id="key-form" style="display:none;border-bottom:1px solid var(--border);padding-bottom:10px;margin-bottom:10px">
    <div class="row">
      <div><label>Key 名称</label><input id="kf-name" placeholder="如: 9router主力"></div>
      <div id="kf-group-wrap" style="max-width:170px;display:none"><label>分组 (倍率)</label>
        <select id="kf-group" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:8px;color:var(--fg);padding:8px"></select></div>
      <div style="max-width:150px"><label>额度 ($, 留空=无限)</label><input id="kf-quota" type="number" min="0" step="0.01"></div>
      <div style="max-width:130px"><label>过期 (天, 留空=永久)</label><input id="kf-exp" type="number" min="1"></div>
    </div>
    <div style="margin-top:10px"><button id="btn-kf-create" class="primary" style="width:auto;padding:6px 14px">创建 Key</button></div>
  </div>
  <div style="max-height:400px;overflow:auto">
  <table id="dlg-table"><thead><tr>
    <th>名称</th><th>Key(点击复制)</th><th>状态</th><th>剩余</th><th>操作</th>
  </tr></thead><tbody id="dlg-body"></tbody></table>
  </div>
  <div class="ferr" id="kf-err"></div>
  <div class="dlg-acts">
    <button id="btn-key-add">+ 新建 Key</button>
    <button id="btn-copy-env">复制 9router 配置</button>
    <button id="btn-export-cs">复制 Cherry Studio</button>
    <button onclick="dlg.close()">关闭</button>
  </div>
</dialog>

<div id="toast"></div>

<dialog id="dlg-models">
  <h2 id="models-title">模型价格</h2>
  <div class="url" id="models-url"></div>
  <input id="models-q" placeholder="搜索模型名…" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:8px;color:var(--fg);padding:8px 10px;margin-bottom:10px;outline:none">
  <div style="max-height:420px;overflow:auto">
  <table><thead><tr><th>模型</th><th>计费</th><th>价格</th><th>分组</th></tr></thead><tbody id="models-body"></tbody></table>
  </div>
  <div class="dlg-acts"><button onclick="dlgModels.close()">关闭</button></div>
</dialog>

<dialog id="dlg-redeem">
  <h2>🎁 兑换码</h2>
  <div class="frm">
    <label>兑换码</label>
    <input id="rd-code" placeholder="粘贴 32 位兑换码">
    <label>目标站点</label>
    <select id="rd-site" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:8px;color:var(--fg);padding:8px"></select>
    <div class="ferr" id="rd-err"></div>
  </div>
  <div class="dlg-acts">
    <button id="btn-redeem-go" class="primary">立即兑换</button>
    <button onclick="dlgRedeem.close()">取消</button>
  </div>
</dialog>

<dialog id="dlg-gateway">
  <h2>🔗 我的聚合 API</h2>
  <div class="url">把多个中转站聚合成一个 OpenAI 兼容端点: <b>/v1/chat/completions</b><br>智能调度: 按配置顺序优先, 自动追踪健康度 —— 近期失败的上游降级, 连挂 2 次熔断冷却 (指数升级 5→30 分钟), 恢复后自动复位</div>
  <div class="frm">
    <div class="chk"><input type="checkbox" id="gw-en"><span>启用聚合端点</span></div>
    <label>端点地址 (客户端 Base URL)</label>
    <div style="display:flex;gap:8px">
      <input id="gw-url" readonly style="font-family:var(--mono)">
      <button id="btn-gw-url-copy" style="width:auto;padding:6px 12px">复制</button>
    </div>
    <div class="hint">OpenAI 兼容: Base URL 填上面地址, 模型填 deepseek-v4.1-flash 等 (点「可用模型」查看), 兼容 /v1/chat/completions 与 /v1/models</div>
    <label>聚合 Key (可创建多个, 分给不同客户端用, 随时停用/轮换)</label>
    <table id="gw-keys" style="font-size:12px"><tbody></tbody></table>
    <div style="display:flex;gap:8px;margin-top:6px">
      <input id="gw-kn" placeholder="新 Key 名称, 如: Cherry Studio" style="flex:1">
      <button id="btn-gw-kadd" style="width:auto;padding:6px 14px">+ 新增 Key</button>
    </div>
    <div class="hint">点击 Key 复制; 「重新生成」使旧 Key 立即失效; 停用的 Key 请求会被拒绝</div>
    <label style="margin-top:14px">上游列表 (配置顺序即优先级, 健康的上游优先, 故障自动降级/熔断/恢复)</label>
    <table id="gw-ups" style="font-size:12px"><tbody></tbody></table>
    <button id="btn-gw-add" style="width:auto;padding:6px 12px;margin-top:8px">+ 添加上游</button>
    <div class="hint">选择站点后自动带出该站第一个可用 Key, 也可手动粘贴任意 Key</div>
    <div id="gw-usage" style="margin-top:10px;font-size:12px"></div>
    <div class="ferr" id="gw-err"></div>
  </div>
  <div class="dlg-acts">
    <button id="btn-gw-save" class="primary">保存配置</button>
    <button onclick="dlgGw.close()">取消</button>
  </div>
</dialog>

<dialog id="dlg-stats">
  <h2>📊 网关统计</h2>
  <div class="url">调用记录、可用率与用量趋势 (近 1000 条调用持久化)</div>
  <div id="st-charts"></div>
  <div class="dlg-acts">
    <button id="btn-st-refresh">↻ 刷新</button>
    <button onclick="dlgStats.close()">关闭</button>
  </div>
</dialog>

<dialog id="dlg-plaza">
  <h2>🧠 我的聚合模型广场</h2>
  <div class="url" id="plaza-sub">汇总所有聚合上游可用的模型, 并对比各家价格</div>
  <input id="plaza-q" placeholder="搜索模型名…" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:8px;color:var(--fg);padding:8px 10px;margin-bottom:10px;outline:none">
  <div style="max-height:460px;overflow:auto">
  <table><thead><tr><th style="width:42%">模型</th><th>可用上游 / 价格</th></tr></thead><tbody id="plaza-body"></tbody></table>
  </div>
  <div class="dlg-acts">
    <button id="btn-plaza-refresh">↻ 刷新</button>
    <button onclick="dlgPlaza.close()">关闭</button>
  </div>
</dialog>

<dialog id="dlg-ckres">
  <h2>⚡ 签到结果明细</h2>
  <div class="frm">
    <table id="ck-res" style="font-size:13px;width:100%"><tbody></tbody></table>
  </div>
  <div class="dlg-acts">
    <button onclick="dlgCkRes.close()">关闭</button>
  </div>
</dialog>

<dialog id="dlg-help">
  <h2>❓ 帮助</h2>
  <div class="help-box">
    <div class="help-sec"><b>🔑 站点开了人机验证 (如「星驰」) 登不进？</b>
      <p>这类站点登录时要求 Cloudflare Turnstile 人机验证, 面板自动过不去。解法: 用浏览器登录一次站点, 拿到 <code>access_token</code> 填进站点编辑框的「access_token (免密登录用)」字段, 之后余额/Keys/模型/聚合全部正常, 不再走登录接口。token 过期 (约 7~30 天) 报登录失败时, 重新拿一次即可。</p>
    </div>
    <div class="help-sec"><b>方式一 · Safari 地址栏直接输 JS (推荐先试)</b>
      <p>1. 在 Safari 打开站点并登录 (手动点一下「Verify you are human」)<br>
      2. 点地址栏, 粘贴下面整行并回车 —— <b>注意 iOS Safari 粘贴时会自动吃掉开头的 <code>javascript:</code>, 粘完手动在前面敲上它</b><br>
      3. 整页会变成深色取 Token 面板: 自动显示账号、有效期和完整 token, 点「📋 复制 Token」即可, 「↩ 返回」恢复原页面。<b>省事玩法</b>: 先把这行存成书签, 以后点一下书签就出面板</p>
      <pre id="hp-js1"></pre>
      <div class="dlg-acts"><button id="btn-hp-copy1" class="primary">📋 复制这行 JS</button></div>
    </div>
    <div class="help-sec"><b>方式二 · iOS 快捷指令 (分享菜单一键运行)</b>
      <p>1. 快捷指令 App → 新建 → 添加「<b>在 Safari 网页上运行 JavaScript</b>」动作<br>
      2. 把下面的脚本贴进动作 → 动作后面接一个「<b>拷贝到剪贴板</b>」动作<br>
      3. 命名保存 (如「拿星驰Token」)。用法: Safari 登录站点后 → 分享按钮 → 运行快捷指令 → token 自动进剪贴板</p>
      <pre id="hp-js2"></pre>
      <div class="dlg-acts"><button id="btn-hp-copy2" class="primary">📋 复制脚本</button></div>
    </div>
    <div class="help-sec"><b>💡 通用说明</b>
      <p>两段脚本读的是星驰的存储键 <code>auth_token</code>。以后加的其它 Sub2API 站如果也开了人机验证, 把脚本里的 <code>auth_token</code> 换成对应站的键名即可 (不确定的话问管理员)。面板登录遇 Turnstile 拦截时也会自动试解一次, 非交互式验证码的站可以直接登。</p>
    </div>
  </div>
  <div class="dlg-acts"><button onclick="dlgHelp.close()">关闭</button></div>
</dialog>

<dialog id="dlg-settings">
  <h2>⚙ 设置</h2>
  <div class="frm">
    <label>每日自动签到 (后台任务, 对所有勾选「参与签到」的站执行)</label>
    <div class="chk"><input type="checkbox" id="st-ac-en"><span>启用每日自动签到</span></div>
    <label>每天几点执行 (0-23)</label>
    <input id="st-ac-hour" type="number" min="0" max="23" style="width:120px">
    <div class="hint" id="st-ac-last"></div>
    <div class="ferr" id="st-err"></div>
  </div>
  <div class="dlg-acts">
    <button id="btn-st-save" class="primary">保存设置</button>
    <button onclick="dlgSt.close()">取消</button>
  </div>
</dialog>

<dialog id="dlg-site">
  <h2 id="site-dlg-title">站点配置</h2>
  <div class="frm">
    <div class="row">
      <div><label>站点名称</label><input id="f-name" placeholder="如: 某某中转站"></div>
      <div><label>归属 (留空=所有人可见)</label><input id="f-owner" placeholder="账号名"></div>
    </div>
    <label>站点地址 (首页地址, 不带 /api)</label>
    <div style="display:flex;gap:8px">
      <input id="f-base" placeholder="https://example.com" style="flex:1">
      <button id="btn-detect" style="white-space:nowrap">🔍 自动识别</button>
    </div>
    <div class="hint" id="detect-result" style="display:none"></div>
    <div class="row" id="r-cred">
      <div><label>登录用户名</label><input id="f-user" autocomplete="off"></div>
      <div><label>密码 (编辑时留空=保留原密码)</label><input id="f-pass" type="password" autocomplete="new-password"></div>
    </div>
    <div id="r-token">
      <label>access_token (可选, 免密登录用)</label>
      <input id="f-token" autocomplete="off">
    </div>
    <div class="row" id="r-akey" style="display:none">
      <div style="flex:1"><label>API Key (直连模式, 以 sk- 开头)</label>
        <input id="f-apikey" autocomplete="off" style="width:100%;font-family:var(--mono)" placeholder="sk-..."></div>
    </div>
    <div class="row">
      <div><label>API 前缀 (后台装在子路径时填, 如 /dashboard)</label><input id="f-prefix" placeholder="留空=根路径"></div>
      <div style="max-width:220px"><label>站点类型</label>
        <select id="f-type" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:8px;color:var(--fg);padding:8px">
          <option value="oneapi">one-api / new-api 系</option>
          <option value="sub2api">Sub2API</option>
          <option value="apikey">方式3: 端点 + KEY 直连 (仅查阅/聚合)</option>
        </select></div>
    </div>
    <div class="chk" id="r-ci"><input type="checkbox" id="f-ci" checked><span>参与自动签到</span></div>
    <div class="hint" style="margin-top:8px">填密码或 access_token 任意一个即可; owner 填账号名后仅该账号(和管理员)可见此站。选「端点+KEY 直连」时只填地址和 Key: 无账号不能签到/兑换/建Key, 但能查余额、看模型、做聚合上游</div>
    <div class="ferr" id="f-site-err"></div>
  </div>
  <div class="dlg-acts">
    <button id="btn-site-save" class="primary">保存</button>
    <button onclick="dlgSite.close()">取消</button>
  </div>
</dialog>

<dialog id="dlg-users">
  <h2>账号管理</h2>
  <div id="regs-wrap" style="display:none;margin-bottom:16px">
    <div style="font-size:13px;font-weight:600;margin:6px 0 8px;color:var(--amber)">🪪 待审核注册申请</div>
    <table class="user-tb"><thead><tr>
      <th>账号</th><th>QQ号</th><th>备注</th><th>申请时间</th><th style="width:130px">操作</th>
    </tr></thead><tbody id="regs-body"></tbody></table>
  </div>
  <table class="user-tb"><thead><tr>
    <th>账号</th><th>角色</th><th style="width:120px">操作</th>
  </tr></thead><tbody id="users-body"></tbody></table>
  <div class="dlg-acts" style="justify-content:flex-start">
    <button id="btn-user-add">+ 添加账号</button>
  </div>
  <div class="frm" id="user-form" style="display:none;margin-top:14px;border-top:1px solid var(--border);padding-top:6px">
    <div class="row">
      <div><label>账号名</label><input id="fu-name"></div>
      <div><label>密码 (编辑时留空=保留)</label><input id="fu-pass" type="password" autocomplete="new-password"></div>
      <div style="max-width:130px"><label>角色</label>
        <select id="fu-role" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:8px;color:var(--fg);padding:8px">
          <option value="user">普通用户</option><option value="admin">管理员</option>
        </select></div>
    </div>
    <div class="ferr" id="f-user-err"></div>
    <div style="display:flex;gap:8px;margin-top:12px">
      <button id="btn-user-save" class="primary">保存账号</button>
      <button onclick="userForm.style.display='none'">取消</button>
    </div>
  </div>
</dialog>

<script>
const $=s=>document.querySelector(s);
let ME={user:'',role:'user'};
const isAdmin=()=>ME.role==='admin';
const canEdit=s=>isAdmin()||(s.owner===ME.user);  // admin 全权; 普通用户可管理自己添加的站
// dialog 打开时在浏览器 top layer, 普通元素 (含高 z-index 的 toast) 会被遮罩盖住。
// 对策: toast 容器动态挂载进当前打开的 dialog 内 (跟随 top layer), dialog 关闭时移回 body。
function mountToast(){
  const d=document.querySelector('dialog[open]');
  const t=$('#toast');
  if(d&&t.parentElement!==d)d.appendChild(t);
  else if(!d&&t.parentElement!==document.body)document.body.appendChild(t);
}
document.addEventListener('close',e=>{if(e.target.tagName==='DIALOG')setTimeout(mountToast,0);},true);
function toast(msg,cls=''){mountToast();const t=document.createElement('div');t.className='toast '+cls;
 t.textContent=msg;$('#toast').appendChild(t);setTimeout(()=>t.remove(),3500);}
async function api(path,opts){const r=await fetch(path,opts);
 if(r.status===401){location.href='/login';throw new Error('登录已过期');}
 if(!r.ok)throw new Error('HTTP '+r.status);return r.json();}
// pubbar 由 load() 里根据 public_url 配置渲染

async function load(fresh){
  const d=await api('/api/sites'+(fresh?'?fresh=1':''));
  // 余额趋势 sparkline: 涨绿跌红 (国内习惯)
  window._spark=(pts,w=96,h=26)=>{
    if(!pts||pts.length<2)return'';
    const min=Math.min(...pts),max=Math.max(...pts),rng=(max-min)||1;
    const step=w/(pts.length-1);
    const poly=pts.map((v,i)=>`${(i*step).toFixed(1)},${(h-3-((v-min)/rng)*(h-6)).toFixed(1)}`).join(' ');
    const up=pts[pts.length-1]>=pts[0];
    const col=up?'var(--green, #22c55e)':'var(--red, #ef4444)';
    return `<svg width="${w}" height="${h}" style="vertical-align:middle;opacity:.85"><polyline points="${poly}" fill="none" stroke="${col}" stroke-width="1.6" stroke-linejoin="round"/></svg>`;
  };
  try{const me=await api('/api/me');
    ME=me;
    if(location.port==='3000'&&me.public_url){
      $('#pubbar').innerHTML=`当前为本地实例 · <a href="${me.public_url}" target="_blank">前往正式站 ↗</a>`;
      $('#pubbar').style.display='block';
    }
    $('#who').textContent = me.user + (me.role==='admin'?' (管理员)':'');
    $('#btn-add').style.display = '';
    $('#btn-users').style.display = me.role==='admin'?'':'none';
    $('#btn-gateway').style.display = '';
    $('#btn-plaza').style.display = '';
    $('#btn-stats').style.display = '';
    if(me.role==='admin'&&me.pending>0)
      $('#btn-users').innerHTML=`👥 账号 <span style="color:var(--amber);font-weight:700">(${me.pending})</span>`;
  }catch(e){}
  const g=$('#grid');g.innerHTML='';
  let total=0;
  if(!d.sites.length){g.innerHTML='<div class="empty">还没有站点, 点「+ 添加站点」直接加</div>';}
  for(const s of d.sites){
    const c=document.createElement('div');c.className='card';
    if(s.balance && s.balance.ok){
      total+=s.balance.balance_usd;
      const dl=s.delta_24h;
      const dlHtml=dl==null?'':`<span style="color:${dl>=0?'var(--green)':'var(--red)'};font-size:12px;font-family:var(--mono)"> ${dl>=0?'▲':'▼'}$${Math.abs(dl).toFixed(2)}<small style="color:var(--dim)"> /24h</small></span>`;
      const direct=s.type==='apikey';
      const ownB=(s.owner&&s.owner!==ME.user)?`<span class="chip">👤${s.owner}</span>`:'';
      const badge=direct?'<span class="chip">直连</span>':'';
      const ckBtn=direct?'':`<button data-ck="${s.uid}">📅 签到</button>`;
      c.innerHTML=`<div class="name"><span class="dot ok"></span>${s.name}${badge}${ownB}<span style="float:right">${_spark(s.history)}</span></div>
        <div class="bal">$${s.balance.balance_usd.toFixed(2)}<small> / 已用 $${s.balance.used_usd.toFixed(2)}</small>${dlHtml}</div>
        <div class="used">账号: ${s.user||'-'}</div>
        <div class="acts">
          ${ckBtn}
          <button data-tk="${s.uid}" data-nm="${(s.name||'').replace(/"/g,'&quot;')}">🔑 Keys</button>
          <button data-mo="${s.uid}" data-mon="${s.name}">🧠 模型</button>
          ${canEdit(s)?`<button data-ed="${s.uid}">✎ 编辑</button>`:''}
        </div>`;
    }else{
      const cf=(s.balance&&s.balance.cf);
      const direct=s.type==='apikey';
      const ownB=(s.owner&&s.owner!==ME.user)?`<span class="chip">👤${s.owner}</span>`:'';
      const badge=direct?'<span class="chip">直连</span>':'';
      const ckBtn=direct?'':`<button data-ck="${s.uid}">📅 签到</button>`;
      const refreshing=s.refreshing&&!s.balance;
      const sleeping=s.sleeping&&!s.refreshing;
      const stateTxt=refreshing
        ?'<div class="err" style="color:var(--blue)">⏳ 后台刷新中… 数据马上就好</div>'
        :sleeping
        ?`<div class="err" style="color:var(--amber)">💤 连接异常·休眠中 (已失败 ${s.fail_n||5} 次, 每 30 分钟自动重试; 点「重试连接」立即唤醒)<br>${(s.balance&&s.balance.error)||''}</div>`
        :`<div class="err">${(s.balance&&s.balance.error)||'未加载'}</div>`;
      c.innerHTML=`<div class="name"><span class="dot ${refreshing?'':'err'}" style="${refreshing?'background:var(--blue);animation:pulse 1.2s ease infinite':''}"></span>${s.name}${badge}${ownB}${sleeping?'<span class="chip" style="color:var(--amber)">💤 休眠</span>':''}</div>
        ${stateTxt}
        <div class="acts">${ckBtn}
        ${refreshing?'':`<button data-ck2="${s.uid}">↻ 重试连接</button>`}
        ${cf?`<button data-cf="${s.uid}" style="color:var(--amber)">🛡 过盾</button>`:''}
        ${isAdmin()?`<button data-ed="${s.uid}">✎ 编辑</button>`:canEdit(s)?`<button data-ed="${s.uid}">✎ 编辑</button>`:''}
        ${canEdit(s)?`<button data-del="${s.uid}" style="color:var(--red)">🗑</button>`:''}</div>`;
    }
    g.appendChild(c);
  }
  $('#total').textContent=total.toFixed(2);
  // 后台还在刷新的站点: 静默重拉 (走缓存, 数据就位后自动停); 间隔 3s->15s 退避, 省流量
  clearTimeout(window._pollT);
  if(d.pending&&d.pending.length){
    window._pollN=(window._pollN||0)+1;
    if(window._pollN<20)window._pollT=setTimeout(()=>load(),[3000,5000,8000,12000,15000][Math.min(window._pollN-1,4)]);
  }else{window._pollN=0;}
  g.querySelectorAll('[data-ck]').forEach(b=>b.onclick=()=>doCheckin(b.dataset.ck,b));
  g.querySelectorAll('[data-ck2]').forEach(b=>b.onclick=async()=>{
    b.disabled=true;b.textContent='…';
    try{
      const r=await api('/api/retry',{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({name:b.dataset.ck2})});
      toast(r.message,r.ok?'':'bad');
      await load(true);
    }catch(e){toast(e.message,'bad');}
    b.disabled=false;b.textContent='↻ 重试连接';
  });
  g.querySelectorAll('[data-tk]').forEach(b=>b.onclick=()=>showKeys(b.dataset.tk,b.dataset.nm));
  g.querySelectorAll('[data-mo]').forEach(b=>b.onclick=()=>showModels(b.dataset.mo, b.dataset.mon));
  g.querySelectorAll('[data-cf]').forEach(b=>b.onclick=async()=>{
    b.disabled=true;b.textContent='过盾中…';
    try{
      const r=await api('/api/bypass-cf',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({name:b.dataset.cf})});
      toast(r.message+(r.balance&&r.balance.ok?` · 余额 $${r.balance.balance_usd}`:''),r.ok?'':'bad');
      await load(true);
    }catch(e){toast(e.message,'bad');}
  });
  g.querySelectorAll('[data-ed]').forEach(b=>b.onclick=()=>showSiteForm(b.dataset.ed));
  g.querySelectorAll('[data-del]').forEach(b=>b.onclick=()=>delSite(b.dataset.del));
}

async function doCheckin(name,btn){
  btn.disabled=true;btn.textContent='…';
  try{
    const r=await api('/api/checkin',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({name})});
    toast(`${name}: ${r.message}`, r.ok?'':'warn');
    if(r.ok){toast('刷新余额…','');await load(true);}
  }catch(e){toast(name+': '+e.message,'bad');}
  btn.disabled=false;btn.textContent='📅 签到';
}

$('#btn-all').onclick=async e=>{
  e.target.disabled=true;e.target.textContent='签到中…';
  try{
    const r=await api('/api/checkin',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({name:null})});
    toast(`全部完成: 成功 ${r.ok_count}, 已签 ${r.already_count}, 失败 ${r.fail_count}`,r.fail_count?'warn':'');
    showCkRes(r);
    await load(true);
  }catch(err){toast(err.message,'bad');}
  e.target.disabled=false;e.target.textContent='⚡ 一键全部签到';
};

// ---- 签到结果明细弹窗 ----
const dlgCkRes=$('#dlg-ckres');
function showCkRes(r){
  const tb=$('#ck-res tbody');tb.innerHTML='';
  (r.results||[]).forEach(x=>{
    const tr=document.createElement('tr');
    const icon=x.already?'💤':(x.ok?'✅':'❌');
    const detail=(x.detail||'').replace(/^[^:]{1,30}:\s*/,'');
    tr.innerHTML=`<td style="padding:5px 8px">${icon}</td>
      <td style="padding:5px 8px;white-space:nowrap">${x.name}</td>
      <td style="padding:5px 8px">${detail}</td>`;
    tb.appendChild(tr);
  });
  dlgCkRes.showModal();
}
$('#btn-refresh').onclick=async e=>{e.target.textContent='刷新中…';await load(true);e.target.textContent='↻ 刷新余额';};

let curSite=null,curKeys=[];
const dlg=$('#dlg');
async function showKeys(name,nm){
  curSite=name;
  const d=await api('/api/tokens?name='+encodeURIComponent(name));
  curKeys=d.keys;
  $('#dlg-title').textContent=(nm||name)+' · '+d.keys.length+' 个 Key';
  $('#dlg-url').textContent=d.base_url;
  // 分组下拉 (Sub2API 站才显示)
  const gsel=$('#kf-group'), gwrap=$('#kf-group-wrap');
  gsel.innerHTML='';
  (d.groups||[]).forEach(g=>{
    const o=document.createElement('option');
    o.value=g.id;
    o.textContent=g.name+(g.rate&&g.rate!==1?` (x${g.rate})`:'');
    gsel.appendChild(o);
  });
  gwrap.style.display=(d.groups&&d.groups.length)?'block':'none';
  const b=$('#dlg-body');b.innerHTML='';
  if(!d.keys.length){b.innerHTML='<tr><td colspan="5" class="empty">还没有 Key, 点「+ 新建 Key」创建</td></tr>';}
  for(const k of d.keys){
    const tr=document.createElement('tr');
    tr.innerHTML=`<td class="name">${k.name||'-'}</td>
      <td><span class="sk" title="点击复制">${k.sk}</span></td>
      <td>${k.status}</td><td>${k.remain_usd==null?'无限':'$'+k.remain_usd}</td>
      <td style="white-space:nowrap">
        <button data-tt="${k.id}" data-en="${k.status==='启用'?0:1}" style="padding:2px 8px">${k.status==='启用'?'停用':'启用'}</button>
        <button data-td="${k.id}" style="padding:2px 8px;color:var(--red)">删</button>
        <button data-te="${k.id}" style="padding:2px 8px;color:var(--blue)">⚡测试</button>
      </td>`;
    b.appendChild(tr);
  }
  b.querySelectorAll('[data-tt]').forEach(x=>x.onclick=()=>tokenMgmt('toggle',{id:+x.dataset.tt,enable:x.dataset.en==='1'},x));
  b.querySelectorAll('[data-td]').forEach(x=>x.onclick=()=>{
    if(confirm('确定删除这个 Key?'))tokenMgmt('delete',{id:+x.dataset.td},x);});
  b.querySelectorAll('[data-te]').forEach(x=>x.onclick=async()=>{
    const k=curKeys.find(k=>k.id===+x.dataset.te);x.disabled=true;x.textContent='…';
    const r=await api('/api/test-key',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({site:curSite,sk:k.sk})});
    toast(r.ok?`测试通过 ${r.latency}s · 模型 ${r.model}`+((r.models_count)?` · ${r.models_count} 个模型`:''):`测试失败: ${r.message}`,r.ok?'':'bad');
    x.disabled=false;x.textContent='⚡测试';});
  b.querySelectorAll('.sk').forEach(sp=>sp.onclick=()=>{navigator.clipboard.writeText(sp.textContent);toast('已复制');});
  dlg.showModal();
}
async function tokenMgmt(action,extra,btn){
  if(btn){btn.disabled=true;}
  try{
    const r=await api('/api/token-mgmt',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action,site:curSite,...extra})});
    toast(r.message,r.ok?'':'bad');
    if(r.ok){dlg.close();showKeys(curSite);}
  }catch(e){toast(e.message,'bad');}
  if(btn)btn.disabled=false;
}
$('#btn-key-add').onclick=()=>{const f=$('#key-form');f.style.display=f.style.display==='none'?'block':'none';};
$('#btn-kf-create').onclick=async()=>{
  const btn=$('#btn-kf-create');btn.disabled=true;$('#kf-err').style.display='none';
  try{
    const r=await api('/api/token-mgmt',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'create',site:curSite,name:$('#kf-name').value||'未命名',
        group_id:$('#kf-group').value?parseInt($('#kf-group').value):null,
        remain_usd:$('#kf-quota').value?parseFloat($('#kf-quota').value):null,
        expire_days:$('#kf-exp').value?parseInt($('#kf-exp').value):null})});
    if(!r.ok){const e=$('#kf-err');e.textContent=r.message;e.style.display='block';}
    else{toast('Key 已创建');$('#kf-name').value='';$('#kf-quota').value='';$('#kf-exp').value='';
      $('#key-form').style.display='none';dlg.close();showKeys(curSite);}
  }catch(e){toast(e.message,'bad');}
  btn.disabled=false;
};
$('#btn-export-cs').onclick=()=>{
  fetch(`/api/export?name=${encodeURIComponent(curSite)}&fmt=cherry-studio`).then(r=>r.text())
    .then(t=>{navigator.clipboard.writeText(t);toast('Cherry Studio 配置已复制');});
};

// ---- 模型价格 ----
const dlgModels=$('#dlg-models');
let modelCache=[];
async function showModels(name, disp){
  $('#models-title').textContent='模型价格 · '+(disp||name);
  $('#models-url').textContent='';
  $('#models-body').innerHTML='<tr><td colspan="4" class="empty">加载中…</td></tr>';
  dlgModels.showModal();
  $('#models-q').value='';   // showModal 后再清一次: 防浏览器自动填充
  try{
    const d=await api('/api/pricing?name='+encodeURIComponent(name));
    if(!d.ok){$('#models-body').innerHTML=`<tr><td colspan="4" class="empty">${d.error}</td></tr>`;return;}
    modelCache=d.models;
    $('#models-url').textContent=d.models.length+' 个模型';
    renderModels('');
  }catch(e){$('#models-body').innerHTML=`<tr><td colspan="4" class="empty">${e.message}</td></tr>`;}
}
function renderModels(q){
  q=(q||'').toLowerCase();
  const rows=modelCache.filter(m=>!q||(m.model||'').toLowerCase().includes(q));
  const b=$('#models-body');
  if(!rows.length){b.innerHTML='<tr><td colspan="4" class="empty">没匹配的模型</td></tr>';return;}
  b.innerHTML='';
  for(const m of rows.slice(0,200)){
    const tr=document.createElement('tr');
    tr.innerHTML=`<td class="name">${m.model}</td><td>${m.type}</td>
      <td style="color:var(--green)">${m.price==null?'-':`$${m.price} <small style="color:var(--dim)">${m.unit}</small>`}</td><td>${m.groups||'-'}</td>`;
    b.appendChild(tr);
  }
}
$('#models-q').oninput=e=>renderModels(e.target.value);

// ---- 兑换码 ----
const dlgRedeem=$('#dlg-redeem');
let siteNames=[];
async function showRedeem(){
  const d=await api('/api/sites');
  siteNames=d.sites.map(s=>s.name);
  const sel=$('#rd-site');sel.innerHTML='';
  siteNames.forEach(n=>{const o=document.createElement('option');o.textContent=n;sel.appendChild(o);});
  $('#rd-err').style.display='none';$('#rd-code').value='';
  dlgRedeem.showModal();
}
$('#btn-redeem-go').onclick=async()=>{
  const btn=$('#btn-redeem-go');btn.disabled=true;$('#rd-err').style.display='none';
  try{
    const r=await api('/api/redeem',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({site:$('#rd-site').value,code:$('#rd-code').value.trim()})});
    if(r.ok){toast(r.message);dlgRedeem.close();await load(true);}
    else{const e=$('#rd-err');e.textContent=r.message;e.style.display='block';}
  }catch(e){toast(e.message,'bad');}
  btn.disabled=false;
};

// ---- 聚合 API ----
const dlgGw=$('#dlg-gateway');
let gwSites=[];
function gwRow(up={}){
  const tb=$('#gw-ups tbody');const tr=document.createElement('tr');
  tr.innerHTML=`<td style="width:36%">
    <select class="gu-site" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:6px;color:var(--fg);padding:5px"></select></td>
    <td><input class="gu-key" placeholder="sk-..." style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:6px;color:var(--fg);padding:5px;font-family:var(--mono)"></td>
    <td style="width:36px;text-align:center"><input type="checkbox" class="gu-en" checked title="启用"></td>
    <td style="width:96px;text-align:center">
    <button class="gu-up" title="上移 (优先级更高)" style="width:auto;padding:2px 6px">▲</button>
    <button class="gu-down" title="下移" style="width:auto;padding:2px 6px">▼</button>
    <button class="gu-test" title="测试连通性" style="width:auto;padding:2px 8px">⚡</button>
    <button class="gu-del" style="color:var(--red);padding:2px 8px">🗑</button></td>`;
  const sel=tr.querySelector('.gu-site');
  const opt0=document.createElement('option');opt0.value='';opt0.textContent='— 选站点 —';sel.appendChild(opt0);
  gwSites.forEach(s=>{const o=document.createElement('option');o.value=s.name;o.textContent=s.name;sel.appendChild(o);});
  // 上游名不在站点列表 (如自定义/带倍率备注的名字) 时, 补一个选项保证正常显示且不丢数据
  if(up.name && !gwSites.some(s=>s.name===up.name)){
    const o=document.createElement('option');o.value=up.name;o.textContent=up.name+' (自定义)';sel.appendChild(o);
  }
  tr.dataset.base = up.base_url || (gwSites.find(s=>s.name===up.name)||{}).base_url || '';
  tr.dataset.name = up.name || '';
  if(up.name)sel.value=up.name;
  tr.querySelector('.gu-key').value=up.api_key||'';
  tr.querySelector('.gu-en').checked=up.enabled!==false;
  tr.querySelector('.gu-del').onclick=()=>tr.remove();
  tr.querySelector('.gu-up').onclick=()=>{const p=tr.previousElementSibling;if(p)p.before(tr);};
  tr.querySelector('.gu-down').onclick=()=>{const n=tr.nextElementSibling;if(n)n.after(tr);};
  tr.querySelector('.gu-test').onclick=async()=>{
    const b=tr.querySelector('.gu-test');
    const key=tr.querySelector('.gu-key').value.trim(), base=tr.dataset.base;
    if(!key||!base){toast('先选站点或填好地址和 Key','warn');return;}
    b.disabled=true;b.textContent='…';
    try{
      const r=await api('/api/gateway',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({action:'test',base_url:base,api_key:key})});
      toast(r.message||r.error||'失败', r.ok?'':'bad');
    }catch(e){toast(e.message,'bad');}
    b.disabled=false;b.textContent='⚡';
  };
  sel.onchange=async()=>{
    const site=gwSites.find(s=>s.name===sel.value);
    if(site){tr.dataset.base=site.base_url;tr.dataset.name=sel.value;}
    const kn=tr.querySelector('.gu-key');
    if(!site||kn.value.trim())return;
    try{const d=await api('/api/tokens?name='+encodeURIComponent(sel.value));
      const ks=d.keys||[];
      const k=ks.find(t=>t.status==='启用')||ks[0];
      if(k&&k.sk)kn.value=k.sk; else toast('该站还没有可用 Key, 请手动粘贴','warn');
    }catch(e){}
  };
  tb.appendChild(tr);
  if(up.name&&!(up.api_key||'').trim()&&gwSites.some(s=>s.name===up.name))sel.onchange();
  return tr;
}
async function showGateway(){
  try{
    const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    // 只拉轻量的 /api/gateway (配置+统计+站点列表), 不碰 /api/sites 才能秒开
    const dg=await api('/api/gateway');
    gwSites=(dg.sites||[]).map(s=>({name:s.name,base_url:s.base_url}));
    $('#gw-err').style.display='none';
    $('#gw-en').checked=!!(dg.gateway&&dg.gateway.enabled);
    $('#gw-url').value=location.origin+'/v1';
    $('#gw-kn').value='';
    // 聚合 Key 列表: 名称 / Key(点击复制) / 状态 / 操作
    const kb=$('#gw-keys tbody');kb.innerHTML='';
    const keys=(dg.gateway&&dg.gateway.keys)||[];
    if(!keys.length&&(dg.gateway&&dg.gateway.key))keys.push({name:'默认',key:dg.gateway.key,enabled:true});
    keys.forEach(k=>{
      const tr=document.createElement('tr');
      const en=k.enabled!==false;
      tr.innerHTML=`<td class="name">${esc(k.name||'未命名')}</td>`+
        `<td><span class="sk gwk" title="点击复制">${esc(k.key)}</span></td>`+
        `<td><span style="color:${en?'var(--green)':'var(--dim)'}">${en?'启用':'停用'}</span></td>`+
        `<td style="white-space:nowrap">`+
        `<button class="gwk-copy" style="padding:3px 9px">复制</button> `+
        `<button class="gwk-regen" style="padding:3px 9px">重新生成</button> `+
        `<button class="gwk-toggle" style="padding:3px 9px">${en?'停用':'启用'}</button> `+
        `<button class="gwk-del" style="padding:3px 9px">删除</button></td>`;
      const doAct=async(action,extra)=>{try{
        const r=await api('/api/gateway',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify(Object.assign({action,key:k.key},extra||{}))});
        if(r.ok){toast(r.message);showGateway();}else toast(r.message||'操作失败','bad');
      }catch(e){toast(e.message,'bad');}};
      tr.querySelector('.gwk').onclick=tr.querySelector('.gwk-copy').onclick=()=>navigator.clipboard.writeText(k.key).then(()=>toast('Key 已复制'));
      tr.querySelector('.gwk-regen').onclick=()=>{if(confirm('重新生成后旧 Key 立即失效, 确定?'))doAct('key_regen');};
      tr.querySelector('.gwk-toggle').onclick=()=>doAct('key_toggle',{enabled:!en});
      tr.querySelector('.gwk-del').onclick=()=>{if(confirm('确定删除该 Key? 使用它的客户端会立即 401'))doAct('key_del');};
      kb.appendChild(tr);
    });
    $('#gw-ups tbody').innerHTML='';
    ((dg.gateway&&dg.gateway.upstreams)||[]).forEach(u=>gwRow(u));
    const u=(dg.usage)||{}, fmt=x=>x&&Object.keys(x).length?`${x.requests||0} 次 / 入 ${x.prompt_tokens||0} tok / 出 ${x.completion_tokens||0} tok`:'暂无';
    // 上游健康芯片: 成功率着色 + EWMA 延迟 + 冷却倒计时 (后端 /api/gateway stats)
    const st=dg.stats||{};
    const chips=((dg.gateway&&dg.gateway.upstreams)||[]).filter(x=>x.enabled!==false).map(x=>{
      const s=st[x.name]||{};
      const n=(s.ok||0)+(s.fail||0);
      const rate=n?Math.round((s.ok||0)*100/n):null;
      const col=s.cooling?'var(--red)':(rate==null?'var(--dim)':rate>=90?'var(--green)':rate>=60?'var(--amber)':'var(--red)');
      const lat=s.lat_ms?` · ${s.lat_ms>=1000?(s.lat_ms/1000).toFixed(1)+'s':Math.round(s.lat_ms)+'ms'}`:'';
      const cool=s.cooling?` · 冷却${Math.ceil((s.cool_left||0)/60)}分`:'';
      return `<span class="up-chip"><span class="hm" style="background:${col};box-shadow:0 0 6px ${col}"></span><b style="color:${col}">${rate==null?'—':rate+'%'}</b>${lat}${cool} · ${x.name}</span>`;
    }).join('');
    const brk=Object.entries(dg.breaker||{});
    const brkHtml=brk.length?`🔴 熔断冷却中: ${brk.map(([k,v])=>`${k} (剩 ${Math.ceil(v/60)} 分钟)`).join(', ')}`:'🟢 所有上游调度正常';
    $('#gw-usage').innerHTML=`📊 今日: ${fmt(u.today)}　|　累计: ${fmt(u.total)}`+
      `<div class="up-wrap">${chips||'<span style="color:var(--dim);font-size:12px">暂无调用数据, 发起一次请求后显示健康度</span>'}</div>`+
      `<div style="margin-top:10px;font-size:12px;color:var(--dim)">${brkHtml} · 调度顺序: 健康 > 近期失败(降级10分钟) > 熔断冷却</div>`;
    dlgGw.showModal();
  }catch(e){toast(e.message,'bad');}
}
$('#btn-gateway').onclick=showGateway;
$('#btn-gw-add').onclick=()=>gwRow({});
$('#btn-gw-url-copy').onclick=()=>{navigator.clipboard.writeText($('#gw-url').value).then(()=>toast('端点已复制'));};
$('#btn-gw-kadd').onclick=async()=>{
  const name=$('#gw-kn').value.trim();
  if(!name){toast('先给新 Key 起个名字','warn');return;}
  try{
    const r=await api('/api/gateway',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'key_add',name})});
    if(r.ok){toast(r.message);showGateway();}else toast(r.message||'创建失败','bad');
  }catch(e){toast(e.message,'bad');}
};
$('#btn-gw-save').onclick=async()=>{
  const err=$('#gw-err');err.style.display='none';
  const ups=[...$('#gw-ups tbody').querySelectorAll('tr')].map(tr=>{
    const name=tr.querySelector('.gu-site').value;
    return {name: name || tr.dataset.name || '',
            base_url: tr.dataset.base || '',
            api_key: tr.querySelector('.gu-key').value.trim(), enabled:tr.querySelector('.gu-en').checked};
  });
  const bad=ups.filter(u=>!u.base_url||!u.api_key);
  if(bad.length){err.textContent='有上游缺站点地址或 Key (站点没选?)';err.style.display='block';return;}
  try{
    const r=await api('/api/gateway',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'save',enabled:$('#gw-en').checked,upstreams:ups})});
    if(r.ok){toast(r.message);dlgGw.close();}
  }catch(e){toast(e.message,'bad');}
};

// ---- 网关统计弹窗: 7天趋势 / 24h分布 / 上游可用率 / 调用记录 (自绘SVG, 无外部依赖) ----
const dlgStats=$('#dlg-stats');
function _barChart(days,W=640,H=170){
  const max=Math.max(...days.map(d=>d.n),1);
  const pad={l:34,r:8,t:14,b:26},iw=W-pad.l-pad.r,ih=H-pad.t-pad.b;
  const bw=Math.min(56,iw/days.length*0.62),gap=iw/days.length;
  let g='';
  for(let i=1;i<=4;i++){const y=pad.t+ih-ih*i/4;
    g+=`<line x1="${pad.l}" y1="${y}" x2="${W-pad.r}" y2="${y}" stroke="var(--border)" stroke-width="1" opacity=".45"/>`;
    g+=`<text x="${pad.l-6}" y="${y+4}" text-anchor="end" font-size="10" fill="var(--dim)">${Math.round(max*i/4)}</text>`;}
  days.forEach((d,i)=>{
    const x=pad.l+gap*i+(gap-bw)/2;
    const hOk=d.n?ih*d.ok/max:0,hAll=d.n?ih*d.n/max:0;
    g+=`<rect x="${x}" y="${(pad.t+ih-hAll).toFixed(1)}" width="${bw}" height="${hAll.toFixed(1)}" rx="4" fill="var(--red)" opacity=".85"/>`;
    if(hOk>0)g+=`<rect x="${x}" y="${(pad.t+ih-hOk).toFixed(1)}" width="${bw}" height="${hOk.toFixed(1)}" rx="4" fill="var(--green)" opacity=".9"/>`;
    if(d.n)g+=`<text x="${x+bw/2}" y="${pad.t+ih-hAll-5}" text-anchor="middle" font-size="10" fill="var(--dim)">${d.n}</text>`;
    g+=`<text x="${x+bw/2}" y="${H-8}" text-anchor="middle" font-size="10" fill="var(--dim)">${d.day}</text>`;
  });
  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:10px">${g}</svg>`;
}
function _hourChart(hours,W=640,H=110){
  const max=Math.max(...hours.map(h=>h.n),1),pad={l:8,r:8,t:10,b:20},iw=W-pad.l-pad.r,ih=H-pad.t-pad.b;
  const bw=Math.max(3,iw/24*0.7),gap=iw/24;
  let g='';
  hours.forEach((h,i)=>{
    const x=pad.l+gap*i+(gap-bw)/2,bh=h.n?ih*h.n/max:2;
    g+=`<rect x="${x.toFixed(1)}" y="${(pad.t+ih-bh).toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}" rx="2" fill="${h.n?'var(--blue)':'var(--border)'}" opacity="${h.n?'.9':'.5'}"/>`;
    if(h.h%6===0)g+=`<text x="${x+bw/2}" y="${H-5}" text-anchor="middle" font-size="10" fill="var(--dim)">${h.h}时</text>`;
  });
  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;background:var(--card2);border:1px solid var(--border);border-radius:10px">${g}</svg>`;
}
async function showStats(){
  try{
    const d=await api('/api/gateway/calls');
    const avail=Object.entries(d.availability||{});
    const avRows=avail.length?avail.map(([name,a])=>{
      const col=a.rate==null?'var(--dim)':a.rate>=90?'var(--green)':a.rate>=60?'var(--amber)':'var(--red)';
      const lat=a.lat_ms?(a.lat_ms>=1000?(a.lat_ms/1000).toFixed(1)+'s':a.lat_ms+'ms'):'—';
      return `<tr><td class="name">${name}</td><td style="min-width:180px"><div style="background:var(--bg);border-radius:6px;height:14px;overflow:hidden"><div style="width:${a.rate||0}%;height:100%;background:${col};opacity:.85"></div></div></td><td style="color:${col};font-weight:600">${a.rate==null?'—':a.rate+'%'}</td><td>${lat}</td><td style="color:var(--dim)">${a.ok}✓ / ${a.fail}✗</td></tr>`;
    }).join(''):'<tr><td colspan="5" style="text-align:center;color:var(--dim)">暂无调用</td></tr>';
    const recRows=(d.records||[]).slice(0,25).map(r=>{
      const st=r.st==='ok'?'<span style="color:var(--green)">✓ 成功</span>':r.st==='err'?'<span style="color:var(--amber)">⚠ 业务错误</span>':r.st==='skip'?'<span style="color:var(--dim)">⊘ 无此模型</span>':'<span style="color:var(--red)">✗ 失败</span>';
      const t=new Date((r.ts||0)*1000).toLocaleString('zh-CN',{hour12:false,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'});
      const lat=r.lat?(r.lat>=1000?(r.lat/1000).toFixed(1)+'s':r.lat+'ms'):'—';
      const tok=(r.pt||r.ct)?`${r.pt||0}入/${r.ct||0}出`:'—';
      return `<tr><td>${t}</td><td class="name">${r.model}</td><td>${r.up}</td><td>${r.stream?'流':'非流'}</td><td>${lat}</td><td>${tok}</td><td>${st}</td></tr>`;
    }).join('')||'<tr><td colspan="7" style="text-align:center;color:var(--dim)">还没有调用记录</td></tr>';
    const tokAll=(d.records||[]).reduce((s,r)=>s+(r.pt||0)+(r.ct||0),0);
    $('#st-charts').innerHTML=`
      <div class="help-sec">
        <div style="font-size:13px;font-weight:600;margin-bottom:8px">近 7 天调用 <span style="color:var(--dim);font-weight:400;font-size:12px">(绿=成功, 红=失败, 摘要页样本含 token ${tokAll.toLocaleString()})</span></div>
        ${_barChart(d.days||[])}
      </div>
      <div class="help-sec">
        <div style="font-size:13px;font-weight:600;margin-bottom:8px">近 24 小时分布</div>
        ${_hourChart(d.hours||[])}
      </div>
      <div class="help-sec">
        <div style="font-size:13px;font-weight:600;margin-bottom:8px">上游可用率 (近 7 天)</div>
        <table style="font-size:12px"><thead><tr><th>上游</th><th>可用率</th><th>%</th><th>延迟</th><th>成功/失败</th></tr></thead><tbody>${avRows}</tbody></table>
      </div>
      <div class="help-sec">
        <div style="font-size:13px;font-weight:600;margin-bottom:8px">最近调用 (最新在前, 共 ${d.total||0} 条)</div>
        <div style="max-height:300px;overflow:auto"><table style="font-size:11.5px"><thead><tr><th>时间</th><th>模型</th><th>上游</th><th>模式</th><th>耗时</th><th>Token</th><th>状态</th></tr></thead><tbody>${recRows}</tbody></table></div>
      </div>`;
    dlgStats.showModal();
  }catch(e){toast(e.message,'bad');}
}
$('#btn-stats').onclick=showStats;
$('#btn-st-refresh').onclick=showStats;

// ---- 设置弹窗 (每日自动签到) ----
const dlgSt=$('#dlg-settings');
// ---- 弹窗统一关闭: 右上角✕ + 点遮罩关闭 (手机没有Esc, 有些弹窗底部按钮被截掉) ----
document.querySelectorAll('dialog').forEach(d=>{
  const x=document.createElement('button');
  x.className='dlg-x';x.textContent='✕';x.title='关闭 (Esc)';
  x.onclick=()=>d.close();
  d.prepend(x);
  d.addEventListener('click',e=>{
    const r=d.getBoundingClientRect();
    if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom) d.close();
  });
});
const dlgHelp=$('#dlg-help');
$('#btn-help').onclick=()=>dlgHelp.showModal();
const HP_JS1='javascript:(function(){var t=localStorage.getItem("auth_token");var e=localStorage.getItem("token_expires_at");var un="";try{var u=JSON.parse(localStorage.getItem("auth_user")||"{}");un=u.username||u.email||"";}catch(_){}var exp="未知";if(e){var d=new Date(Number(e)>1e12?Number(e):Number(e)*1000);if(!isNaN(d.getTime()))exp=d.toLocaleString();}var ov=document.createElement("div");ov.style.cssText="position:fixed;top:0;left:0;right:0;bottom:0;z-index:999999;background:linear-gradient(160deg,#0f1419,#151d26);color:#d8e1ea;font-family:ui-monospace,Consolas,monospace;overflow:auto";var inner;if(t){inner=(function(){return "<div style=\\"max-width:520px;margin:9vh auto;padding:28px 24px;background:rgba(23,29,36,.85);border:1px solid #2b3644;border-radius:18px;\\"><div style=\\"font-size:36px\\">⚡</div><h1 style=\\"font-size:22px;margin:6px 0 2px;color:#4a9df0\\">Token 已就绪</h1><p style=\\"color:#8a97a6;font-size:13px;margin:0 0 14px\\">账号: "+(un||"-")+" · 有效期至: "+exp+"</p><textarea id=\\"tk-out\\" readonly style=\\"width:100%;height:120px;background:#171d24;border:1px solid #2b3644;border-radius:10px;color:#d8e1ea;padding:12px;font-size:12px;font-family:inherit;box-sizing:border-box;resize:none\\">"+t+"</textarea><div style=\\"display:flex;gap:10px;margin-top:14px\\"><button id=\\"tk-copy\\" style=\\"flex:1;padding:12px;border:0;border-radius:10px;background:#3fb96f;color:#fff;font-size:15px;font-weight:600\\">📋 复制 Token</button><button id=\\"tk-back\\" style=\\"padding:12px 18px;border:1px solid #2b3644;border-radius:10px;background:transparent;color:#8a97a6;font-size:14px\\">↩ 返回</button></div><p style=\\"color:#8a97a6;font-size:11px;margin-top:16px\\">粘贴到 Relay Hub 站点编辑框的 access_token 字段即可免密登录</p></div>";})();}else{inner="<div style=\\"max-width:520px;margin:22vh auto;padding:28px 24px;text-align:center;background:rgba(23,29,36,.85);border:1px solid #2b3644;border-radius:18px;\\"><div style=\\"font-size:42px\\">🚫</div><h1 style=\\"color:#e5534b;font-size:20px\\">未找到 token</h1><p style=\\"color:#8a97a6;font-size:13px\\">请先在当前站点登录, 再运行本脚本</p><button id=\\"tk-back\\" style=\\"margin-top:16px;padding:10px 20px;border:1px solid #2b3644;border-radius:10px;background:transparent;color:#d8e1ea;font-size:14px\\">↩ 返回</button></div>";}ov.innerHTML=inner;document.body.appendChild(ov);var cb=document.getElementById("tk-copy");if(cb){cb.onclick=function(){var ta=document.getElementById("tk-out");var done=function(){cb.textContent="✅ 已复制";setTimeout(function(){cb.textContent="📋 复制 Token";},2000);};(navigator.clipboard?navigator.clipboard.writeText(ta.value):Promise.reject()).then(done).catch(function(){ta.select();document.execCommand("copy");done();});};}document.getElementById("tk-back").onclick=function(){ov.remove();};})();';
const HP_JS2='var token = localStorage.getItem("auth_token");\nvar exp = "未知";\nvar e = localStorage.getItem("token_expires_at");\nif (e) { var n = Number(e); var d = new Date(n > 1e12 ? n : n * 1000); if (!isNaN(d.getTime())) exp = d.toLocaleString(); }\nvar ov = document.getElementById("__rh_token_overlay");\nif (ov) ov.remove();\nov = document.createElement("div");\nov.id = "__rh_token_overlay";\nov.style.cssText = "position:fixed;top:0;left:0;right:0;bottom:0;z-index:999999;background:linear-gradient(160deg,#0f1419,#151d26);color:#d8e1ea;font-family:ui-monospace,Consolas,monospace;overflow:auto";\nif (token) {\n  ov.innerHTML = "<div style=\\"max-width:520px;margin:9vh auto;padding:28px 24px;background:rgba(23,29,36,.85);border:1px solid #2b3644;border-radius:18px;\\"><div style=\\"font-size:34px;color:#3fb96f\\">✓</div><h1 style=\\"font-size:22px;margin:6px 0 2px;color:#4a9df0\\">Token 已就绪</h1><p style=\\"color:#8a97a6;font-size:13px;margin:0 0 14px\\">有效期至: " + exp + "</p><textarea id=\\"tk-out\\" readonly style=\\"width:100%;height:120px;background:#171d24;border:1px solid #2b3644;border-radius:10px;color:#d8e1ea;padding:12px;font-size:12px;font-family:inherit;box-sizing:border-box;resize:none\\">" + token + "</textarea><div style=\\"display:flex;gap:10px;margin-top:14px\\"><button id=\\"tk-copy\\" style=\\"flex:1;padding:12px;border:0;border-radius:10px;background:#3fb96f;color:#fff;font-size:15px;font-weight:600\\">复制 Token</button><button id=\\"tk-back\\" style=\\"padding:12px 18px;border:1px solid #2b3644;border-radius:10px;background:transparent;color:#8a97a6;font-size:14px\\">关闭</button></div><p style=\\"color:#8a97a6;font-size:11px;margin-top:16px\\">粘贴到 Relay Hub 站点编辑框的 access_token 字段即可免密登录</p></div>";\n  document.body.appendChild(ov);\n  var done = function(){ var cb = document.getElementById("tk-copy"); cb.textContent = "已复制 ✓"; setTimeout(function(){ cb.textContent = "复制 Token"; }, 2000); };\n  document.getElementById("tk-copy").onclick = function(){\n    var ta = document.getElementById("tk-out");\n    if (navigator.clipboard && navigator.clipboard.writeText) { navigator.clipboard.writeText(ta.value).then(done); }\n    else { ta.select(); document.execCommand("copy"); done(); }\n  };\n  document.getElementById("tk-back").onclick = function(){ ov.remove(); };\n} else {\n  ov.innerHTML = "<div style=\\"max-width:520px;margin:22vh auto;padding:28px 24px;text-align:center;background:rgba(23,29,36,.85);border:1px solid #2b3644;border-radius:18px;\\"><div style=\\"font-size:42px;color:#e5534b\\">×</div><h1 style=\\"color:#e5534b;font-size:20px\\">未找到 token</h1><p style=\\"color:#8a97a6;font-size:13px\\">请先在当前站点登录, 再运行本脚本</p><button id=\\"tk-back\\" style=\\"margin-top:16px;padding:10px 20px;border:1px solid #2b3644;border-radius:10px;background:transparent;color:#d8e1ea;font-size:14px\\">关闭</button></div>";\n  document.body.appendChild(ov);\n  document.getElementById("tk-back").onclick = function(){ ov.remove(); };\n}\ncompletion(token ? "Token 已显示在页面, 请切到 Safari 查看/复制" : "未找到 token, 请先登录站点");';
$('#hp-js1').textContent=HP_JS1;
$('#hp-js2').textContent=HP_JS2;
async function hpCopy(txt,btn){
  try{await navigator.clipboard.writeText(txt);toast('已复制到剪贴板');}
  catch(e){
    const ta=document.createElement('textarea');ta.value=txt;document.body.appendChild(ta);
    ta.select();try{document.execCommand('copy');toast('已复制到剪贴板');}catch(e2){prompt('手动全选复制:',txt);}
    ta.remove();
  }
}
$('#btn-hp-copy1').onclick=()=>hpCopy(HP_JS1);
$('#btn-hp-copy2').onclick=()=>hpCopy(HP_JS2);
$('#btn-settings').onclick=async()=>{
  try{
    const d=await api('/api/settings');
    const ac=d.auto_checkin||{};
    $('#st-ac-en').checked=!!ac.enabled;
    $('#st-ac-hour').value=ac.hour!=null?ac.hour:9;
    // 最近一次自动签到结果
    const ck=d.last_checkin||{};
    const last=$('#st-ac-last');
    if(ck.date&&ck.results){
      const t=ck.ts?new Date(ck.ts*1000).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'}):'';
      const n=(ck.results||[]).length, okN=(ck.ok_names||[]).length;
      const fail=(ck.failed_names||[]);
      const rows=(ck.results||[]).map(([nm,ok,msg])=>
        `<div style="font-size:12px;color:${ok?'var(--green)':'var(--red)'}">${ok?'✓':'✗'} ${nm}${ok?'':' — '+(msg||'失败')}</div>`).join('');
      last.innerHTML=`<div style="margin-top:6px">🕐 今天第 ${ck.tries||1} 轮 (${t}): 成功 <b style="color:var(--green)">${okN}</b>/${n}`
        +(fail.length?` · <span style="color:var(--amber)">失败将在 10 分钟后自动重试 (最多 4 轮)</span>`:' · 全部成功')
        +`</div>${rows}`;
    }else{
      last.textContent='今天还没有自动签到记录 (启用后每天到点后台执行)';
    }
    $('#st-err').style.display='none';
    dlgSt.showModal();
  }catch(e){toast(e.message,'bad');}
};
$('#btn-st-save').onclick=async()=>{
  const err=$('#st-err');err.style.display='none';
  const hour=parseInt($('#st-ac-hour').value,10);
  if(isNaN(hour)||hour<0||hour>23){err.textContent='执行时间必须是 0-23 的整数';err.style.display='block';return;}
  try{
    const r=await api('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({auto_checkin:{enabled:$('#st-ac-en').checked,hour}})});
    if(r.ok){toast(r.message+' (明天 '+hour+':00 起生效)');dlgSt.close();}
  }catch(e){toast(e.message,'bad');}
};

// ---- 站点自动识别 ----
$('#btn-detect').onclick=async()=>{
  const btn=$('#btn-detect'),tip=$('#detect-result');
  btn.disabled=true;btn.textContent='识别中…';tip.style.display='none';
  try{
    const d=await api('/api/detect?url='+encodeURIComponent($('#f-base').value.trim()));
    const parts=[];
    if(d.cf_shield)parts.push('⚠️ 该站有 CF 盾, 保存后可能需点「🛡 过盾」');
    if(d.system_name)parts.push('系统: '+d.system_name+(d.version?(' '+d.version):''));
    if(d.api_prefix){parts.push('接口前缀: '+d.api_prefix+' (已填入表单)');$('#f-prefix').value=d.api_prefix;}
    if(d.site_type){$('#f-type').value=d.site_type;ftypeChanged();parts.push('类型: '+(d.site_type==='sub2api'?'Sub2API':(d.site_type==='apikey'?'Key 直连':'one-api 系')));}
    if(d.check_in_paths&&d.check_in_paths.length)parts.push('签到端点: '+d.check_in_paths.join(', '));
    if(d.error)parts.push('识别失败: '+d.error);
    tip.textContent=parts.join('  ·  ')||'未识别到信息';
    tip.style.display='block';
    if(d.check_in_paths&&d.check_in_paths.length)$('#f-base').dataset.checkin=d.check_in_paths.join(',');
  }catch(e){tip.textContent='识别失败: '+e.message;tip.style.display='block';}
  btn.disabled=false;btn.textContent='🔍 自动识别';
};
$('#btn-copy-env').onclick=()=>{
  if(!curKeys.length)return;
  fetch(`/api/export?name=${encodeURIComponent(curSite)}&fmt=9router`).then(r=>r.text())
    .then(t=>{navigator.clipboard.writeText(t);toast('9router 配置已复制');});
};

// ---- 站点配置 CRUD ----
const dlgSite=$('#dlg-site');
let editingSite=null,curUsers=[];
// 直连模式: 只填地址+Key, 隐藏账号密码/token, 签到不可勾
function ftypeChanged(){
  const k=$('#f-type').value==='apikey';
  $('#r-cred').style.display=k?'none':'';
  $('#r-token').style.display=k?'none':'';
  $('#r-akey').style.display=k?'':'none';
  $('#r-ci').style.display=k?'none':'';
  if(k)$('#f-ci').checked=false;
}
$('#f-type').onchange=ftypeChanged;
function showSiteForm(uid){
  editingSite=uid||null;
  $('#site-dlg-title').textContent=uid?'编辑站点':'添加站点';
  $('#f-site-err').style.display='none';
  if(uid){
    fetch('/api/config/site?get='+encodeURIComponent(uid)).then(r=>r.json())
      .then(d=>{const s=d.site||{};
        $('#f-name').value=s.name||'';$('#f-owner').value=s.owner||'';
        $('#f-base').value=s.base_url||'';$('#f-user').value=s.username||'';
        $('#f-pass').value='';$('#f-token').value='';$('#f-ci').checked=s.check_in!==false;
        $('#f-prefix').value=s.api_prefix||'';
        $('#f-type').value=s.type||'oneapi';
        $('#f-apikey').value='';
        $('#f-apikey').placeholder=s.api_key_hint?('已保存 '+s.api_key_hint+' (留空保留)'):'sk-...';
        $('#f-name').dataset.uid=s.uid||'';
        ftypeChanged();});
  }else{
    $('#f-name').value='';$('#f-owner').value='';$('#f-base').value='';
    $('#f-user').value='';$('#f-pass').value='';$('#f-token').value='';$('#f-ci').checked=true;
    $('#f-prefix').value='';$('#f-type').value='oneapi';delete $('#f-base').dataset.checkin;
    $('#f-apikey').value='';$('#f-apikey').placeholder='sk-...';
    delete $('#f-name').dataset.uid;
    ftypeChanged();
  }
  dlgSite.showModal();
}
async function saveSite(){
  const body={action:'save',site:{
    uid:$('#f-name').dataset.uid||'',
    name:$('#f-name').value,owner:$('#f-owner').value,base_url:$('#f-base').value,
    username:$('#f-user').value,password:$('#f-pass').value,
    access_token:$('#f-token').value,api_key:$('#f-apikey').value.trim(),
    check_in:$('#f-type').value==='apikey'?false:$('#f-ci').checked,
    api_prefix:$('#f-prefix').value.trim(),type:$('#f-type').value}};
  if($('#f-base').dataset.checkin)body.site.check_in_paths=$('#f-base').dataset.checkin.split(',');
  try{
    const r=await api('/api/config/site',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(!r.ok){const e=$('#f-site-err');e.textContent=r.message;e.style.display='block';return;}
    dlgSite.close();toast(r.message);await load(true);
  }catch(e){toast(e.message,'bad');}
}
async function delSite(uid){
  if(!confirm('确定删除该站点? 配置会从 sites.json 移除'))return;
  try{
    const r=await api('/api/config/site',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'delete',site:{uid}})});
    toast(r.message,r.ok?'':'bad');if(r.ok)await load(true);
  }catch(e){toast(e.message,'bad');}
}

// ---- 账号管理 ----
const dlgUsers=$('#dlg-users'),userForm=$('#user-form');
let editingUser=null;
async function showUsers(){
  try{
    const d=await api('/api/config/users');
    curUsers=d.users||[];
    const b=$('#users-body');b.innerHTML='';
    for(const u of curUsers){
      const tr=document.createElement('tr');
      tr.innerHTML=`<td class="name">${u.name}</td><td>${u.role==='admin'?'管理员':'普通用户'}</td>
        <td><button data-ue="${u.name}" style="padding:3px 10px">编辑</button>
        <button data-ud="${u.name}" style="padding:3px 10px;color:var(--red)">删除</button></td>`;
      b.appendChild(tr);
    }
    b.querySelectorAll('[data-ue]').forEach(x=>x.onclick=()=>showUserForm(x.dataset.ue));
    b.querySelectorAll('[data-ud]').forEach(x=>x.onclick=()=>delUser(x.dataset.ud));
    userForm.style.display='none';
    dlgUsers.showModal();
    // 待审核注册申请
    const rw=$('#regs-wrap'),rb=$('#regs-body');
    try{
      const rd=await api('/api/registrations');
      const regs=rd.registrations||[];
      rw.style.display=regs.length?'':'none';
      rb.innerHTML='';
      for(const r of regs){
        const tr=document.createElement('tr');
        const t=r.ts?new Date(r.ts*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}):'-';
        tr.innerHTML=`<td class="name">${r.name}</td>
          <td><span class="sk" data-qq="${r.qq||''}" title="点击复制 QQ号">${r.qq||'-'}</span></td>
          <td style="font-family:inherit;color:var(--dim);max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${(r.note||'').replace(/"/g,'&quot;')}">${r.note||'-'}</td>
          <td style="color:var(--dim)">${t}</td>
          <td><button data-ra="${r.name}" style="padding:3px 10px;color:var(--green)">✓ 通过</button>
          <button data-rj="${r.name}" style="padding:3px 10px;color:var(--red)">✕ 拒绝</button></td>`;
        rb.appendChild(tr);
      }
      rb.querySelectorAll('[data-ra]').forEach(x=>x.onclick=()=>judgeReg(x.dataset.ra,'approve'));
      rb.querySelectorAll('[data-rj]').forEach(x=>x.onclick=()=>judgeReg(x.dataset.rj,'reject'));
      rb.querySelectorAll('[data-qq]').forEach(x=>x.onclick=()=>{
        if(x.dataset.qq)navigator.clipboard.writeText(x.dataset.qq).then(()=>toast('QQ号已复制: '+x.dataset.qq));});
    }catch(e){rw.style.display='none';}
  }catch(e){toast(e.message,'bad');}
}
async function judgeReg(name,action){
  if(action==='approve'&&!confirm(`通过「${name}」的注册申请? 通过后即可用申请时填的密码登录`))return;
  try{
    const r=await api('/api/registrations',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify({action,name})});
    toast(r.message,r.ok?'':'bad');
    if(r.ok)await showUsers();
  }catch(e){toast(e.message,'bad');}
}

// ---- 我的聚合模型广场 ----
const dlgPlaza=$('#dlg-plaza');
let plazaData=[],plazaUps=0;
async function showPlaza(){
  dlgPlaza.showModal();
  $('#plaza-q').value='';           // 打开即清空: 防浏览器自动填充把聚合 Key 粘进搜索框
  $('#plaza-body').innerHTML='<tr><td colspan="2" class="empty">加载中… 拉取各上游模型与价格</td></tr>';
  try{
    const d=await api('/api/gateway/models');
    plazaData=d.models||[];
    plazaUps=d.ups||0;
    renderSub(0);
    renderPlaza();
  }catch(e){$('#plaza-body').innerHTML=`<tr><td colspan="2" class="empty">${e.message}</td></tr>`;}
}
function renderSub(n){
  $('#plaza-sub').innerHTML=n>0
    ?`筛选出 <b style="color:var(--blue)">${n}</b> / ${plazaData.length} 个模型 · 来自 ${plazaUps} 个聚合上游`
    :`共 <b style="color:var(--green)">${plazaData.length}</b> 个模型 · 来自 ${plazaUps} 个聚合上游 · 价格为各站 $/1M tokens`;
}
function renderPlaza(){
  const q=($('#plaza-q').value||'').toLowerCase();
  const rows=plazaData.filter(m=>!q||m.model.toLowerCase().includes(q));
  const b=$('#plaza-body');
  renderSub(rows.length);
  b.innerHTML='';
  if(!rows.length){
    b.innerHTML=`<tr><td colspan="2" class="empty">${q
      ?`${plazaData.length} 个模型里没有名字包含「${q}」的<br><button id="plaza-clear" style="margin-top:10px;width:auto;padding:5px 14px">✕ 清空搜索</button>`
      :'聚合端点还没有可用模型 (检查上游配置/启用状态)'}</td></tr>`;
    const cb=$('#plaza-clear');
    if(cb)cb.onclick=()=>{$('#plaza-q').value='';renderPlaza();};
    return;
  }
  for(const m of rows){
    const tr=document.createElement('tr');
    const chips=m.ups.map(u=>{
      let pr='';
      const numP=(typeof u.price==='number');
      if(numP)pr=` · <span style="color:var(--green)">$${u.price}</span>${u.unit&&u.unit!=='$/1M tokens'?` <small style="color:var(--dim)">${u.unit}</small>`:''}`;
      else if(u.price)pr=` · <span style="color:var(--green)">${u.price}</span> <small style="color:var(--dim)">${u.unit||''}</small>`;
      else if(u.type&&u.type!=='API'&&u.type!=='广场')pr=` · <span style="color:var(--dim)">${u.type}</span>`;
      return `<span class="chip" style="margin:1px 4px 1px 0">🔗${u.name}${pr}</span>`;
    }).join('');
    const nub=m.ups.length>1?`<span class="chip" style="color:var(--blue);border-color:rgba(96,165,250,.4)">${m.ups.length} 家</span>`:'';
    const tstate=plazaTest[m.model];
    const tbtn=tstate==='loading'?'<span style="color:var(--blue);font-size:12px">⚡ 测试中…</span>'
      :tstate==='loading2'?'<span style="color:var(--blue);font-size:12px">⚡ 调度重试中…</span>'
      :`<button data-mt="${m.model}" style="padding:2px 9px;font-size:11px;border-radius:7px">⚡ 测试</button>`;
    const tres=tstate&&typeof tstate==='object'
      ?`<div style="font-size:11.5px;margin-top:3px;color:${tstate.ok?'var(--green)':'var(--red)'}">${tstate.ok?'✓ 可用':'✗ '+tstate.msg} <small style="color:var(--dim)">${tstate.lat?` · ${tstate.lat}ms`:''}${tstate.up?' · '+tstate.up:''}</small></div>`:'';
    tr.innerHTML=`<td class="name" style="font-family:var(--mono);font-size:12.5px;word-break:break-all">${m.model} ${nub}${tres}</td>
      <td style="font-family:inherit">${chips}<div style="margin-top:4px">${tbtn}</div></td>`;
    b.appendChild(tr);
  }
  b.querySelectorAll('[data-mt]').forEach(x=>x.onclick=()=>testModel(x.dataset.mt));
}
// 模型一键实测: 走聚合网关完整调度链路 (失败自动降级到下一上游再试一次)
const plazaTest={};
async function testModel(model){
  plazaTest[model]='loading';
  renderPlaza();
  try{
    let r=await api('/api/test-model',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({model})});
    // 首次失败可能是某上游对该模型报错, 调度器已切过一次; 再给一次机会 (熔断/冷却已更新)
    if(!r.ok&&plazaTest[model]==='loading'){
      plazaTest[model]='loading2';
      renderPlaza();
      r=await api('/api/test-model',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({model})});
    }
    plazaTest[model]={ok:!!r.ok,msg:r.message||'',lat:r.lat_ms||0,up:r.upstream||''};
  }catch(e){plazaTest[model]={ok:false,msg:e.message,lat:0,up:''};}
  renderPlaza();
}
function showUserForm(name){
  editingUser=name||null;
  $('#f-user-err').style.display='none';
  userForm.style.display='block';
  $('#fu-name').value=name||'';$('#fu-name').disabled=!!name;
  $('#fu-pass').value='';$('#fu-role').value='user';
  if(name){const u=curUsers.find(u=>u.name===name);if(u)$('#fu-role').value=u.role;}
}
async function saveUser(){
  const body={action:'save',user:{name:$('#fu-name').value.trim(),
    password:$('#fu-pass').value,role:$('#fu-role').value}};
  try{
    const r=await api('/api/config/user',{method:'POST',
      headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(!r.ok){const e=$('#f-user-err');e.textContent=r.message;e.style.display='block';return;}
    toast(r.message);await showUsers();
  }catch(e){toast(e.message,'bad');}
}
async function delUser(name){
  if(!confirm('确定删除账号「'+name+'」?'))return;
  try{
    const r=await api('/api/config/user',{method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({action:'delete',user:{name}})});
    toast(r.message,r.ok?'':'bad');if(r.ok)await showUsers();
  }catch(e){toast(e.message,'bad');}
}

$('#btn-add').onclick=()=>showSiteForm(null);
$('#btn-redeem').onclick=showRedeem;
$('#btn-site-save').onclick=saveSite;
$('#btn-users').onclick=showUsers;
$('#btn-user-add').onclick=()=>showUserForm(null);
$('#btn-user-save').onclick=saveUser;
$('#btn-plaza').onclick=showPlaza;
$('#btn-plaza-refresh').onclick=showPlaza;
$('#plaza-q').oninput=renderPlaza;
$('#btn-logout').onclick=()=>fetch('/logout',{method:'POST'}).then(()=>location.href='/');

load();
</script>
</body>
</html>"""


def cmd_serve(host="127.0.0.1", port=18080, auth=None):
    import base64 as _b64
    import secrets as _secrets
    try:
        from flask import Flask, Response, jsonify, request
    except ImportError:
        sys.exit("[x] 需要 Flask: pip3 install flask")

    # ---- 多账号认证: sites.json 的 users 数组优先, 否则回落 --auth ----
    import base64 as _b64
    import secrets as _secrets
    try:
        from flask import Flask, Response, g, jsonify, request, stream_with_context
    except ImportError:
        sys.exit("[x] 需要 Flask: pip3 install flask")

    _users = {}                    # name -> {"password":..,"role":..}
    with open(CONFIG_FILE, encoding="utf-8") as _f:
        _cfg_top = json.load(_f)
    for u in _cfg_top.get("users") or []:
        _users[u["name"]] = {"password": u.get("password", ""),
                             "role": u.get("role", "user")}
    generated = False
    if not _users:
        if not auth:
            auth = os.environ.get("RELAY_HUB_AUTH")
        if not auth or ":" not in auth:
            auth = f"admin:{_secrets.token_urlsafe(9)}"
            generated = True
        _n, _p = auth.split(":", 1)
        _users[_n] = {"password": _p, "role": "admin"}

    app = Flask("relay_hub")

    @app.after_request
    def _no_cache(resp):
        # 前端持续迭代, 禁止浏览器缓存页面/接口 (余额历史由服务端自己管)
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        # 会话自动续期: 已登录用户的每个响应都刷新 cookie 有效期, 活跃即永续
        tok = getattr(g, "_renew", None)
        if tok:
            _set_session_cookie(resp, tok)
        return resp
    _sites = load_sites()          # 进程内复用登录 session
    _cache = {}                    # name -> balance 结果
    _cache_ts = {}                 # name -> 上次刷新时间戳 (余额缓存 TTL 用)
    _fail_n = {}                   # uid -> 连续余额失败次数 (>=5 进入休眠节流)

    def _visible(s, uname):
        """站点可见性: admin 全可见; owner 缺省=公共; owner 指定则仅本人+admin。"""
        if _users.get(uname, {}).get("role") == "admin":
            return True
        owner = s.cfg.get("owner")
        return not owner or owner == uname

    def _my_sites():
        return [s for s in _sites if _visible(s, g.user)]

    # ---- 会话认证: HMAC 签名 cookie, secret 持久化 (重启不掉登录态) ----
    import hashlib as _hashlib
    import hmac as _hmac
    import time as _time
    _secret_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secret.key")
    try:
        with open(_secret_file, "rb") as f:
            _secret = f.read().strip()
        if len(_secret) < 32:
            raise ValueError
    except (OSError, ValueError):
        _secret = _secrets.token_hex(32).encode()
        with open(_secret_file, "wb") as f:
            f.write(_secret)
        try:
            os.chmod(_secret_file, 0o600)
        except OSError:
            pass

    def _token_for(uname: str) -> str:
        sig = _hmac.new(_secret, uname.encode(), _hashlib.sha256).hexdigest()[:24]
        return f"{uname}.{sig}"

    _COOKIE_AGE = 30 * 86400     # 30 天

    def _set_session_cookie(resp, tok):
        """统一写会话 cookie: HTTPS 访问(经 CF 隧道)自动加 Secure, 绕开 Safari ITP 对非安全 cookie 的短寿命限制。"""
        secure = request.headers.get("X-Forwarded-Proto", "").lower() == "https" \
                 or request.headers.get("CF-Visitor", "").find('"https"') > -1
        resp.set_cookie("rh_session", tok, max_age=_COOKIE_AGE,
                        httponly=True, samesite="Lax", path="/", secure=secure)
        return resp

    def _check_user(uname: str, pwd: str) -> bool:
        u = _users.get(uname)
        return bool(u) and pwd == u["password"]

    @app.before_request
    def _session_auth():
        if request.path.startswith("/v1/") and request.method == "POST":
            # 请求体诊断: 大 body 上传慢是 CF 524 / 请求中断的主要嫌疑
            try:
                cl = int(request.headers.get("Content-Length") or 0)
            except ValueError:
                cl = -1
            if cl > 100000:
                _gw_log(f"REQ-BODY {request.path} 大请求 {cl/1024:.0f}KB (上传慢会导致 CF 524)")
        if request.path in ("/login", "/logout"):
            return None
        if request.path == "/":
            return None  # 公开首页: 营销落地页
        if request.path == "/favicon.ico":
            return None  # 图标
        if request.path == "/api/register":
            return None  # 内测注册申请: 无需登录
        if request.path == "/api/health":
            return None  # 唤醒入口页探测: 无需登录
        if request.path == "/api/public/stats":
            return None  # 首页公开统计: 无需登录
        if request.path.startswith("/v1/"):
            return None  # 聚合 API 网关: 用自己的 Bearer Key 认证
        tok = request.cookies.get("rh_session", "")
        uname = tok.partition(".")[0]
        if uname and uname in _users and _token_for(uname) == tok:
            g.user = uname
            g._renew = tok     # 自动续期: after_request 里重发 cookie 刷新有效期
            _sync_config()
            return None
        if request.path.startswith("/api/"):
            return jsonify({"error": "unauthorized"}), 401
        return LOGIN_HTML  # 未登录: 页面一律渲染登录页

    _cfg_stat = [0.0, 0]           # (mtime, size) 短路: 文件没变不重复解析

    def _sync_config():
        """每次请求前同步 sites.json: 改配置不用重启面板。凭据变更的站点重建 session。"""
        try:
            stt = os.stat(CONFIG_FILE)
            if (stt.st_mtime, stt.st_size) == tuple(_cfg_stat):
                return                      # 文件未变, 跳过解析 (高频轮询省 IO)
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            return
        _cfg_stat[0], _cfg_stat[1] = stt.st_mtime, stt.st_size
        for u in cfg.get("users") or []:
            _users[u["name"]] = {"password": u.get("password", ""),
                                 "role": u.get("role", "user")}
        # 给无 uid 的存量站补确定性 uid 并写回 (统一 uid 定位)
        need_write = False
        for sc in cfg.get("sites") or []:
            if not sc.get("uid"):
                sc["uid"] = "n:%s:%s" % (sc.get("name") or "", sc.get("owner") or "")
                need_write = True
        if need_write:
            try:
                _cfg_write(cfg)
            except OSError:
                pass
        old = {s.name: s for s in _sites}
        fresh = []
        for sc in cfg.get("sites") or []:
            prev = old.get(sc.get("name"))
            if prev is not None and prev.cfg == sc:
                fresh.append(prev)          # 未变, 保留登录态
            else:
                fresh.append(Site(sc))      # 新增/变更, 重新登录
        _sites[:] = fresh

    @app.get("/api/config/site")
    def api_config_site_get():
        if _users.get(g.user, {}).get("role") != "admin":
            return jsonify({"ok": False, "message": "仅管理员"}), 403
        name = request.args.get("get", "")
        s = pick_site(_my_sites(), name, safe=True)
        # 密码/token/key 不回传明文, 前端留空即保留原值 (Key 只给掩码提示)
        k = (s.cfg.get("api_key") or "") if s else ""
        return jsonify({"site": {"uid": s.uid, "name": s.name, "base_url": s.base,
                                 "username": s.cfg.get("username", ""),
                                 "password": "", "access_token": "",
                                 "api_key": "",
                                 "api_key_hint": (k[:10] + "…") if k else "",
                                 "type": s.site_type,
                                 "check_in": s.cfg.get("check_in", True),
                                 "owner": s.cfg.get("owner", "")} if s else None})

    @app.get("/api/config/users")
    def api_config_users():
        if _users.get(g.user, {}).get("role") != "admin":
            return jsonify({"ok": False, "message": "仅管理员"}), 403
        return jsonify({"users": [{"name": n, "role": u["role"]}
                                  for n, u in _users.items()]})

    # ---- 插件级功能: Key 管理 / 模型价格 / 兑换 / API 测试 / 识别 / 过盾 ----
    @app.post("/api/token-mgmt")
    def api_token_mgmt():
        data = request.get_json(force=True, silent=True) or {}
        s = pick_site(_my_sites(), data.get("site"), safe=True)
        if s is None:
            return jsonify({"ok": False, "message": "站点不存在"}), 404
        if not _ensure_login(s):
            return jsonify({"ok": False, "message": _cache.get(s.uid, {}).get("error", "登录失败")})
        act = data.get("action")
        if act == "create":
            r = s.create_token(data.get("name") or "未命名",
                               data.get("remain_usd"), data.get("expire_days"),
                               group_id=data.get("group_id"))
        elif act == "delete":
            r = s.delete_token(data.get("id"))
        elif act == "toggle":
            r = s.toggle_token(data.get("id"), bool(data.get("enable")))
        else:
            return jsonify({"ok": False, "message": "未知操作"})
        return jsonify(r)

    @app.get("/api/pricing")
    def api_pricing():
        s = pick_site(_my_sites(), request.args.get("name"), safe=True)
        if s is None:
            return jsonify({"ok": False, "message": "站点不存在"}), 404
        if not _ensure_login(s):
            return jsonify({"ok": False, "error": _cache.get(s.uid, {}).get("error", "登录失败")})
        return jsonify(s.pricing())

    @app.post("/api/redeem")
    def api_redeem():
        data = request.get_json(force=True, silent=True) or {}
        s = pick_site(_my_sites(), data.get("site"), safe=True)
        if s is None:
            return jsonify({"ok": False, "message": "站点不存在"}), 404
        code = (data.get("code") or "").strip()
        if not code:
            return jsonify({"ok": False, "message": "兑换码不能为空"})
        if not _ensure_login(s):
            return jsonify({"ok": False, "message": _cache.get(s.uid, {}).get("error", "登录失败")})
        return jsonify(s.redeem(code))

    @app.post("/api/test-key")
    def api_test_key():
        data = request.get_json(force=True, silent=True) or {}
        s = pick_site(_my_sites(), data.get("site"), safe=True)
        if s is None:
            return jsonify({"ok": False, "message": "站点不存在"}), 404
        sk = (data.get("sk") or "").strip()
        if not sk:
            return jsonify({"ok": False, "message": "缺少 API Key"})
        return jsonify(s.test_key(sk))

    @app.get("/api/detect")
    def api_detect():
        url = (request.args.get("url") or "").strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        s = Site({"name": url, "base_url": url})
        return jsonify(s.detect())

    @app.post("/api/bypass-cf")
    def api_bypass_cf():
        data = request.get_json(force=True, silent=True) or {}
        s = pick_site(_my_sites(), data.get("name"), safe=True)
        if s is None:
            return jsonify({"ok": False, "message": "站点不存在"}), 404
        r = s.bypass_cf()
        if r.get("ok"):
            s._panel_logged = False          # 强制重新走一遍登录/余额
            _refresh(s, force=True)
            r["balance"] = _cache.get(s.uid)
        return jsonify(r)

    @app.get("/api/health")
    def api_health():
        """公开健康检查: 给 CF Pages 唤醒页跨域探测面板是否存活。"""
        resp = jsonify({"ok": True, "ts": time.time()})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/api/public/stats")
    def api_public_stats():
        """公开统计: 首页展示用, 只暴露站点数与聚合模型数, 不含任何敏感信息。"""
        try:
            n_sites = len(_sites)     # Site 对象列表, 直接数个数
        except Exception:
            n_sites = 0
        seen = set()
        for c in _models_cache.values():
            for m in c.get("data") or []:
                mid = m.get("id")
                if mid:
                    seen.add(mid)
        n_models = len(seen)
        try:                          # 回落持久值 (刚重启时缓存为空)
            _st_file = os.path.join(os.path.dirname(CONFIG_FILE), ".cache", "pub_stats.json")
            with open(_st_file, encoding="utf-8") as _f:
                n_models = max(n_models, json.load(_f).get("models", 0))
        except (OSError, ValueError):
            pass
        resp = jsonify({"sites": n_sites, "models": n_models, "ts": time.time()})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Cache-Control"] = "public, max-age=120"
        return resp

    @app.get("/api/me")
    def api_me():
        pub = ""
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                pub = (json.load(f).get("public_url") or "").strip()
        except (OSError, ValueError):
            pass
        pending = 0
        if _users.get(g.user, {}).get("role") == "admin":
            try:
                with open(CONFIG_FILE, encoding="utf-8") as f:
                    pending = sum(1 for r in (json.load(f).get("registrations") or [])
                                  if r.get("status") == "pending")
            except (OSError, ValueError):
                pending = 0
        return jsonify({"user": g.user, "role": _users.get(g.user, {}).get("role"),
                        "public_url": pub, "pending": pending})

    def _ensure_login(s):
        if not getattr(s, "_panel_logged", False):
            try:
                s._panel_logged = s.login()
            except requests.RequestException as e:
                _cache[s.uid] = {"ok": False, "error": _friendly_error(e)}
                _cache_ts[s.uid] = time.time()
                return False
        return s._panel_logged

    def _refresh(s, force=False):
        """刷新站点余额。非 force 时复用缓存: 成功 60s, 失败 60s 节流,
        连续失败 >=5 次进入休眠 (30 分钟才自动重试一次, 省流量省请求); force=手动唤醒。"""
        if not force:
            b = _cache.get(s.uid)
            age = time.time() - _cache_ts.get(s.uid, 0)
            if b and b.get("ok"):
                if age < 60:
                    return
            else:
                step = 1800 if _fail_n.get(s.uid, 0) >= 5 else 60
                if age < step:
                    return
        if not _ensure_login(s):
            _cache_ts[s.uid] = time.time()
            return
        try:
            _cache[s.uid] = s.balance()
            _fail_n[s.uid] = 0
        except requests.RequestException as e:
            _fail_n[s.uid] = _fail_n.get(s.uid, 0) + 1
            s._panel_logged = False
            _cache[s.uid] = {"ok": False, "error": _friendly_error(e)}
        _cache_ts[s.uid] = time.time()

    def _friendly_error(e) -> str:
        se = str(e)
        if "NameResolutionError" in se or "Name or service not known" in se:
            return "域名无法解析 (站点地址可能有误或网络不通)"
        if "Max retries exceeded" in se:
            return "连接失败 (站点不可达或网络异常)"
        if "timed out" in se.lower():
            return "连接超时"
        return f"网络错误: {se}"

    # ================= 聚合 API 网关 =================
    # 每个用户一份独立聚合配置: /v1/chat/completions 统一端点, 各自的聚合 Key 认证。
    # 请求按上游配置顺序优先 (第 1 个可用上游优先, 失败自动切下一个), 适合便宜分组优先的用法。
    def _load_gateway_all() -> dict:
        """返回 {uname: gw}, 兼容旧的全局单份格式 (视为 admin 的遗留配置)。"""
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
        gw_root = cfg.get("gateway") or {}
        users = dict(gw_root.get("users") or {})
        if gw_root.get("key") and "users" not in gw_root:
            users["_legacy"] = gw_root
        return users

    def _user_gateway(uname: str) -> dict:
        """取(必要时创建)某用户的聚合配置。"""
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
        gw_root = cfg.setdefault("gateway", {})
        users = gw_root.setdefault("users", {})
        gw = users.get(uname)
        if not isinstance(gw, dict):
            gw = {}
        if not gw.get("key"):
            gw["key"] = "sk-hub-" + _secrets.token_hex(16)
            gw.setdefault("enabled", False)
            gw.setdefault("upstreams", [])
            users[uname] = gw
            try:
                _cfg_write(cfg)
            except OSError:
                pass
        # 多 Key 迁移: 旧单 key 自动进 keys 列表 (值不变, 旧客户端无感)
        if not isinstance(gw.get("keys"), list) or not gw["keys"]:
            gw["keys"] = [{"name": "默认", "key": gw["key"], "created": time.time(), "enabled": True}]
        return gw

    def _gw_keys(gw) -> list:
        """该用户全部有效的聚合 Key (含旧单 key 兼容)。"""
        keys, seen = [], set()
        for k in gw.get("keys") or []:
            kk = (k.get("key") or "").strip()
            if kk and kk not in seen and k.get("enabled", True):
                seen.add(kk)
                keys.append(kk)
        old = (gw.get("key") or "").strip()
        if old and old not in seen:
            keys.append(old)
        return keys

    def _gw_upstreams(gw) -> list:
        ups = []
        for u in gw.get("upstreams") or []:
            if not u.get("enabled", True):
                continue
            base = (u.get("base_url") or "").strip().rstrip("/")
            key = (u.get("api_key") or "").strip()
            if base and key:
                ups.append({"name": u.get("name") or base, "base": base, "key": key})
        return ups

    def _gw_error(code: int, message: str, err_type="relay_hub_error"):
        return jsonify({"error": {"message": message, "type": err_type,
                                  "code": str(code)}}), code

    # ---- 上游健康调度: 健康度追踪 + 摇摆降级 + 指数冷却熔断 ----
    # _gw_stats[(uname, up_name)] = {"ok","fail","lat"(EWMA ms),"last_fail","fails"(连续失败),"cools","cool_until"}
    _gw_stats = {}
    _gw_breaker_lock = threading.Lock()
    _GW_AUTO_NAMES = {"auto", "auto-router", "smart-auto", "auto-1"}   # auto 路由的别名
    _GW_HEDGE_DELAY = 25         # 竞速: 首候选 N 秒无响应就并行加发下一候选 (hedged request)
    _GW_FAILS_TO_COOL = 2
    _GW_COOL_BASE = 300           # 基础冷却 5 分钟
    _GW_COOL_MAX = 1800           # 反复熔断指数升级, 封顶 30 分钟
    # 只支持 /v1/responses (Responses API) 的上游: 检测到后记住, 后续请求自动转格式
    _gw_resp_only = set()
    _GW_SHAKY_SECONDS = 600       # 最近 10 分钟失败过 = 摇摆, 调度时排在健康上游之后

    _gw_log_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".cache", "run", "gateway.log")

    def _gw_log(msg: str):
        """聚合网关请求日志: 定位空响应/上游失败等问题用。"""
        try:
            os.makedirs(os.path.dirname(_gw_log_file), exist_ok=True)
            with open(_gw_log_file, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%m-%d %H:%M:%S')} {msg}\n")
        except OSError:
            pass

    def _gw_cooling(uname: str, up: dict) -> bool:
        with _gw_breaker_lock:
            b = _gw_stats.get((uname, up["name"]))
            return bool(b and b.get("cool_until", 0) > time.time())

    def _gw_shaky(uname: str, up: dict) -> bool:
        with _gw_breaker_lock:
            b = _gw_stats.get((uname, up["name"]))
            return bool(b and b.get("last_fail")
                        and time.time() - b["last_fail"] < _GW_SHAKY_SECONDS)

    def _gw_ewma(b: dict, lat_ms):
        if lat_ms:
            b["lat"] = round(b["lat"] * 0.7 + lat_ms * 0.3, 1) if b.get("lat") else round(lat_ms, 1)

    def _gw_fail(uname: str, up: dict, lat_ms=None):
        with _gw_breaker_lock:
            b = _gw_stats.setdefault((uname, up["name"]),
                                     {"ok": 0, "fail": 0, "lat": 0.0, "last_fail": 0.0,
                                      "fails": 0, "cools": 0, "cool_until": 0})
            b["fail"] += 1
            b["fails"] += 1
            b["last_fail"] = time.time()
            _gw_ewma(b, lat_ms)
            if b["fails"] >= _GW_FAILS_TO_COOL:
                b["cools"] += 1
                cool = min(_GW_COOL_BASE * (2 ** (b["cools"] - 1)), _GW_COOL_MAX)
                b["cool_until"] = time.time() + cool
                b["fails"] = 0
                _gw_log(f"BRK {up['name']} 熔断 {int(cool)}s (第{b['cools']}次)")

    def _gw_ok(uname: str, up: dict, lat_ms=None):
        with _gw_breaker_lock:
            b = _gw_stats.setdefault((uname, up["name"]),
                                     {"ok": 0, "fail": 0, "lat": 0.0, "last_fail": 0.0,
                                      "fails": 0, "cools": 0, "cool_until": 0})
            b["ok"] += 1
            b["fails"] = 0
            b["cools"] = 0
            b["cool_until"] = 0
            b["last_fail"] = 0.0
            _gw_ewma(b, lat_ms)

    # ---- 模型亲和: 记录哪个上游成功服务过哪个模型, 调度时同层优先 ----
    _gw_affinity = {}             # (uname, model, up_name) -> last success ts
    _gw_affinity_lock = threading.Lock()

    def _gw_remember_model(uname: str, model, up_name: str):
        with _gw_affinity_lock:
            _gw_affinity[(uname, model or "", up_name)] = time.time()

    def _gw_served_model(uname: str, model, up: dict) -> bool:
        with _gw_affinity_lock:
            return _gw_affinity.get((uname, model or "", up["name"]), 0) > 0

    # ---- /v1/models 聚合缓存 (5 分钟, 保存配置时失效) ----
    _models_cache = {}            # uname -> {"ts": ts, "data": [...]}
    _MODELS_CACHE_TTL = 300

    # ---- 聚合用量统计: 按 用户/日期/上游 累计请求数与 token ----
    _usage_lock = threading.Lock()
    _usage_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               ".cache", "gateway_usage.json")

    def _gw_usage_read() -> dict:
        try:
            with open(_usage_file, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _gw_record_usage(uname: str, up_name: str, usage):
        """usage 为 OpenAI usage dict (流式传 None, 只计请求数)。"""
        day = time.strftime("%Y-%m-%d")

        def _add(bucket):
            bucket["requests"] = bucket.get("requests", 0) + 1
            if isinstance(usage, dict):
                bucket["prompt_tokens"] = bucket.get("prompt_tokens", 0) + (usage.get("prompt_tokens") or 0)
                bucket["completion_tokens"] = bucket.get("completion_tokens", 0) + (usage.get("completion_tokens") or 0)

        try:
            with _usage_lock:
                d = _gw_usage_read()
                u = d.setdefault(uname, {})
                days = u.setdefault("days", {})
                _add(days.setdefault(day, {}))
                if len(days) > 90:                       # 最多保留 90 天明细
                    for k in sorted(days)[:-90]:
                        days.pop(k)
                _add(u.setdefault("total", {}))
                _add(u.setdefault("by_upstream", {}).setdefault(up_name, {}))
                os.makedirs(os.path.dirname(_usage_file), exist_ok=True)
                with open(_usage_file, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False)
        except OSError:
            pass

    # ---- 调用记录: JSONL 持久化 (供统计图表 / 可用率 / 调用历史) ----
    _calls_lock = threading.Lock()
    _calls_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               ".cache", "gateway_calls.jsonl")
    _CALLS_MAX = 1000

    def _gw_record_call(uname: str, model: str, up_name, lat_ms,
                        status: str, usage=None, stream=False):
        rec = {"ts": int(time.time()), "user": uname, "model": model or "-",
               "up": up_name or "-", "lat": round(lat_ms) if lat_ms else None,
               "st": status, "stream": bool(stream)}
        if isinstance(usage, dict):
            rec["pt"] = usage.get("prompt_tokens") or 0
            rec["ct"] = usage.get("completion_tokens") or 0
        try:
            with _calls_lock:
                os.makedirs(os.path.dirname(_calls_file), exist_ok=True)
                with open(_calls_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            _gw_trim_calls()
        except OSError:
            pass

    def _gw_trim_calls():
        """文件超过 ~512KB 时裁剪到最近 _CALLS_MAX 条, 避免每次追加都重写。"""
        try:
            if os.path.getsize(_calls_file) < 512_000:
                return
            with _calls_lock:
                with open(_calls_file, encoding="utf-8") as f:
                    lines = f.readlines()[-_CALLS_MAX:]
                with open(_calls_file, "w", encoding="utf-8") as f:
                    f.writelines(lines)
        except OSError:
            pass

    def _gw_read_calls() -> list:
        try:
            with open(_calls_file, encoding="utf-8") as f:
                return [json.loads(l) for l in f if l.strip()]
        except (OSError, ValueError):
            return []

    def _gw_auth():
        """Bearer key -> (username, gw) 或 None。支持每用户多个聚合 Key。"""
        auth = (request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if not auth:
            return None
        for uname, gw in _load_gateway_all().items():
            if auth in _gw_keys(gw):
                return uname, gw
        return None

    @app.post("/v1/chat/completions")
    def gw_chat():
        m = _gw_auth()
        if not m:
            auth = (request.headers.get("Authorization") or "")[:20]
            _gw_log(f"REQ 401 无效Key: {auth}... ct={request.headers.get('Content-Type','')}")
            return _gw_error(401, "聚合 API Key 无效")
        uname, gw = m
        if not gw.get("enabled"):
            return _gw_error(503, f"{uname} 的聚合 API 未启用, 请在面板开启")
        body = request.get_json(force=True, silent=True)
        if not isinstance(body, dict):
            ct = request.headers.get("Content-Type", "")
            raw = request.get_data(cache=True, as_text=False) or b""
            _gw_log(f"REQ {uname} 入口400: ct={ct!r} len={len(raw)} head={raw[:200]!r}")
            return _gw_error(400, f"请求体必须是 JSON (收到 ct={ct}, {len(raw)} 字节)")
        # 智能调度: 健康(0) > 摇摆近失败(1) > 熔断冷却(2); 同层内优先「服务过该模型」的上游, 再保持配置顺序
        ups = _gw_upstreams(gw)
        if not ups:
            return _gw_error(503, "聚合 API 没有可用上游, 请在面板配置")
        streaming = bool(body.get("stream"))
        headers = {"Content-Type": "application/json",
                   "User-Agent": UA,   # 裸 python-requests UA 会被上游 WAF 拦 (偶发 502/403)
                   "Accept": "text/event-stream" if streaming else "application/json"}

        # model=auto: (上游, 模型) 候选按价格从低到高尝试, 直到有上游接单
        auto_mode = (body.get("model") in _GW_AUTO_NAMES)   # auto 及其别名: 有些客户端不让用 "auto" 这个名字
        if auto_mode:
            cached = _models_cache.get(uname)
            cached_by_up = {}
            if cached and time.time() - cached["ts"] < _MODELS_CACHE_TTL:
                for mm in cached["data"]:
                    cached_by_up.setdefault(mm.get("owned_by") or "", []).append(mm.get("id"))
            cands = []
            for u in ups:
                ids = cached_by_up.get(u["name"])
                if not ids:
                    try:
                        rr = requests.get(f"{u['base']}/v1/models",
                                          headers={"Authorization": f"Bearer {u['key']}", "User-Agent": UA},
                                          timeout=10)
                        ids = [x.get("id") for x in (rr.json().get("data") or []) if x.get("id")]
                    except (requests.RequestException, ValueError):
                        ids = []
                _mp = re.search(r"\(([\d.]+)\)\s*$", u["name"])   # 上游名里的价格倍率, 如 小破家 DeepSeek(0.04)
                _price = float(_mp.group(1)) if _mp else 1.0
                for mid in ids:
                    cands.append((mid, u, _price))
            cands.sort(key=lambda c: (1 if _gw_cooling(uname, c[1]) else 0, c[2], c[0] or ""))
            if not cands:
                return _gw_error(502, "auto: 没有上游返回了模型列表, 无法自动路由")
            _gw_log(f"REQ {uname} auto 候选: {[(c[0], c[1]['name'], c[2]) for c in cands[:12]]}")
            cands = [(c[0], c[1]) for c in cands[:12]]   # 最多试 12 个 (上游, 模型) 组合, 兜住最坏情况
        else:
            ups.sort(key=lambda u: (
                2 if _gw_cooling(uname, u) else (1 if _gw_shaky(uname, u) else 0),
                0 if _gw_served_model(uname, body.get("model"), u) else 1))
            # 模型感知调度: 上游的已知模型列表不含请求模型 → 直接跳过, 省一轮 404 往返
            _req_m = body.get("model")
            _cached0 = _models_cache.get(uname)
            _known = {}
            if _cached0 and time.time() - _cached0["ts"] < _MODELS_CACHE_TTL:
                for _mm in _cached0["data"]:
                    _known.setdefault(_mm.get("owned_by") or "", set()).add(_mm.get("id"))
            if _req_m and _known:
                _fit = [u for u in ups
                        if (u["name"] not in _known)          # 模型列表没拉到过的照试
                        or (_req_m in _known[u["name"]])
                        or _gw_served_model(uname, _req_m, u)]  # 服务过该模型的不跳过 (列表可能过期)
                if len(_fit) < len(ups):
                    if _fit:
                        _gw_log(f"REQ {uname} 模型感知跳过 {len(ups) - len(_fit)} 个无 "
                                f"{_req_m!r} 的上游: {[u['name'] for u in ups if id(u) not in {id(x) for x in _fit}]}")
                        ups = _fit
                    else:
                        return _gw_error(502, f"没有任何上游支持模型 {_req_m!r} "
                                              f"(上游模型列表缓存每 {_MODELS_CACHE_TTL // 60} 分钟刷新)")
            # 熔断冷却中的上游直接剔除 (而非排到最后), 免得排在后面的慢站白耗一轮超时;
            # 全部都在冷却时保留原列表兜底, 宁可慢也不能直接拒绝
            if len(ups) > 1:
                _hot = [u for u in ups if not _gw_cooling(uname, u)]
                if _hot and len(_hot) < len(ups):
                    _gw_log(f"REQ {uname} 熔断剔除 {len(ups) - len(_hot)} 个冷却中上游: "
                            f"{[u['name'] for u in ups if id(u) not in {id(x) for x in _hot}]}")
                    ups = _hot
            ups.sort(key=lambda u: (
                1 if _gw_shaky(uname, u) else 0,
                0 if _gw_served_model(uname, _req_m, u) else 1))
            cands = [(_req_m, u) for u in ups]

        import queue as _queue
        q = _queue.Queue()
        q = _queue.Queue()
        q2 = _queue.Queue()   # 结果队列: 调度器 -> gen
        _gw_log(f"REQ {uname} model={body.get('model')!r} stream={streaming} "
                f"msg_n={len(body.get('messages') or [])} ups={[u['name'] for u in ups]}")

        def _run():
            """竞速调度器: 单候选尝试包装为线程, HEDGE_DELAY 秒无首响应就并行发起
            下一候选 (hedged request), 谁先接单谁赢, 其余在飞连接直接关闭。"""
            import threading as _th

            _st0 = time.time()
            _flags = {"nomodel": True, "last_err": None}
            _cancel = set()          # 被调度器放弃的候选名 (竞速输家)
            _resps = {}              # 候选名 -> response 对象 (调度器取消时关闭)
            _lock = _th.Lock()

            def _attempt(_mdl, up):
                """单候选完整尝试。返回 None=失败, dict=赢家结果。"""
                _up = up["name"]
                use_resp = (uname, _up) in _gw_resp_only
                url = f"{up['base']}/v1/responses" if use_resp else f"{up['base']}/v1/chat/completions"
                _body = {**body, "model": _mdl} if auto_mode else body
                payload = _chat_to_responses(_body, force_stream=True) if use_resp else _body
                _uph = {**headers, "Authorization": f"Bearer {up['key']}"}
                if use_resp:
                    _uph.update(_codex_fp_headers())   # 过 Codex CLI 客户端白名单门禁
                t0 = time.time()
                try:
                    r = requests.post(url, json=payload, headers=_uph,
                                      stream=True, timeout=(10, 60) if auto_mode else (10, 90))
                except requests.RequestException as e:
                    _gw_fail(uname, up, (time.time() - t0) * 1000)
                    _flags["nomodel"] = False
                    _gw_record_call(uname, _mdl, _up, (time.time() - t0) * 1000, "fail", stream=streaming)
                    _gw_log(f"UP  {_up} 连接异常 ({time.time()-t0:.1f}s): {str(e)[:150]}")
                    _flags["last_err"] = f"{_up}: {str(e)[:120]}"
                    return None
                with _lock:
                    _resps[_up] = r
                    _cancelled = _up in _cancel
                if _cancelled:              # 竞速已出赢家, 本次响应直接丢弃
                    try: r.close()
                    except Exception: pass
                    _gw_log(f"UP  {_up} 竞速淘汰 (响应到达时已有赢家)")
                    return None
                lat_ms = (time.time() - t0) * 1000
                if r.status_code >= 500:
                    _gw_fail(uname, up, lat_ms)
                    _flags["nomodel"] = False
                    _gw_record_call(uname, _mdl, _up, lat_ms, "fail", stream=streaming)
                    _gw_log(f"UP  {_up} HTTP {r.status_code} ({time.time()-t0:.1f}s)")
                    _flags["last_err"] = f"{_up}: HTTP {r.status_code}"
                    r.close()
                    return None
                if r.status_code >= 400:
                    txt = (r.text or "")[:200]
                    low = txt.lower()
                    if "upstream request failed" in txt or "upstream" in low and r.status_code == 400:
                        _gw_fail(uname, up, lat_ms)
                        _flags["nomodel"] = False
                        _gw_record_call(uname, _mdl, _up, lat_ms, "fail", stream=streaming)
                        _gw_log(f"UP  {_up} 上游临时错误 HTTP {r.status_code} ({time.time()-t0:.1f}s), failover: {txt[:100]!r}")
                        _flags["last_err"] = f"{_up}: 上游临时错误 HTTP {r.status_code}"
                        r.close()
                        return None
                    if r.status_code == 429:
                        _gw_fail(uname, up, lat_ms)
                        _flags["nomodel"] = False
                        _gw_record_call(uname, _mdl, _up, lat_ms, "fail", stream=streaming)
                        _gw_log(f"UP  {_up} 429 限流 ({time.time()-t0:.1f}s), failover")
                        _flags["last_err"] = f"{_up}: 429 限流"
                        r.close()
                        return None
                    if r.status_code == 404 or any(k in low for k in (
                            "model not found", "no available channel", "无可用渠道",
                            "模型不存在", "不存在该模型", "invalid model", "unsupported model",
                            "无可用模型", "does not exist", "not configured", "无权限",
                            "权限不足", "当前分组", "不支持", "client_not_allowed",
                            "仅支持最新官方", "仅支持官方", "交互式编程客户端")):
                        _gw_log(f"UP  {_up} 无此模型/无渠道 HTTP {r.status_code} ({time.time()-t0:.1f}s), failover: {txt[:100]!r}")
                        _gw_record_call(uname, _mdl, _up, lat_ms, "skip", stream=streaming)
                        _flags["last_err"] = f"{_up}: 模型不可用 HTTP {r.status_code}"
                        r.close()
                        return None
                    if not use_resp and chat_is_responses_rejected(txt, r.status_code):
                        _gw_resp_only.add((uname, _up))
                        _gw_log(f"UP  {_up} 仅支持 /v1/responses, 自动转 Responses API 重试")
                        r.close()
                        t0 = time.time()
                        try:
                            r = requests.post(f"{up['base']}/v1/responses",
                                              json=_chat_to_responses(_body, force_stream=True),
                                              headers={**headers, "Authorization": f"Bearer {up['key']}",
                                                       **_codex_fp_headers()},
                                              stream=True, timeout=(10, 60) if auto_mode else (10, 90))
                        except requests.RequestException as e:
                            _gw_fail(uname, up, (time.time() - t0) * 1000)
                            _flags["last_err"] = f"{_up}: responses 重试失败 {str(e)[:80]}"
                            return None
                        with _lock:
                            _resps[_up] = r
                            _cancelled = _up in _cancel
                        if _cancelled:
                            try: r.close()
                            except Exception: pass
                            return None
                        lat_ms = (time.time() - t0) * 1000
                        if r.status_code >= 400:
                            _gw_fail(uname, up, lat_ms)
                            _flags["nomodel"] = False
                            _gw_record_call(uname, _mdl, _up, lat_ms, "fail", stream=streaming)
                            _gw_log(f"UP  {_up} responses 重试仍失败 HTTP {r.status_code}")
                            _flags["last_err"] = f"{_up}: responses HTTP {r.status_code}"
                            r.close()
                            return None
                        use_resp = True
                        _gw_log(f"UP  {_up} responses 转格式重试成功 ({time.time()-t0:.1f}s)")
                    else:
                        _gw_log(f"UP  {_up} 业务错误 HTTP {r.status_code}: {txt[:150]!r}")
                        _flags["nomodel"] = False
                        _gw_record_call(uname, _mdl, _up, lat_ms, "err", stream=streaming)
                        return {"kind": "upstream_err", "body": r.content,
                                "ct": r.headers.get("Content-Type", "application/json"), "up": _up}
                _gw_ok(uname, up, lat_ms)
                _gw_remember_model(uname, _mdl, _up)
                if streaming:
                    _gw_log(f"UP  {_up} 200 流式建立 ({time.time()-t0:.1f}s), ct={r.headers.get('Content-Type','')[:40]}{' (responses转格式)' if use_resp else ''}")
                    if use_resp:
                        return {"kind": "stream", "resp": r,
                                "transform": "responses", "model": _mdl,
                                "up": _up, "lat": lat_ms}
                    # 广告探测: 预读前 8KB SSE, 首个 content 是营销文案 (如肖恩AI) 则视为失败 failover
                    _buf = b""
                    _scan = 0
                    try:
                        for _ch in r.iter_content(chunk_size=512):
                            _buf += _ch
                            _scan += len(_ch)
                            if _scan >= 8192:
                                break
                    except Exception:
                        with _lock:
                            _cancelled = _up in _cancel
                        if _cancelled:
                            return None
                        raise
                    _txt = ""
                    for _line in _buf.decode("utf-8", "ignore").splitlines():
                        _line = _line.strip()
                        if not _line.startswith("data:"):
                            continue
                        _pl = _line[5:].strip()
                        if _pl == "[DONE]":
                            break
                        try:
                            _ev = json.loads(_pl)
                        except ValueError:
                            continue
                        _ch0 = (_ev.get("choices") or [{}])[0]
                        _txt += ((_ch0.get("delta") or {}).get("content")) or ""
                    if _txt and _looks_like_ad(_txt):
                        r.close()
                        _gw_fail(uname, up, lat_ms)
                        _flags["nomodel"] = False
                        _gw_record_call(uname, _mdl, _up, lat_ms, "err", stream=True)
                        _gw_log(f"UP  {_up} 200流式但内容是营销广告 ({_txt[:40]!r}...), failover")
                        _flags["last_err"] = f"{_up}: 返回营销广告而非回答"
                        return None
                    if b"[DONE]" in _buf:
                        # 上游响应很短, 预读已把整个流(含[DONE])读完:
                        # 直接把预读内容当完整响应, 不再碰 resp (读了会 StreamConsumedError)
                        return {"kind": "stream", "resp": None, "prefix": _buf,
                                "done": True, "model": _mdl,
                                "up": _up, "lat": lat_ms}
                    return {"kind": "stream", "resp": r, "prefix": _buf,
                            "transform": None, "model": _mdl,
                            "up": _up, "lat": lat_ms}
                _ct = r.headers.get("Content-Type", "")
                if use_resp:
                    # responses-only 上游必须流式: 聚合 SSE 取最终 response 再转 chat JSON
                    _d = _responses_sse_final(r)
                    r.close()
                    if not isinstance(_d, dict):
                        _gw_fail(uname, up, lat_ms)
                        _flags["nomodel"] = False
                        _gw_record_call(uname, _mdl, _up, lat_ms, "fail", stream=False)
                        _gw_log(f"UP  {_up} responses SSE 未取到 completed 事件 ({time.time()-t0:.1f}s)")
                        _flags["last_err"] = f"{_up}: responses 响应异常"
                        return None
                    _d = _responses_to_chat(_d, _mdl)
                    _out_body = json.dumps(_d, ensure_ascii=False).encode("utf-8")
                    _ct = "application/json"
                else:
                    _len = len(r.content or b"")
                    try:
                        _d = r.json()
                    except ValueError:
                        _gw_log(f"UP  {_up} 200 ({time.time()-t0:.1f}s) body={_len}B 非JSON ct={_ct[:40]}")
                        _d = None
                    _out_body = r.content
                _c = ((_d.get("choices") or [{}])[0].get("message") or {}) if isinstance(_d, dict) else {}
                if _c.get("content") and _looks_like_ad(_c["content"]):
                    # 200 但内容是营销广告: 视为失败 failover
                    r.close()
                    _gw_fail(uname, up, lat_ms)
                    _flags["nomodel"] = False
                    _gw_record_call(uname, _mdl, _up, lat_ms, "err", stream=False)
                    _gw_log(f"UP  {_up} 200 但内容是营销广告 ({_c['content'][:40]!r}...), failover")
                    _flags["last_err"] = f"{_up}: 返回营销广告而非回答"
                    return None
                _gw_log(f"UP  {_up} 200 ({time.time()-t0:.1f}s) body={len(_out_body or b'')}B "
                        f"content={(_c.get('content') or '')[:60]!r} "
                        f"reasoning_len={len(_c.get('reasoning_content') or '')} finish={(_d.get('choices') or [{}])[0].get('finish_reason') if isinstance(_d, dict) else '?'}")
                _gw_record_usage(uname, _up,
                                 _d.get("usage") if isinstance(_d, dict) else None)
                _gw_record_call(uname, _mdl, _up, lat_ms, "ok",
                                _d.get("usage") if isinstance(_d, dict) else None,
                                stream=False)
                return {"kind": "ok", "body": _out_body,
                        "ct": _ct if _ct else "application/json", "up": _up}

            def _attempt_wrap(_mdl, up):
                """attempt 包装: 异常兜底 + 被竞速淘汰的不投递。"""
                try:
                    item = _attempt(_mdl, up)
                except Exception as e:
                    import traceback as _tb
                    _gw_log(f"THREAD-EXC {uname}/{up['name']}: {e.__class__.__name__}: {str(e)[:150]} | {_tb.format_exc()[-300:]}")
                    _flags["nomodel"] = False
                    _flags["last_err"] = f"{up['name']}: 内部错误 {str(e)[:100]}"
                    item = None
                if item is None:
                    with _lock:
                        if up["name"] in _cancel:
                            return
                    q.put({"kind": "fail", "up": up["name"]})
                else:
                    q.put(item)

            # ---- 竞速主循环 ----
            _idx = 0
            _inflight = []          # 已发起未决的候选名
            _t_launch = {}
            try:
                while True:
                    while _idx < len(cands):
                        # 无在飞 → 立即发; 最早在飞已等超过 HEDGE_DELAY → 加发一个并行竞速
                        if _inflight and time.time() - min(_t_launch[n] for n in _inflight) < _GW_HEDGE_DELAY:
                            break
                        _mdl2, up2 = cands[_idx]
                        _idx += 1
                        _t_launch[up2["name"]] = time.time()
                        _inflight.append(up2["name"])
                        _gw_log(f"UP  发起 {up2['name']} (竞速#{_idx}/{len(cands)})")
                        _th.Thread(target=_attempt_wrap, args=(_mdl2, up2), daemon=True).start()
                    if not _inflight:
                        break           # 候选耗尽且无人赢
                    try:
                        item = q.get(timeout=0.5)
                    except _queue.Empty:
                        continue
                    if item.get("kind") == "fail":
                        _n = item.get("up")
                        if _n in _inflight:
                            _inflight.remove(_n)
                        _t_launch.pop(_n, None)
                        continue
                    # 赢家 (stream/ok/upstream_err): 关闭其余在飞连接, 剩余候选不再发起
                    _win_up = item.get("up")
                    with _lock:
                        for _n in _inflight:
                            if _n != _win_up:
                                _cancel.add(_n)
                                _r2 = _resps.get(_n)
                                if _r2 is not None:
                                    try: _r2.close()
                                    except Exception: pass
                        _inflight = []
                    _gw_log(f"WIN {uname} {_win_up} 胜出 (耗时{time.time()-_st0:.1f}s, 淘汰 {len(_cancel)} 个在飞)")
                    q2.put(item)
                    return
            except Exception as _de:
                import traceback as _tb
                _gw_log(f"DISPATCH-EXC {uname}: {_de.__class__.__name__}: {str(_de)[:200]} | {_tb.format_exc()[-400:]}")
                last_err = _flags["last_err"]
                _gw_record_call(uname, body.get("model"), None, (time.time() - _st0) * 1000, "fail", stream=streaming)
                q2.put({"kind": "all_failed", "err": f"调度器异常: {str(_de)[:120]}"})
                return
            last_err = _flags["last_err"]
            _gw_log(f"FAIL {uname} 所有上游均失败: {last_err}")
            if _flags["nomodel"]:
                last_err = (f"没有任何上游支持模型 {body.get('model')!r}, 请检查模型名或在聚合配置里接入支持它的上游")
            _gw_record_call(uname, body.get("model"), None, (time.time() - _st0) * 1000, "fail", stream=streaming)
            q2.put({"kind": "all_failed", "err": last_err or "未知错误"})
        
        def gen():
            """立即返回响应头(规避 CF 524), 等上游期间每 10s 发心跳。"""
            threading.Thread(target=_run, daemon=True).start()
            beat = b": keepalive\n\n" if streaming else b" "   # SSE 注释 / JSON 合法空白
            beats = 0
            while True:
                try:
                    item = q2.get(timeout=10)
                except _queue.Empty:
                    beats += 1
                    yield beat
                    continue
                _gw_log(f"OUT {uname} kind={item['kind']} 心跳x{beats}")
                if item["kind"] == "stream":
                    _n = 0
                    _ok = False
                    try:
                        if item.get("done"):
                            # 响应已在探测阶段被完整预读 (短回复), prefix 即全部内容
                            _n = len(item["prefix"])
                            yield item["prefix"]
                        elif item.get("transform") == "responses":
                            # Responses API SSE -> chat.completion.chunk SSE
                            for chunk in _responses_stream_to_chat(item["resp"], item.get("model") or body.get("model")):
                                if chunk:
                                    _n += len(chunk)
                                    yield chunk
                        else:
                            if item.get("prefix"):
                                yield item["prefix"]   # 广告探测阶段预读的字节, 先补回流里
                            for chunk in item["resp"].iter_content(chunk_size=None):
                                if chunk:
                                    _n += len(chunk)
                                    yield chunk
                        _ok = True
                    except Exception as _se:
                        # 上游把流中途掐断: 记 fail 并给客户端补收尾帧, 不然客户端干等到超时
                        _gw_log(f"OUT {uname} 流式中断 ({_n}B 已发): {_se!r}")
                    finally:
                        if item.get("resp") is not None:
                            try:
                                item["resp"].close()
                            except Exception:
                                pass
                    _mdl_s = item.get("model") or body.get("model")
                    _gw_record_call(uname, _mdl_s, item.get("up"), item.get("lat"),
                                    "ok" if _ok else "fail", stream=True)
                    if not _ok:
                        _eb = json.dumps({"error": {"message": "上游流式中断, 请重试",
                                                    "type": "relay_hub_error", "code": "502"}},
                                         ensure_ascii=False).encode()
                        yield b"data: " + _eb + b"\n\ndata: [DONE]\n\n"
                        return
                    _gw_log(f"OUT {uname} 流式转发完成 {_n}B{' (responses已转格式)' if item.get('transform') else ''}")
                    return
                if item["kind"] == "upstream_err":
                    _eb = item["body"] or json.dumps({"error": {"message": "上游返回错误",
                                                                "type": "relay_hub_error"}}).encode()
                    if streaming:   # 流式请求必须用 SSE 帧回错误, 裸 JSON 会让客户端解析器报怪错
                        yield b"data: " + _eb + b"\n\ndata: [DONE]\n\n"
                    else:
                        yield _eb
                    return
                if item["kind"] == "all_failed":
                    _eb = json.dumps({"error": {"message": f"所有上游均失败: {item['err']}",
                                                "type": "relay_hub_error", "code": "502"}},
                                     ensure_ascii=False).encode()
                    if streaming:
                        yield b"data: " + _eb + b"\n\ndata: [DONE]\n\n"
                    else:
                        yield _eb
                    return
                yield item["body"]       # ok
                return

        return Response(stream_with_context(gen()), status=200,
                        content_type="text/event-stream" if streaming else "application/json")

    @app.get("/v1/models")
    def gw_models():
        m = _gw_auth()
        if not m:
            return _gw_error(401, "聚合 API Key 无效")
        uname, gw = m
        if not gw.get("enabled"):
            return _gw_error(503, f"{uname} 的聚合 API 未启用")
        cached = _models_cache.get(uname)
        _auto_entry = {"id": "auto", "object": "model", "owned_by": "auto · 按价格从低到高自动路由"}
        _auto_aliases = [{"id": n, "object": "model", "owned_by": "auto 别名 · 同 auto"} for n in sorted(_GW_AUTO_NAMES - {"auto"})]
        if cached and time.time() - cached["ts"] < _MODELS_CACHE_TTL:
            return jsonify({"object": "list", "data": [_auto_entry] + _auto_aliases + cached["data"]})
        seen, data = set(), []
        for up in _gw_upstreams(gw):
            try:
                r = requests.get(f"{up['base']}/v1/models",
                                 headers={"Authorization": f"Bearer {up['key']}",
                                          "User-Agent": UA}, timeout=15)
                d = r.json()
                for mm in (d.get("data") or []):
                    mid = mm.get("id")
                    if mid and mid not in seen:
                        seen.add(mid)
                        data.append({"id": mid, "object": "model", "owned_by": up["name"]})
            except (requests.RequestException, ValueError):
                continue
        if data:      # 全空时不缓存, 下次再试
            _models_cache[uname] = {"ts": time.time(), "data": data}
            try:      # 首页公开统计: 持久记录最大聚合模型数 (重启不清零)
                _st_file = os.path.join(os.path.dirname(CONFIG_FILE), ".cache", "pub_stats.json")
                _st = {}
                try:
                    with open(_st_file, encoding="utf-8") as _f:
                        _st = json.load(_f)
                except (OSError, ValueError):
                    pass
                if len(data) >= _st.get("models", 0):
                    _st["models"] = len(data)
                    _tmp = _st_file + ".tmp"
                    with open(_tmp, "w", encoding="utf-8") as _f:
                        json.dump(_st, _f)
                    os.replace(_tmp, _st_file)
            except OSError:
                pass
        return jsonify({"object": "list", "data": [_auto_entry] + _auto_aliases + data})

    # ---- 后台预热: 周期刷新聚合模型缓存, 让模型感知调度不依赖「是否有人调过 /v1/models」----
    def _gw_fetch_models_data(gw2) -> list:
        seen2, data2 = set(), []
        for up2 in _gw_upstreams(gw2):
            try:
                r2 = requests.get(f"{up2['base']}/v1/models",
                                  headers={"Authorization": f"Bearer {up2['key']}",
                                           "User-Agent": UA}, timeout=15)
                for mm2 in (r2.json().get("data") or []):
                    mid2 = mm2.get("id")
                    if mid2 and mid2 not in seen2:
                        seen2.add(mid2)
                        data2.append({"id": mid2, "object": "model", "owned_by": up2["name"]})
            except (requests.RequestException, ValueError):
                continue
        return data2

    def _models_warmer():
        while True:
            try:
                for _u2, _g2 in _load_gateway_all().items():
                    if not _g2.get("enabled"):
                        continue
                    _d2 = _gw_fetch_models_data(_g2)
                    if _d2:
                        _models_cache[_u2] = {"ts": time.time(), "data": _d2}
            except Exception:
                pass
            time.sleep(_MODELS_CACHE_TTL)

    threading.Thread(target=_models_warmer, daemon=True, name="gw-models-warmer").start()

    # ---- 我的聚合模型广场: 汇总所有上游的模型 + 各家价格对比 ----
    _plaza_price_cache = {}       # base -> {"ts": ts, "data": {model: info}}
    _PLAZA_PRICE_TTL = 600

    @app.get("/api/gateway/models")
    def api_gw_models():
        gw = _user_gateway(g.user)
        ups = _gw_upstreams(gw)
        my = {s.base.rstrip("/"): s for s in _my_sites()}
        cached = _models_cache.get(g.user)
        cached_valid = cached and time.time() - cached["ts"] < _MODELS_CACHE_TTL

        def price_of(base: str) -> dict:
            """某上游站点的 {model: {price,unit,type}}, 带 TTL 缓存。"""
            key = base.rstrip("/")
            c = _plaza_price_cache.get(key)
            if c and time.time() - c["ts"] < _PLAZA_PRICE_TTL:
                return c["data"]
            data = {}
            s = my.get(key)
            if s is not None and _ensure_login(s):
                try:
                    pr = s.pricing()
                    if pr.get("ok"):
                        data = {m["model"]: {"price": m.get("price"), "unit": m.get("unit"),
                                             "type": m.get("type")}
                                for m in pr.get("models") or [] if m.get("model")}
                except (requests.RequestException, ValueError):
                    pass
            _plaza_price_cache[key] = {"ts": time.time(), "data": data}
            return data

        # 模型列表: 优先复用网关 /v1/models 的 5 分钟缓存, 缺的上游现拉
        models = {}
        cached_by_up = {}
        if cached_valid:
            for mm in cached["data"]:
                cached_by_up.setdefault(mm.get("owned_by") or "", []).append(mm.get("id"))
        name2up = {u["name"]: u for u in ups}

        def ids_for(up) -> list:
            ids = cached_by_up.get(up["name"])
            if ids:
                return ids
            try:
                r = requests.get(f"{up['base']}/v1/models",
                                 headers={"Authorization": f"Bearer {up['key']}",
                                          "User-Agent": UA}, timeout=15)
                return [m.get("id") for m in (r.json().get("data") or []) if m.get("id")]
            except (requests.RequestException, ValueError):
                return []

        if ups:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(8, len(ups) * 2)) as ex:
                ids_list = list(ex.map(ids_for, ups))
                price_list = list(ex.map(lambda u: price_of(u["base"]), ups))
        else:
            ids_list, price_list = [], []
        for up, ids, pm in zip(ups, ids_list, price_list):
            if not ids:
                ids = list(pm.keys())          # 价格广场兜底: 至少把有价格的模型列出来
            for mid in ids:
                e = models.setdefault(mid, {"model": mid, "ups": []})
                if any(x["name"] == up["name"] for x in e["ups"]):
                    continue
                info = pm.get(mid) or {}
                e["ups"].append({"name": up["name"],
                                 "price": info.get("price"), "unit": info.get("unit"),
                                 "type": info.get("type")})
        out = sorted(models.values(), key=lambda x: x["model"].lower())
        try:      # 首页公开统计: 持久记录最大聚合模型数 (重启不清零)
            if len(out) > 0:
                _st_file = os.path.join(os.path.dirname(CONFIG_FILE), ".cache", "pub_stats.json")
                _st = {}
                try:
                    with open(_st_file, encoding="utf-8") as _f:
                        _st = json.load(_f)
                except (OSError, ValueError):
                    pass
                if len(out) >= _st.get("models", 0):
                    _st["models"] = len(out)
                    _tmp = _st_file + ".tmp"
                    with open(_tmp, "w", encoding="utf-8") as _f:
                        json.dump(_st, _f)
                    os.replace(_tmp, _st_file)
        except OSError:
            pass
        return jsonify({"ok": True, "models": out, "total": len(out), "ups": len(ups)})

    @app.post("/api/test-model")
    def api_test_model():
        """模型广场一键实测: 用用户自己的聚合 Key 走一次最小请求 (完整调度链路)。"""
        data = request.get_json(force=True, silent=True) or {}
        model = (data.get("model") or "").strip()
        if not model:
            return jsonify({"ok": False, "message": "缺少模型名"})
        gw = _user_gateway(g.user)
        if not gw.get("enabled"):
            return jsonify({"ok": False, "message": "聚合 API 未启用, 先在「聚合 API」里开启"})
        if not _gw_upstreams(gw):
            return jsonify({"ok": False, "message": "没有可用上游"})
        url = f"http://127.0.0.1:{port}/v1/chat/completions"
        t0 = time.time()
        try:
            r = requests.post(url, headers={"Authorization": f"Bearer {gw['key']}",
                                            "Content-Type": "application/json"},
                              json={"model": model, "stream": False, "max_tokens": 1,
                                    "messages": [{"role": "user", "content": "hi"}]},
                              timeout=90)
            lat = round((time.time() - t0) * 1000)
            try:
                d = r.json()
            except ValueError:
                return jsonify({"ok": False, "message": f"HTTP {r.status_code} (非 JSON 响应)", "lat_ms": lat})
            if r.status_code == 200 and d.get("choices"):
                return jsonify({"ok": True, "message": "模型可用", "lat_ms": lat,
                                "upstream": (d.get("model") or model)})
            err = ((d.get("error") or {}).get("message")
                   if isinstance(d.get("error"), dict) else d.get("error")) or f"HTTP {r.status_code}"
            return jsonify({"ok": False, "message": str(err)[:120], "lat_ms": lat})
        except requests.RequestException as e:
            return jsonify({"ok": False, "message": f"请求失败: {str(e)[:80]}",
                            "lat_ms": round((time.time() - t0) * 1000)})

    # ---- 聚合 API 管理 (每个用户管理自己的一份) ----
    @app.get("/api/gateway")
    def api_gateway_get():
        u = _gw_usage_read().get(g.user) or {}
        today = time.strftime("%Y-%m-%d")
        now = time.time()
        with _gw_breaker_lock:
            stats = {}
            for k, v in _gw_stats.items():
                if k[0] != g.user:
                    continue
                cooling = v.get("cool_until", 0) > now
                n = v.get("ok", 0) + v.get("fail", 0)
                stats[k[1]] = {"ok": v.get("ok", 0), "fail": v.get("fail", 0),
                               "rate": round(v["ok"] * 100 / n) if n else None,
                               "lat_ms": v.get("lat") or None,
                               "cooling": cooling,
                               "cool_left": max(1, int(v["cool_until"] - now)) if cooling else 0}
            cooling = {k: s["cool_left"] for k, s in stats.items() if s["cooling"]}
        return jsonify({"ok": True, "gateway": _user_gateway(g.user),
                        "sites": [{"name": s.name, "base_url": s.base} for s in _my_sites()],
                        "usage": {"today": u.get("days", {}).get(today) or {},
                                  "total": u.get("total") or {},
                                  "by_upstream": u.get("by_upstream") or {}},
                        "breaker": cooling,
                        "stats": stats})

    @app.get("/api/gateway/calls")
    def api_gateway_calls():
        """统计图表数据: 近7天/24h 调用分桶, 各上游可用率(近7天), 最近调用记录。"""
        recs = [r for r in _gw_read_calls() if r.get("user") == g.user]
        now = time.time()
        days, hours, avail = {}, {}, {}
        for i in range(6, -1, -1):
            days[time.strftime("%m-%d", time.localtime(now - i * 86400))] = {"n": 0, "ok": 0}
        for i in range(23, -1, -1):
            hours[int(time.strftime("%H", time.localtime(now - i * 3600)))] = 0
        for r in recs:
            ok = r.get("st") == "ok"
            up = r.get("up") or "-"
            a = avail.setdefault(up, {"ok": 0, "fail": 0, "lat_ms": 0, "lat_n": 0})
            if ok or r.get("st") == "err":   # 业务错误说明上游本身可达, 不算可用率失败
                a["ok"] += 1
            elif r.get("st") == "fail":
                a["fail"] += 1
            if r.get("lat"):
                a["lat_ms"] += r["lat"]
                a["lat_n"] += 1
            dk = time.strftime("%m-%d", time.localtime(r.get("ts") or 0))
            if dk in days:
                days[dk]["n"] += 1
                if ok:
                    days[dk]["ok"] += 1
            hk = int(time.strftime("%H", time.localtime(r.get("ts") or 0)))
            if hk in hours:
                hours[hk] += 1
        for a in avail.values():
            n = a["ok"] + a["fail"]
            a["rate"] = round(a["ok"] * 100 / n) if n else None
            a["lat_ms"] = round(a["lat_ms"] / a["lat_n"]) if a["lat_n"] else None
            a.pop("lat_n", None)
        recs.sort(key=lambda r: r.get("ts") or 0, reverse=True)
        return jsonify({"ok": True,
                        "days": [{"day": k, **v} for k, v in days.items()],
                        "hours": [{"h": k, "n": v} for k, v in sorted(hours.items())],
                        "availability": avail,
                        "records": recs[:60],
                        "total": len(recs)})

    @app.post("/api/gateway")
    def api_gateway_post():
        data = request.get_json(force=True, silent=True) or {}
        action = data.get("action") or "save"
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
        gw = _user_gateway(g.user)
        if action == "regenerate":
            gw["key"] = "sk-hub-" + _secrets.token_hex(16)
            if isinstance(gw.get("keys"), list) and gw["keys"]:
                gw["keys"][0]["key"] = gw["key"]       # keys[0] 与主 key 保持一致
            msg = "聚合 Key 已重新生成"
        elif action == "key_add":
            name = (data.get("name") or "").strip() or "未命名"
            keys = [k for k in (gw.get("keys") or []) if isinstance(k, dict)]
            if len(keys) >= 10:
                return jsonify({"ok": False, "message": "最多 10 个聚合 Key, 先删掉不用的"})
            nk = {"name": name[:30], "key": "sk-hub-" + _secrets.token_hex(16),
                  "created": time.time(), "enabled": True}
            gw["keys"] = keys + [nk]
            msg = f"已新增聚合 Key「{nk['name']}」"
        elif action == "key_del":
            kk = (data.get("key") or "").strip()
            keys = [k for k in (gw.get("keys") or []) if isinstance(k, dict)]
            if kk == gw.get("key") and len(keys) == 1:
                return jsonify({"ok": False, "message": "不能删除唯一的聚合 Key (可用「重新生成」轮换)"})
            gw["keys"] = [k for k in keys if k.get("key") != kk]
            if kk == gw.get("key"):
                gw["key"] = (gw["keys"][0]["key"] if gw["keys"] else "")
            msg = "聚合 Key 已删除"
        elif action == "key_toggle":
            kk = (data.get("key") or "").strip()
            en = bool(data.get("enabled"))
            hit = next((k for k in (gw.get("keys") or []) if k.get("key") == kk), None)
            if not hit:
                return jsonify({"ok": False, "message": "Key 不存在"})
            hit["enabled"] = en
            msg = f"Key「{hit.get('name')}」已{'启用' if en else '停用'}"
        elif action == "key_regen":
            kk = (data.get("key") or "").strip()
            hit = next((k for k in (gw.get("keys") or []) if k.get("key") == kk), None)
            if not hit:
                return jsonify({"ok": False, "message": "Key 不存在"})
            hit["key"] = "sk-hub-" + _secrets.token_hex(16)
            if gw.get("key") == kk:
                gw["key"] = hit["key"]
            msg = f"Key「{hit.get('name')}」已重新生成"
        elif action == "save":
            gw["enabled"] = bool(data.get("enabled"))
            ups = []
            for u in data.get("upstreams") or []:
                base = (u.get("base_url") or "").strip()
                if not base:
                    continue
                ups.append({"name": (u.get("name") or "").strip() or base,
                            "base_url": base,
                            "api_key": (u.get("api_key") or "").strip(),
                            "enabled": bool(u.get("enabled", True))})
            gw["upstreams"] = ups
            msg = f"聚合配置已保存 ({len(ups)} 个上游)"
        elif action == "test":
            base = (data.get("base_url") or "").strip().rstrip("/")
            key = (data.get("api_key") or "").strip()
            if not base or not key:
                return jsonify({"ok": False, "message": "缺少上游地址或 Key"})
            t0 = time.time()
            try:
                r = requests.get(f"{base}/v1/models",
                                 headers={"Authorization": f"Bearer {key}"}, timeout=15)
            except requests.RequestException as e:
                return jsonify({"ok": False, "message": f"❌ 连接失败: {str(e)[:90]}"})
            ms = int((time.time() - t0) * 1000)
            if r.status_code == 200:
                try:
                    n = len(r.json().get("data") or [])
                except ValueError:
                    n = 0
                return jsonify({"ok": True, "message": f"✅ 连通正常 {ms}ms, {n} 个模型"})
            return jsonify({"ok": False,
                            "message": f"⚠️ HTTP {r.status_code} ({ms}ms), Key 可能无效"})
        else:
            return jsonify({"ok": False, "message": "未知操作"})
        _models_cache.pop(g.user, None)      # 配置变更, 模型缓存失效
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg.setdefault("gateway", {}).setdefault("users", {})[g.user] = gw
            _cfg_write(cfg)
        except OSError as e:
            return jsonify({"ok": False, "message": str(e)})
        return jsonify({"ok": True, "message": msg, "gateway": gw})

    # ---- 全局设置: 每日自动签到 (仅管理员可改, 全员可读) ----
    def _load_auto_checkin() -> dict:
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
        ac = cfg.get("auto_checkin") or {}
        try:
            hour = min(23, max(0, int(ac.get("hour", 9) or 9)))
        except (TypeError, ValueError):
            hour = 9
        return {"enabled": bool(ac.get("enabled", True)), "hour": hour}

    @app.get("/api/settings")
    def api_settings_get():
        ck = _bg_load_state().get("checkin") or {}
        return jsonify({"ok": True, "auto_checkin": _load_auto_checkin(),
                        "last_checkin": ck})

    @app.post("/api/settings")
    def api_settings_post():
        if _users.get(g.user, {}).get("role") != "admin":
            return jsonify({"ok": False, "message": "仅管理员可修改设置"}), 403
        data = request.get_json(force=True, silent=True) or {}
        ac = data.get("auto_checkin") or {}
        entry = {"enabled": bool(ac.get("enabled", True)), "hour": 9}
        try:
            entry["hour"] = min(23, max(0, int(ac.get("hour", 9) or 9)))
        except (TypeError, ValueError):
            pass
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
        cfg["auto_checkin"] = entry
        try:
            _cfg_write(cfg)
        except OSError as e:
            return jsonify({"ok": False, "message": str(e)})
        return jsonify({"ok": True, "message": "设置已保存", "auto_checkin": entry})

    @app.get("/")
    def index():
        # 登录态自适应: 已登录用户点「进入面板」直达面板, 未登录才去登录页
        tok = request.cookies.get("rh_session", "")
        uname = tok.partition(".")[0]
        logged = bool(uname) and uname in _users and _token_for(uname) == tok
        url = "/panel" if logged else "/login"
        return HOME_HTML.replace("__PANEL_URL__", url).replace(
            "__NAV_TXT__", "进入面板" if logged else "登录面板")

    @app.get("/favicon.ico")
    def favicon():
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "favicon.ico"), "rb") as f:
                data = f.read()
        except OSError:
            data = b""
        return Response(data, mimetype="image/x-icon", headers={"Cache-Control": "public, max-age=604800"})

    @app.get("/panel")
    def panel():
        return PANEL_HTML

    _login_fail = {}               # ip -> [失败时间戳], 10 分钟窗口限 5 次防爆破

    def _client_ip():
        """公网走 CF 隧道时 remote_addr 都是本机, 取真实来源 IP。"""
        return request.headers.get("CF-Connecting-IP") or request.remote_addr or "?"

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            # 已登录用户访问登录页: 直接进面板, 别再让人输一遍密码
            tok = request.cookies.get("rh_session", "")
            uname = tok.partition(".")[0]
            if uname and uname in _users and _token_for(uname) == tok:
                return Response(status=302, headers={"Location": "/panel"})
            sk = _turnstile_sitekey()
            html = LOGIN_HTML
            if sk:
                html = html.replace("__TS_INIT__", _TS_INIT_TEMPLATE.replace("__TS_SITEKEY__", sk))
            else:
                html = html.replace("__TS_INIT__", "")
            return html
        ip = _client_ip()
        now = time.time()
        if not _turnstile_verify(request.form.get("cf-turnstile-response") or "", ip):
            return LOGIN_HTML.replace("<!--ERR-->", "人机验证未通过, 请重试").replace(
                "__TS_INIT__",
                _TS_INIT_TEMPLATE.replace("__TS_SITEKEY__", _turnstile_sitekey()))
        fails = [t for t in _login_fail.get(ip, []) if now - t < 600]
        if len(fails) >= 5:
            return LOGIN_HTML.replace("<!--ERR-->", "失败次数过多, 请 10 分钟后再试")
        uname = (request.form.get("username") or "").strip()
        pwd = request.form.get("password") or ""
        _time.sleep(0.4)  # 防爆破: 失败延迟
        if _check_user(uname, pwd):
            _login_fail.pop(ip, None)
            resp = Response(status=302)
            resp.headers["Location"] = "/panel"
            _set_session_cookie(resp, _token_for(uname))
            return resp
        fails.append(now)
        _login_fail[ip] = fails[-10:]
        return LOGIN_HTML.replace("<!--ERR-->", "账号或密码错误")

    @app.post("/logout")
    def logout():
        resp = Response(status=302)
        resp.headers["Location"] = "/"
        resp.delete_cookie("rh_session", path="/")
        return resp

    @app.post("/api/config/site")
    def api_config_site():
        # 权限: admin 全权; 普通用户可添加站点 (owner 强制归自己), 可编辑/删除自己的站点
        is_admin = _users.get(g.user, {}).get("role") == "admin"
        data = request.get_json(force=True, silent=True) or {}
        action, site = data.get("action"), data.get("site") or {}
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {"users": [], "sites": []}
        sites = cfg.setdefault("sites", [])
        if action == "save":
            name = (site.get("name") or "").strip()
            base = (site.get("base_url") or "").strip().rstrip("/")
            if not name or not base:
                return jsonify({"ok": False, "message": "站点名和站点地址不能为空"})
            if not base.startswith(("http://", "https://")):
                base = "https://" + base
            entry = {"name": name, "base_url": base,
                     "username": (site.get("username") or "").strip(),
                     "password": site.get("password") or "",
                     "access_token": (site.get("access_token") or "").strip(),
                     "api_key": (site.get("api_key") or "").strip(),
                     "check_in": bool(site.get("check_in", True)),
                     "owner": (site.get("owner") or "").strip(),
                     "api_prefix": (site.get("api_prefix") or "").strip(),
                     "type": (site.get("type") or "oneapi")}
            if entry["type"] == "apikey":
                entry["check_in"] = False     # 直连站永远不签到
            paths = site.get("check_in_paths")
            if paths:
                entry["check_in_paths"] = paths
            # 允许不同用户同名站: uid 精确匹配优先, 否则按 (name, owner) 定位
            owner_eff = g.user if not is_admin else (site.get("owner") or "").strip()
            entry["owner"] = owner_eff
            uid_in = (site.get("uid") or "").strip()
            if not uid_in.startswith("n:"):
                entry["uid"] = uid_in or _secrets.token_hex(4)
            old = None
            if uid_in:
                old = next((i for i, sc in enumerate(sites) if (sc.get("uid") or "") == uid_in), None)
            if old is None:
                old = next((i for i, sc in enumerate(sites)
                            if sc.get("name") == name and (sc.get("owner") or "") == (owner_eff or "")), None)
            if old is None:
                if not (entry["password"] or entry["access_token"] or entry["api_key"]):
                    return jsonify({"ok": False,
                                    "message": "新站点必须填密码、access_token 或 API Key (直连模式)"})
                sites.append(entry)
                msg = "站点已添加"
            else:
                entry["uid"] = sites[old].get("uid") or entry.get("uid", "")
                if not entry["password"] and not entry["access_token"]:
                    entry["password"] = sites[old].get("password", "")
                    entry["access_token"] = sites[old].get("access_token", "")
                if not entry["api_key"]:
                    entry["api_key"] = sites[old].get("api_key", "")
                sites[old] = entry
                msg = "站点已更新"
        elif action == "delete":
            key = (site.get("uid") or "").strip() or (site.get("name") or "").strip()
            target = next((s for s in sites
                           if (s.get("uid") or "") == key or (s.get("name") == key
                           and (is_admin or (s.get("owner") or "") == g.user))), None)
            if not is_admin and (not target or target.get("owner") != g.user):
                return jsonify({"ok": False, "message": "只能删除自己添加的站点"}), 403
            if target:
                sites.remove(target)
            msg = "站点已删除"
        else:
            return jsonify({"ok": False, "message": "未知操作"})
        _cfg_write(cfg)
        _sync_config()
        return jsonify({"ok": True, "message": msg})

    # ---- 内测账号注册申请 (管理员审核) ----
    def _load_regs_full() -> tuple:
        """返回 (cfg, regs); 申请数据存 sites.json 顶层 registrations。"""
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {"users": [], "sites": []}
        return cfg, cfg.setdefault("registrations", [])

    _reg_ip_hits = {}              # ip -> [ts, ...] 注册接口限频 (公网隧道 remote_addr 都是本机, 取 CF 头)

    @app.post("/api/register")
    def api_register():
        """公开接口: 提交内测注册申请, 由管理员审核。"""
        import re as _re
        ip = request.headers.get("CF-Connecting-IP") or request.remote_addr or "?"
        if not _turnstile_verify((request.get_json(force=True, silent=True) or {}).get("turnstile") or "", ip):
            return jsonify({"ok": False, "message": "人机验证未通过, 请刷新页面重试"})
        data = request.get_json(force=True, silent=True) or {}
        now = time.time()
        hits = [t for t in _reg_ip_hits.get(ip, []) if now - t < 600]
        if len(hits) >= 3:
            return jsonify({"ok": False, "message": "提交太频繁了, 请 10 分钟后再试"})
        hits.append(now)
        _reg_ip_hits[ip] = hits[-10:]
        data = request.get_json(force=True, silent=True) or {}
        name = (data.get("name") or "").strip()
        pwd = data.get("password") or ""
        pwd2 = data.get("password2") or ""
        qq = (data.get("qq") or "").strip()
        note = (data.get("note") or "").strip()[:200]
        if not _re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fa5]{2,32}", name or ""):
            return jsonify({"ok": False, "message": "账号名需 2-32 位字母/数字/中文/下划线"})
        if not _re.fullmatch(r"\d{5,12}", qq):
            return jsonify({"ok": False, "message": "QQ号格式不对 (5-12 位数字)"})
        if len(pwd) < 6:
            return jsonify({"ok": False, "message": "密码至少 6 位"})
        if pwd != pwd2:
            return jsonify({"ok": False, "message": "两次输入的密码不一致"})
        cfg, regs = _load_regs_full()
        if any(u.get("name") == name for u in cfg.get("users") or []):
            return jsonify({"ok": False, "message": "该账号名已存在, 请换一个"})
        if any(r.get("name") == name for r in regs if r.get("status") == "pending"):
            return jsonify({"ok": False, "message": "该账号名已有待审核的申请, 请耐心等待"})
        if any(r.get("qq") == qq for r in regs if r.get("status") == "pending"):
            return jsonify({"ok": False, "message": "该 QQ号已有待审核的申请, 请勿重复提交"})
        if sum(1 for r in regs if r.get("status") == "pending") >= 50:
            return jsonify({"ok": False, "message": "申请队列已满, 请稍后再试"})
        regs.append({"name": name, "password": pwd, "qq": qq, "note": note,
                     "ts": time.time(), "status": "pending"})
        cfg["registrations"] = regs
        try:
            _cfg_write(cfg)
        except OSError as e:
            return jsonify({"ok": False, "message": f"保存失败: {e}"})
        return jsonify({"ok": True, "message": "申请已提交, 等待管理员审核"})

    @app.get("/api/registrations")
    def api_regs_get():
        if _users.get(g.user, {}).get("role") != "admin":
            return jsonify({"ok": False, "message": "仅管理员"}), 403
        _, regs = _load_regs_full()
        return jsonify({"ok": True, "registrations": [
            {k: r.get(k) for k in ("name", "qq", "note", "ts", "status")} for r in regs
            if r.get("status") == "pending"]})

    @app.post("/api/registrations")
    def api_regs_post():
        if _users.get(g.user, {}).get("role") != "admin":
            return jsonify({"ok": False, "message": "仅管理员"}), 403
        data = request.get_json(force=True, silent=True) or {}
        action, name = data.get("action"), (data.get("name") or "").strip()
        cfg, regs = _load_regs_full()
        reg = next((r for r in regs if r.get("name") == name), None)
        if not reg:
            return jsonify({"ok": False, "message": "申请不存在或已被处理"})
        if action == "approve":
            if any(u.get("name") == name for u in cfg.get("users") or []):
                return jsonify({"ok": False, "message": "该账号名已存在, 请先删除同名账号或拒绝此申请"})
            cfg.setdefault("users", []).append({
                "name": name, "password": reg.get("password", ""), "role": "user"})
            regs.remove(reg)
            msg = f"已通过「{name}」的注册申请"
        elif action == "reject":
            regs.remove(reg)
            msg = f"已拒绝「{name}」的注册申请"
        else:
            return jsonify({"ok": False, "message": "未知操作"})
        try:
            _cfg_write(cfg)
        except OSError as e:
            return jsonify({"ok": False, "message": f"保存失败: {e}"})
        _sync_config()
        return jsonify({"ok": True, "message": msg})

    @app.post("/api/config/user")
    def api_config_user():
        if _users.get(g.user, {}).get("role") != "admin":
            return jsonify({"ok": False, "message": "仅管理员可修改配置"}), 403
        data = request.get_json(force=True, silent=True) or {}
        action, user = data.get("action"), data.get("user") or {}
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {"users": [], "sites": []}
        users = cfg.setdefault("users", [])
        if action == "save":
            name = (user.get("name") or "").strip()
            if not name:
                return jsonify({"ok": False, "message": "账号名不能为空"})
            entry = {"name": name, "password": user.get("password") or "",
                     "role": "admin" if user.get("role") == "admin" else "user"}
            old = next((i for i, u in enumerate(users) if u.get("name") == name), None)
            if old is None:
                if not entry["password"]:
                    return jsonify({"ok": False, "message": "新账号必须设置密码"})
                users.append(entry)
                msg = "账号已添加"
            else:
                if not entry["password"]:
                    entry["password"] = users[old].get("password", "")
                users[old] = entry
                msg = "账号已更新"
        elif action == "delete":
            name = (user.get("name") or "").strip()
            if name == g.user:
                return jsonify({"ok": False, "message": "不能删除当前登录的账号"})
            if len(users) <= 1:
                return jsonify({"ok": False, "message": "至少保留一个账号"})
            users[:] = [u for u in users if u.get("name") != name]
            msg = "账号已删除"
        else:
            return jsonify({"ok": False, "message": "未知操作"})
        _cfg_write(cfg)
        _sync_config()
        return jsonify({"ok": True, "message": msg})

    _hist_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              ".cache", "balance_history.json")

    def _load_hist() -> dict:
        try:
            with open(_hist_file, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    _refreshing = set()            # uid: 余额后台刷新中 (首页秒开策略)
    _refresh_lock = threading.Lock()
    _hist_last = {}                # uid: 上次写余额快照的时间 (节流 60s)

    def _bg_refresh_site(uid):
        """后台刷新单个站点余额, 完成后清掉刷新中标记。"""
        s = next((x for x in _sites if x.uid == uid), None)
        try:
            if s is not None:
                import random as _random
                # 错峰: 重启后多个账密站同时需要登录时, 随机延迟打散, 不给上游"脚本并发登录"特征
                time.sleep(_random.uniform(0, 2.5))
                _refresh(s, force=True)
        finally:
            with _refresh_lock:
                _refreshing.discard(uid)

    @app.get("/api/sites")
    def api_sites():
        from concurrent.futures import ThreadPoolExecutor
        fresh = request.args.get("fresh") == "1"
        sites = _my_sites()
        pending = []
        if fresh:
            # 手动刷新余额: 用户明确点了按钮, 同步并行等最新
            if sites:
                with ThreadPoolExecutor(max_workers=min(8, max(1, len(sites)))) as ex:
                    list(ex.map(lambda s: _refresh(s, force=True), sites))
        else:
            # 页面加载: 缓存直接返回; 过期的丢后台刷新, 接口立即响应。
            # 成功站 60s 节流; 失败站 60s; 连续失败>=5 休眠 30 分钟才自动重试 (手动刷新可唤醒)
            for s in sites:
                b0 = _cache.get(s.uid)
                age = time.time() - _cache_ts.get(s.uid, 0)
                if b0 and b0.get("ok"):
                    if age < 60:
                        continue
                else:
                    if age < (1800 if _fail_n.get(s.uid, 0) >= 5 else 60):
                        continue
                with _refresh_lock:
                    if s.uid not in _refreshing:
                        _refreshing.add(s.uid)
                        threading.Thread(target=_bg_refresh_site, args=(s.uid,),
                                         daemon=True, name=f"bg-{s.name}").start()
                pending.append(s.uid)
        hist = _load_hist()
        now = time.time()
        changed = False
        out = []
        for s in _my_sites():
            b = _cache.get(s.uid)
            entry = hist.get(s.uid) or []
            delta = None
            # 快照节流: 同一站 60s 内不重复记点 (后台轮询不再刷爆趋势数据)
            if b and b.get("ok") and now - _hist_last.get(s.uid, 0) >= 60:
                _hist_last[s.uid] = now
                entry.append([round(now), b["balance_usd"]])
                hist[s.uid] = entry[-288:]      # 最多保留 288 条快照
                changed = True
                # 与 ~24h 前最近的快照对比 (取 21.6h 前最早落在此窗口的一条, 容忍快照间隔抖动)
                old = next((e[1] for e in reversed(entry[:-1]) if e[0] <= now - 77760), None)
                if old is not None:
                    delta = round(b["balance_usd"] - old, 2)
            # 趋势数据: 最近 24 个快照点 (前端画 sparkline)
            history = [e[1] for e in entry[-24:]] if len(entry) >= 2 else []
            out.append({"uid": s.uid, "name": s.name, "base_url": s.base, "owner": s.cfg.get("owner") or "",
                        "type": s.site_type, "refreshing": s.uid in pending,
                        "sleeping": bool(b and not b.get("ok") and _fail_n.get(s.uid, 0) >= 5),
                        "fail_n": _fail_n.get(s.uid, 0),
                        "user": (b or {}).get("user"), "balance": b, "delta_24h": delta,
                        "history": history})
        if changed:
            try:
                os.makedirs(os.path.dirname(_hist_file), exist_ok=True)
                with open(_hist_file, "w", encoding="utf-8") as f:
                    json.dump(hist, f, ensure_ascii=False)
            except OSError:
                pass
        return jsonify({"sites": out, "pending": pending})

    @app.post("/api/retry")
    def api_retry():
        """手动重试连接: 唤醒休眠站 (清失败计数) + 强制拉一次余额。"""
        data = request.get_json(force=True, silent=True) or {}
        s = pick_site(_my_sites(), data.get("name"), safe=True)
        if not s:
            return jsonify({"ok": False, "message": "站点不存在"})
        _fail_n[s.uid] = 0
        _refresh(s, force=True)
        b = _cache.get(s.uid) or {}
        if b.get("ok"):
            return jsonify({"ok": True,
                            "message": f"连接恢复 · 余额 ${b.get('balance_usd')}",
                            "balance": b})
        return jsonify({"ok": False,
                        "message": b.get("error") or "连接失败, 将继续保持节流重试",
                        "balance": b})

    @app.post("/api/checkin")
    def api_checkin():
        from concurrent.futures import ThreadPoolExecutor
        data = request.get_json(force=True, silent=True) or {}
        name = data.get("name")
        targets = ([pick_site(_my_sites(), name, safe=True)] if name
                   else [s for s in _my_sites() if s.cfg.get("check_in", True)
                         and s.site_type != "apikey"])
        targets = [s for s in targets if s is not None]
        if name and targets:
            targets[0]._ts_cooldown_until = 0   # 手动重试: 清除 Turnstile 解题冷却, 允许再试一次
        if name and not targets:
            return jsonify({"ok": False, "message": f"站点不存在或不参与签到",
                            "ok_count": 0, "already_count": 0, "fail_count": 1, "results": []})

        def _do(s):
            if not _ensure_login(s):
                return {"name": s.name, "ok": False, "already": False,
                        "detail": _cache.get(s.uid, {}).get("error", "登录失败")}
            r = s.check_in()
            _msg = r.get("message") or ""
            state = "already" if ("已" in _msg or "already" in _msg.lower()) else ("ok" if r.get("ok") else "fail")
            return {"name": s.name, "ok": r.get("ok", False), "already": state == "already",
                    "detail": r.get("message") or ""}

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(targets)))) as ex:
            results = list(ex.map(_do, targets))
        counters = {"ok_count": sum(1 for r in results if r["ok"] and not r["already"]),
                    "already_count": sum(1 for r in results if r["already"]),
                    "fail_count": sum(1 for r in results if not r["ok"] and not r["already"])}
        result = {"ok": counters["ok_count"] or counters["already_count"],
                  "message": next((f"{r['name']}: {r['detail']}" for r in results if not r["ok"] and not r["already"]),
                                  (f"{results[0]['name']}: {results[0]['detail']}" if results else ""))}
        result.update(counters)
        result["results"] = results
        return jsonify(result)

    @app.get("/api/tokens")
    def api_tokens():
        name = request.args.get("name")
        s = pick_site(_my_sites(), name, safe=True)
        if s is None:
            return jsonify({"ok": False, "message": "站点不存在"}), 404
        keys = []
        error = None
        groups = []
        if _ensure_login(s):
            keys = s.tokens()
            groups = s.groups()
        else:
            error = _cache.get(s.uid, {}).get("error", "登录失败")
        return jsonify({"base_url": f"{s.base}/v1", "keys": keys,
                        "groups": groups,
                        "error": error, "user": (_cache.get(s.uid) or {}).get("user")})

    @app.get("/api/export")
    def api_export():
        name = request.args.get("name")
        fmt = request.args.get("fmt", "9router")
        s = pick_site(_my_sites(), name, safe=True)
        if s is None:
            return jsonify({"ok": False, "message": "站点不存在"}), 404
        if not _ensure_login(s):
            return f"# {s.name}: 登录失败", 502
        ts = s.tokens()
        active = [t for t in ts if t["status"] == "启用"] or ts
        lines = []
        if fmt == "9router":
            for t in active:
                lines += [f"# {s.name} - {t['name']}",
                          f"OPENAI_BASE_URL={s.base}/v1",
                          f"OPENAI_API_KEY={t['sk']}", ""]
        elif fmt == "cherry-studio":
            payload = {"providers": [
                {"id": f"{s.name}-{t['name']}", "name": f"{s.name} · {t['name']}",
                 "apiKey": t["sk"], "baseURL": f"{s.base}/v1", "type": "openai"}
                for t in active]}
            return json.dumps(payload, ensure_ascii=False, indent=2), 200, \
                {"Content-Type": "application/json"}
        else:
            return json.dumps({"name": s.name, "base_url": f"{s.base}/v1",
                               "keys": [{"name": t["name"], "key": t["sk"]} for t in active]},
                              ensure_ascii=False, indent=2), 200, {"Content-Type": "application/json"}
        return "\n".join(lines), 200, {"Content-Type": "text/plain; charset=utf-8"}

    # ================= 后台定时任务 =================
    # 余额快照 (每 30 分钟, 不再依赖面板被打开, 支撑 delta_24h) + 每日自动签到
    _state_file = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               ".cache", "bg_state.json")

    def _bg_load_state() -> dict:
        try:
            with open(_state_file, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _bg_save_state(st: dict):
        try:
            os.makedirs(os.path.dirname(_state_file), exist_ok=True)
            with open(_state_file, "w", encoding="utf-8") as f:
                json.dump(st, f)
        except OSError:
            pass

    def _bg_snapshot():
        hist = _load_hist()
        now = time.time()
        changed = False
        for s in list(_sites):
            _refresh(s)
            b = _cache.get(s.uid)
            if b and b.get("ok"):
                entry = hist.get(s.uid) or []
                entry.append([round(now), b["balance_usd"]])
                hist[s.uid] = entry[-288:]
                changed = True
        if changed:
            try:
                os.makedirs(os.path.dirname(_hist_file), exist_ok=True)
                with open(_hist_file, "w", encoding="utf-8") as f:
                    json.dump(hist, f, ensure_ascii=False)
            except OSError:
                pass

    def _bg_auto_checkin():
        """每天到点自动签到。带状态记录: 失败的站当天内自动重试 (最多 4 轮), 结果面板可见。"""
        today = time.strftime("%Y-%m-%d")
        st = _bg_load_state()
        ck = st.get("checkin") or {}
        if ck.get("date") == today:
            if not ck.get("failed_names") or (ck.get("tries") or 0) >= 4:
                return   # 全部成功 / 已重试 4 轮: 今天不再跑
        ac = _load_auto_checkin()
        if not ac["enabled"] or time.localtime().tm_hour < ac["hour"]:
            return
        targets = [s for s in list(_sites) if s.cfg.get("check_in", True)
                   and s.site_type != "apikey"]
        # 用 uid 追踪: 站点可能同名 (如两个"小破家"), 用 name 会互相顶掉重试机会
        done = set(ck.get("ok_uids") or []) if ck.get("date") == today else set()
        todo = [s for s in targets if s.uid not in done]
        if not todo:
            ck["failed_names"] = []
            st["checkin"] = ck
            _bg_save_state(st)
            return

        def _do(s):
            try:
                if not _ensure_login(s):
                    return s.name, False, _cache.get(s.uid, {}).get("error", "登录失败")
                r = s.check_in()
                return s.name, bool(r.get("ok")), (str(r.get("message") or r.get("error") or ""))[:60]
            except requests.RequestException as e:
                return s.name, False, f"网络错误: {str(e)[:50]}"
            except Exception as e:
                return s.name, False, f"异常: {str(e)[:50]}"

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(todo)))) as ex:
            results = list(ex.map(_do, todo))
        for s, (name, ok, _) in zip(todo, results):
            if ok:
                done.add(s.uid)
        failed = [n for n, ok, _ in results if not ok]
        new_ck = {"date": today, "ok_uids": sorted(done), "ok_names": [n for n, ok, _ in results if ok],
                  "failed_names": failed,
                  "tries": (ck.get("tries") or 0) + 1 if ck.get("date") == today else 1,
                  "results": results, "ts": round(time.time())}
        st["checkin"] = new_ck
        st["last_checkin"] = today          # 兼容旧字段
        _bg_save_state(st)
        print(f"[bg] 自动签到第 {new_ck['tries']} 轮: 成功 {sum(1 for _, ok, _ in results if ok)}/{len(targets)}"
              + (f", 失败待重试: {', '.join(failed)}" if failed else "")
              + f"  {time.strftime('%H:%M:%S')}", flush=True)

    def _bg_worker():
        while True:
            try:
                st = _bg_load_state()
                if time.time() - st.get("last_snapshot", 0) >= 1800:
                    _bg_snapshot()
                    st["last_snapshot"] = round(time.time())
                    _bg_save_state(st)
                _bg_auto_checkin()
            except Exception as e:      # 后台任务永不中断主进程
                print(f"[bg] 任务异常: {e}", flush=True)
            time.sleep(_bg_iv)

    _bg_iv = float(os.environ.get("RELAY_HUB_BG_INTERVAL") or 600)   # 后台周期秒, 测试可调
    threading.Thread(target=_bg_worker, daemon=True).start()
    print("[ok] 后台任务已启动: 余额快照(30分钟) / 自动签到(每天, 失败自动重试4轮)", flush=True)

    print(f"[ok] 面板已启动: http://{host}:{port}   (Ctrl+C 退出)")
    for _n, _u in _users.items():
        print(f"[ok] 账号: {_n} / {_u['password']}   (角色: {_u['role']})")
    app.run(host=host, port=port, debug=False, use_reloader=False)


def main():
    ap = argparse.ArgumentParser(description="all-api-hub 命令行版: 中转站账号管理/签到/导出")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="生成 sites.json 模板")
    p_list = sub.add_parser("list", help="余额看板")
    p_ci = sub.add_parser("checkin", help="自动签到")
    p_ci.add_argument("name", nargs="?", default=None)
    p_tk = sub.add_parser("tokens", help="列出 API Key")
    p_tk.add_argument("name")
    p_ex = sub.add_parser("export", help="导出配置")
    p_ex.add_argument("name")
    p_ex.add_argument("-f", "--format", default="9router", choices=["9router", "json"])
    p_serve = sub.add_parser("serve", help="启动 HTML 管理面板 (带账号口令)")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=18080)
    p_serve.add_argument("--auth", default=None, metavar="USER:PASS",
                         help="后台登录口令, 缺省随机生成")
    args = ap.parse_args()

    if args.cmd == "init":
        if os.path.exists(CONFIG_FILE):
            sys.exit(f"[x] {CONFIG_FILE} 已存在, 不覆盖")
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(TEMPLATE, f, ensure_ascii=False, indent=2)
        print(f"[ok] 模板已生成: {CONFIG_FILE}\n填好站点信息后跑 list / checkin")
        return

    sites = load_sites()
    if args.cmd == "list":
        cmd_list(sites)
    elif args.cmd == "checkin":
        t0 = time.time()
        cmd_checkin(sites, args.name)
        print(f"\n耗时 {time.time()-t0:.1f}s")
    elif args.cmd == "tokens":
        cmd_tokens(pick_site(sites, args.name))
    elif args.cmd == "export":
        cmd_export(pick_site(sites, args.name), args.format)
    elif args.cmd == "serve":
        # 平台发布模式: 注入 PORT 并要求绑 0.0.0.0
        env_port = os.environ.get("PORT")
        if env_port:
            args.port = int(env_port)
            args.host = "0.0.0.0"
        cmd_serve(args.host, args.port, args.auth)


if __name__ == "__main__":
    main()
