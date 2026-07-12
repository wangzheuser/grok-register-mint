# -*- coding: utf-8 -*-
"""
免配置临时邮箱渠道（从 kirox 项目移植适配，探测结论见
docs/可注册成功的临时邮箱渠道.md）
作者: wangqiupei

设计要点（遵循 SOLID / DRY / KISS）：
  - 每个渠道封装成一个类，统一暴露两个方法：
        create() -> address                        # 建箱，返回邮箱地址
        fetch_bodies() -> list[(subject, text)]     # 拉当前所有邮件正文
  - 建箱后拉件所需的会话状态（jwt / sid / sid_token 等）由渠道实例自持。
    但主程序 app.py 的收码分发器只在两个解耦的调用间传递一个字符串
    dev_token（见 get_email_and_token / get_oai_code），拿不到实例。
    为此提供 dump_state() / restore_state()：把重建渠道所需的最小状态
    序列化进 dev_token，收码时反序列化重建同一渠道继续拉件。
  - 渠道只负责“把邮件正文取回来”，验证码提取仍复用 app.py 的
    extract_verification_code（Grok 专用 XXX-XXX 格式），避免各渠道重复实现。
  - 全部请求走主程序注入的代理（get_proxies()），并用 curl_cffi 的 chrome
    指纹对抗渠道反爬。

只集成探测判定「可用」的 5 个渠道（mailtm / tempmail_lol / dropmail /
guerrillamail / inboxes）；tempmailio 收不到 Grok 邮件，不集成。
"""

import re
import json
import time
import base64
import secrets
import string

from curl_cffi import requests

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36")
_TIMEOUT = 20


def _rand_local(n=10):
    """随机邮箱本地名：小写字母+数字，满足大多数临时邮箱本地名约束。"""
    alpha = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alpha) for _ in range(n))


def _html_to_text(html):
    """粗暴去标签，把 HTML 正文转成可供正则匹配的纯文本。"""
    if not html:
        return ""
    return re.sub(r"<[^>]+>", " ", html)


class _Base:
    """渠道基类：持有一个带代理和指纹的 curl_cffi 会话。"""

    name = "base"

    def __init__(self, proxies=None):
        self.s = requests.Session()
        if proxies:
            self.s.proxies = proxies
        self.s.headers.update({"User-Agent": _UA, "Accept": "application/json"})
        self.address = ""

    def _get(self, url, **kw):
        kw.setdefault("timeout", _TIMEOUT)
        kw.setdefault("impersonate", "chrome")
        return self.s.get(url, **kw)

    def _post(self, url, **kw):
        kw.setdefault("timeout", _TIMEOUT)
        kw.setdefault("impersonate", "chrome")
        return self.s.post(url, **kw)

    # 子类实现建箱 / 拉件
    def create(self):
        raise NotImplementedError

    def fetch_bodies(self):
        raise NotImplementedError

    # 建箱后拉件所需的最小会话状态，序列化进 dev_token 供跨调用重建。
    # 默认打包 address + 所有 _ 前缀私有属性（各渠道的 token/sid 即在其中）。
    def dump_state(self):
        state = {"address": self.address}
        for k, v in self.__dict__.items():
            if k.startswith("_") and isinstance(v, (str, int, float, bool, list, dict)):
                state[k] = v
        return state

    def restore_state(self, state):
        self.address = state.get("address", "")
        for k, v in state.items():
            if k != "address":
                setattr(self, k, v)
        # guerrillamail / inboxes 依赖 _seen 去重，重建后置空即可（拉件幂等）
        if not hasattr(self, "_seen"):
            self._seen = set()


# ─────────────────── mail.tm / mail.gw（同源 REST） ───────────────────
class MailTmChannel(_Base):
    name = "mailtm"
    BASE = "https://api.mail.tm"

    def create(self):
        r = self._get(f"{self.BASE}/domains?page=1")
        j = r.json()
        # 新版直接返回数组，旧版是 {"hydra:member":[...]}，两种都兼容
        items = j if isinstance(j, list) else j.get("hydra:member", [])
        domains = [d["domain"] for d in items if d.get("isActive")]
        if not domains:
            raise Exception(f"{self.name} 无可用域名")
        self.address = f"{_rand_local()}@{domains[0]}"
        pwd = secrets.token_urlsafe(12)
        ra = self._post(f"{self.BASE}/accounts",
                        json={"address": self.address, "password": pwd})
        if ra.status_code not in (200, 201):
            raise Exception(f"{self.name} 建账号 HTTP {ra.status_code}")
        rt = self._post(f"{self.BASE}/token",
                        json={"address": self.address, "password": pwd})
        self._token = rt.json().get("token")
        if not self._token:
            raise Exception(f"{self.name} 无 token")
        return self.address

    def fetch_bodies(self):
        h = {"Authorization": f"Bearer {self._token}"}
        rm = self._get(f"{self.BASE}/messages", headers=h)
        if rm.status_code != 200:
            return []
        out = []
        msgs = rm.json()
        items = msgs if isinstance(msgs, list) else msgs.get("hydra:member", [])
        for m in items:
            mid = m.get("id")
            if not mid:
                continue
            rd = self._get(f"{self.BASE}/messages/{mid}", headers=h)
            if rd.status_code != 200:
                continue
            d = rd.json()
            text = d.get("text") or ""
            for h_ in (d.get("html") or []):
                text += "\n" + _html_to_text(h_)
            out.append((d.get("subject", ""), text))
        return out


class MailGwChannel(MailTmChannel):
    # 同源 API，仅换 base URL（探测时 mail.gw 服务端 502，保留以备恢复）
    name = "mailgw"
    BASE = "https://api.mail.gw"


# ─────────────────── dropmail.me（GraphQL） ───────────────────
class DropMailChannel(_Base):
    name = "dropmail"
    EP = "https://dropmail.me/api/graphql"
    _APPKEY_ENC = "==gNyAjMfRXZyNWZz9FbxhGchJ3Zf1Gd"

    def _token_str(self):
        # 还原 kirox 的 token 生成算法：反转 base64 得 appKey，
        # 拼「日期+16位随机」后跑 FNV 变体哈希，组成 website_<rp>_<hash>
        key = base64.b64decode(self._APPKEY_ENC[::-1]).decode()
        now = time.gmtime()
        rp = f"{now.tm_year:04d}{now.tm_mon:02d}{now.tm_mday:02d}{_rand_local(16)}"
        h = 2166136261
        for ch in (rp + key):
            h ^= ord(ch)
            h = (h + (h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24)) & 0xFFFFFFFF
        return f"website_{rp}_{h:x}"

    def _gql(self, query):
        url = f"{self.EP}/{self._token}"
        r = self._post(url, json={"query": query},
                       headers={"Referer": "https://dropmail.me/"})
        if r.status_code != 200:
            raise Exception(f"{self.name} GraphQL HTTP {r.status_code}")
        j = r.json()
        if j.get("errors"):
            raise Exception(f"{self.name} GraphQL errors: {j['errors']}")
        return j.get("data") or {}

    def create(self):
        self._token = self._token_str()
        data = self._gql(
            "mutation{introduceSession(input:{withAddress:true})"
            "{id addresses{address}}}")
        sess = data.get("introduceSession") or {}
        self._sid = sess.get("id")
        addrs = sess.get("addresses") or []
        if not addrs:
            raise Exception(f"{self.name} 无地址返回")
        self.address = addrs[0]["address"].lower()
        return self.address

    def fetch_bodies(self):
        data = self._gql(
            'query{session(id:"%s"){mails{headerSubject text html}}}' % self._sid)
        sess = data.get("session") or {}
        out = []
        for m in (sess.get("mails") or []):
            text = (m.get("text") or "") + "\n" + _html_to_text(m.get("html") or "")
            out.append((m.get("headerSubject", ""), text))
        return out


# ─────────────────── guerrillamail（ajax.php） ───────────────────
class GuerrillaMailChannel(_Base):
    name = "guerrillamail"
    EP = "https://api.guerrillamail.com/ajax.php"

    def create(self):
        r = self._get(self.EP, params={"f": "get_email_address", "lang": "en"})
        j = r.json()
        self.address = j.get("email_addr")
        self._sid = j.get("sid_token")
        if not self.address or not self._sid:
            raise Exception(f"{self.name} 无 email_addr/sid_token")
        self._seen = set()
        return self.address

    def fetch_bodies(self):
        rm = self._get(self.EP, params={"f": "check_email", "seq": "0",
                                        "sid_token": self._sid})
        if rm.status_code != 200:
            return []
        out = []
        for m in (rm.json().get("list") or []):
            mid = m.get("mail_id")
            if not mid or mid in self._seen:
                continue
            self._seen.add(mid)
            # 取邮件正文详情
            rd = self._get(self.EP, params={"f": "fetch_email", "email_id": mid,
                                            "sid_token": self._sid})
            body = ""
            if rd.status_code == 200:
                body = _html_to_text(rd.json().get("mail_body", ""))
            out.append((m.get("mail_subject", ""), body or m.get("mail_excerpt", "")))
        return out


# ─────────────────── tempmail.lol（v2 inbox） ───────────────────
class TempMailLolChannel(_Base):
    name = "tempmail_lol"
    BASE = "https://api.tempmail.lol"

    def create(self):
        r = self._get(f"{self.BASE}/v2/inbox/create")
        if r.status_code not in (200, 201):
            raise Exception(f"{self.name} 建箱 HTTP {r.status_code}")
        j = r.json()
        self.address = (j.get("address") or "").lower()
        self._token = j.get("token")
        if not self.address or not self._token:
            raise Exception(f"{self.name} 无 address/token")
        return self.address

    def fetch_bodies(self):
        rm = self._get(f"{self.BASE}/v2/inbox?token={self._token}")
        if rm.status_code != 200:
            return []
        out = []
        for m in (rm.json().get("emails") or []):
            text = (m.get("body") or "") + "\n" + _html_to_text(m.get("html") or "")
            out.append((m.get("subject", ""), text))
        return out


# ─────────────────── inboxes.com（匿名 signup） ───────────────────
class InboxesChannel(_Base):
    name = "inboxes"
    BASE = "https://inboxes.com/api/v2"

    def create(self):
        self.s.headers.update({"Referer": "https://inboxes.com/"})
        rs = self._post(f"{self.BASE}/signup",
                        json={"nada_user": "grok" + _rand_local(6)})
        if rs.status_code != 200:
            raise Exception(f"{self.name} signup HTTP {rs.status_code}")
        self._token = rs.json().get("token")
        if not self._token:
            raise Exception(f"{self.name} 无 token")
        self.s.headers.update({"Authorization": f"Bearer {self._token}"})
        rd = self._get(f"{self.BASE}/domain")
        doms = [d.get("qdn") for d in rd.json().get("domains", []) if d.get("qdn")]
        if not doms:
            raise Exception(f"{self.name} 无域名")
        self.address = f"{_rand_local()}@{doms[0]}".lower()
        self._seen = set()
        return self.address

    def restore_state(self, state):
        # inboxes 拉件带 Authorization，重建时要把 header 补回会话
        super().restore_state(state)
        self.s.headers.update({"Referer": "https://inboxes.com/"})
        if getattr(self, "_token", ""):
            self.s.headers.update({"Authorization": f"Bearer {self._token}"})

    def fetch_bodies(self):
        import urllib.parse
        rm = self._get(f"{self.BASE}/inbox/{urllib.parse.quote(self.address)}")
        if rm.status_code != 200:
            return []
        out = []
        j = rm.json()
        msgs = j.get("msgs") or j.get("messages") or (j if isinstance(j, list) else [])
        for m in msgs:
            mid = m.get("uid") or m.get("id")
            if not mid or mid in self._seen:
                continue
            self._seen.add(mid)
            rd = self._get(f"{self.BASE}/message/{urllib.parse.quote(str(mid))}")
            body = ""
            subject = m.get("s") or m.get("subject") or ""
            if rd.status_code == 200:
                d = rd.json()
                body = (d.get("text") or "") + "\n" + _html_to_text(d.get("html") or "")
                subject = subject or d.get("s") or d.get("subject") or ""
            out.append((subject, body))
        return out


# 仅注册探测判定「可用」的 5 个渠道 + mailgw（同源备用）
_REGISTRY = {
    "mailtm": MailTmChannel,
    "mailgw": MailGwChannel,
    "dropmail": DropMailChannel,
    "guerrillamail": GuerrillaMailChannel,
    "tempmail_lol": TempMailLolChannel,
    "inboxes": InboxesChannel,
}

# 供 app.py UI/CLI 下拉与分发判断使用的可用渠道名（mailgw 默认隐藏，需要时手填）
CHANNEL_PROVIDERS = ["mailtm", "tempmail_lol", "dropmail", "guerrillamail", "inboxes"]

# dev_token 里区分「这是渠道打包状态」而非普通 jwt 的前缀
_STATE_PREFIX = "chan:"


def is_channel(provider):
    return provider in _REGISTRY


def build_channel(provider, proxies=None):
    """按 provider 名构造渠道实例；未知名抛异常。"""
    cls = _REGISTRY.get(provider)
    if not cls:
        raise Exception(f"未知临时邮箱渠道: {provider}")
    return cls(proxies=proxies)


def pack_state(provider, channel, proxies=None):
    """把渠道会话状态打包成一个字符串，塞进主程序的 dev_token 传递。
    proxies 为建箱时已渲染好的固定代理（含固定 uuid 出口），一并打包，
    使收码阶段沿用同一出口 IP（inboxes 等渠道 session 绑定 IP）。"""
    payload = {"provider": provider, "state": channel.dump_state(),
               "proxies": proxies or {}}
    return _STATE_PREFIX + base64.b64encode(
        json.dumps(payload).encode("utf-8")).decode("ascii")


def unpack_channel(dev_token, fallback_proxies=None):
    """从 dev_token 还原渠道实例；不是渠道状态则返回 None。
    优先用打包时的固定代理，缺省才用 fallback_proxies。"""
    if not isinstance(dev_token, str) or not dev_token.startswith(_STATE_PREFIX):
        return None
    raw = base64.b64decode(dev_token[len(_STATE_PREFIX):].encode("ascii"))
    payload = json.loads(raw.decode("utf-8"))
    proxies = payload.get("proxies") or fallback_proxies
    ch = build_channel(payload["provider"], proxies=proxies)
    ch.restore_state(payload["state"])
    return ch
