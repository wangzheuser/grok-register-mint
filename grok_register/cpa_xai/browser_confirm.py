"""Approve xAI device-code in Chromium (DrissionPage).

Paths resolve relative to the grok_reg project root (parent of cpa_xai).

Proven flow (2026-07-10, free account):
  1. Open verification_uri_complete (user_code prefilled)
  2. Click 继续 on device page
  3. Cookie banner: 全部允许 (optional)
  4. 使用邮箱登录 → fill email → 下一步
  5. Wait cf-turnstile-response → fill password → REAL click 登录
  6. May land /account redirect or device page → 继续
  7. Consent page /oauth2/device/consent → REAL click exact 允许
     (by_js click causes Invalid action / empty form action)
  8. /oauth2/device/done "设备已授权" + token poll SUCCESS

Hard rules:
  - Token poll is source of truth
  - Button match is EXACT text only (允许 ≠ 全部允许)
  - Consent Allow MUST be a real click, not by_js
  - Prefer headed browser + register turnstilePatch
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

LogFn = Callable[[str], None]


def _noop_log(_: str) -> None:
    return None


class BrowserConfirmError(RuntimeError):
    pass


def _sleep(sec: float) -> None:
    time.sleep(sec)


def _build_mint_browser_options(
    *,
    headless: bool = False,
    log: LogFn | None = None,
):
    """Create isolated ChromiumOptions for CPA mint (unique port + profile)."""
    log = log or _noop_log
    from DrissionPage import ChromiumOptions

    opts = None
    _pkg_root = Path(__file__).resolve().parents[2]  # project root
    try:
        from grok_register.app import create_browser_options  # type: ignore

        try:
            opts = create_browser_options(unique_profile=True, profile_tag="cpa")
        except TypeError:
            opts = create_browser_options()
        log("using register create_browser_options (turnstilePatch, isolated profile)")
    except Exception as e:  # noqa: BLE001
        log(f"register browser options unavailable: {e}")
        opts = None

    if opts is None:
        opts = ChromiumOptions()
        try:
            opts.auto_port()
        except Exception:
            pass
        try:
            opts.set_timeouts(base=2)
        except Exception:
            pass
        for flag in (
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--mute-audio",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--window-size=1280,900",
        ):
            try:
                opts.set_argument(flag)
            except Exception:
                pass
        import tempfile
        import uuid

        profile_dir = os.path.join(
            tempfile.gettempdir(),
            "grok_reg_chrome",
            f"cpa_{os.getpid()}_{uuid.uuid4().hex[:10]}",
        )
        os.makedirs(profile_dir, exist_ok=True)
        try:
            opts.set_user_data_path(profile_dir)
        except Exception:
            try:
                opts.set_argument(f"--user-data-dir={profile_dir}")
            except Exception:
                pass
        ext = str(_pkg_root / "turnstilePatch")
        if os.path.isdir(ext):
            try:
                opts.add_extension(ext)
                log(f"added extension {ext}")
            except Exception as e:  # noqa: BLE001
                log(f"extension add failed: {e}")

    for flag in (
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--mute-audio",
    ):
        try:
            opts.set_argument(flag)
        except Exception:
            pass

    if headless:
        try:
            opts.headless(True)
        except Exception:
            try:
                opts.set_argument("--headless=new")
            except Exception:
                pass
        log("headless=True (may hit Cloudflare / break real clicks)")
    else:
        try:
            opts.headless(False)
        except Exception:
            pass
        log(f"headed browser DISPLAY={os.environ.get('DISPLAY', '')!r}")

    # 优先沿用 DrissionPage 全局配置（ini）里的浏览器路径——注册浏览器用的
    # 正是它（如 chromex.exe，支持 Manifest V2）。标准 Chrome 稳定版已禁用 MV2
    # 扩展，若 mint 强行指向它，代理认证扩展会被禁 → 代理不生效 → 设备授权页
    # 连接重置 → OAuth 一直 pending 直到超时。所以只有当 ini 路径无效时才回退候选。
    # 注意：ini 里常配成 'chrome' 这种名字（靠 PATH / 注册表解析，在本机会解析到
    # 支持 MV2 的 chromex.exe，正是注册浏览器用的那个）。只要 ini 配了非空值就
    # 信任 DrissionPage 自己解析，不覆盖；只有 ini 为空时才回退到候选绝对路径。
    ini_path = ""
    try:
        ini_path = str(getattr(opts, "browser_path", "") or "").strip()
    except Exception:
        ini_path = ""
    if ini_path and ini_path.lower() not in ("chrome.exe",):
        log(f"browser path (ini)={ini_path}")
    else:
        for cand in (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
        ):
            if os.path.isfile(cand):
                try:
                    opts.set_browser_path(cand)
                    log(f"browser path={cand}")
                except Exception:
                    pass
                break
    # auto_port last — set_user_data_path / set_browser_path may clear it
    try:
        opts.auto_port()
    except Exception:
        pass
    return opts


def create_standalone_page(
    *,
    proxy: str | None = None,
    headless: bool = False,
    log: LogFn | None = None,
) -> tuple[Any, Any]:
    log = log or _noop_log
    try:
        from DrissionPage import Chromium
    except ImportError as e:
        raise BrowserConfirmError(
            "DrissionPage not installed; run inside grok_reg uv env or pip install DrissionPage"
        ) from e

    from .proxyutil import proxy_for_chromium, proxy_log_label, resolve_proxy

    proxy = resolve_proxy(proxy)
    chrome_proxy = proxy_for_chromium(proxy)
    # 判断代理是否带账号密码：带认证时 Chromium 的 --proxy-server 无法传认证，
    # 必须走扩展做 onAuthRequired（与注册浏览器同一方案），否则 Resin 返回 403
    # 导致设备授权页打不开、OAuth 一直 pending 直到超时。
    from urllib.parse import urlparse as _urlparse
    _pu = _urlparse(proxy if "://" in (proxy or "") else f"http://{proxy}") if proxy else None
    proxy_needs_auth = bool(_pu and _pu.username)
    auth_ext = None
    if proxy_needs_auth:
        try:
            from grok_register.app import build_proxy_auth_extension
            auth_ext = build_proxy_auth_extension(proxy)
        except Exception as e:  # noqa: BLE001
            log(f"proxy auth extension build failed: {e}")
    last_err: BaseException | None = None

    for attempt in range(1, 5):
        opts = _build_mint_browser_options(headless=headless, log=log)
        if auth_ext:
            # 带认证代理：扩展内 chrome.proxy 已设代理 + onAuthRequired 回填凭证，
            # 不再加 --proxy-server（否则与扩展冲突）。
            try:
                opts.add_extension(auth_ext)
                log(f"browser proxy={proxy_log_label(proxy)} (via auth extension)")
            except Exception as e:  # noqa: BLE001
                log(f"proxy auth extension add failed: {e}")
        elif chrome_proxy:
            try:
                opts.set_argument(f"--proxy-server={chrome_proxy}")
            except Exception:
                pass
            log(f"browser proxy={proxy_log_label(proxy)} (chromium {chrome_proxy})")
        else:
            log("browser proxy=(none)")

        try:
            browser = Chromium(opts)
            page = browser.latest_tab
            if page is None:
                try:
                    page = browser.new_tab()
                except Exception:
                    page = None
            if page is None:
                raise BrowserConfirmError("standalone chromium started but page is None")
            log(f"standalone chromium started (attempt {attempt}/4)")
            return browser, page
        except Exception as e:  # noqa: BLE001
            last_err = e
            log(f"standalone chromium start failed attempt {attempt}/4: {e}")
            _sleep(min(1.2 * attempt, 4.0))

    raise BrowserConfirmError(f"standalone chromium start failed after retries: {last_err}")

def close_standalone(browser: Any) -> None:
    try:
        browser.quit()
    except Exception:
        pass


# ── mint browser reuse (per-thread) ──
_mint_tls = threading.local()


def _mint_tls_get() -> dict[str, Any]:
    d = getattr(_mint_tls, "state", None)
    if d is None:
        d = {"browser": None, "page": None, "served": 0, "proxy": None, "headless": None}
        _mint_tls.state = d
    return d


def clear_page_session(page: Any, browser: Any | None = None, log: LogFn | None = None) -> None:
    """Blank page + wipe storage/cookies for reuse between mint jobs."""
    log = log or _noop_log
    try:
        if page is not None:
            try:
                page.get("about:blank")
            except Exception:
                pass
            for js in (
                "try{localStorage.clear()}catch(e){}",
                "try{sessionStorage.clear()}catch(e){}",
            ):
                try:
                    page.run_js(js)
                except Exception:
                    pass
        for target in (page, browser):
            if target is None:
                continue
            try:
                target.set.cookies.clear()  # type: ignore[attr-defined]
                log("mint session cookies cleared")
                break
            except Exception:
                try:
                    # older API
                    cks = target.cookies()
                    if isinstance(cks, list):
                        for c in cks:
                            try:
                                target.set.cookies.remove(c)  # type: ignore[attr-defined]
                            except Exception:
                                pass
                except Exception:
                    pass
    except Exception as e:
        log(f"clear_page_session: {e}")


def normalize_cookies(cookies: Any) -> list[dict[str, Any]]:
    """Normalize DrissionPage / browser cookie list to settable dicts.

    Also clones SSO-like cookies onto accounts.x.ai / auth.x.ai domains so
    device-auth can skip secondary login when possible.
    """
    out: list[dict[str, Any]] = []
    if not cookies:
        return out
    if isinstance(cookies, dict):
        for k, v in cookies.items():
            if k and v is not None:
                out.append({"name": str(k), "value": str(v), "domain": ".x.ai", "path": "/"})
        cookies = out
        out = []
    if not isinstance(cookies, (list, tuple)):
        return out
    for c in cookies:
        if not isinstance(c, dict):
            continue
        name = c.get("name") or c.get("Name")
        value = c.get("value") or c.get("Value")
        if not name or value is None:
            continue
        domain = str(c.get("domain") or c.get("Domain") or ".x.ai")
        path = str(c.get("path") or c.get("Path") or "/")
        item = {
            "name": str(name),
            "value": str(value),
            "domain": domain,
            "path": path,
        }
        for src, dst in (
            ("expiry", "expiry"),
            ("expires", "expiry"),
            ("secure", "secure"),
            ("httpOnly", "httpOnly"),
            ("sameSite", "sameSite"),
        ):
            if src in c and c[src] is not None:
                item[dst] = c[src]
        out.append(item)

    # Expand SSO cookies to xAI account hosts (register browser is often on grok.com)
    sso_names = {"sso", "sso-rw", "cf_clearance", "sso_jwt", "__cf_bm"}
    extras: list[dict[str, Any]] = []
    seen = {(i["name"], i["domain"], i["path"]) for i in out}
    for item in list(out):
        n = item["name"]
        if n not in sso_names and not n.startswith("sso"):
            continue
        for dom in (".x.ai", "accounts.x.ai", ".accounts.x.ai", "auth.x.ai", ".auth.x.ai"):
            key = (n, dom, item["path"])
            if key in seen:
                continue
            clone = dict(item)
            clone["domain"] = dom
            extras.append(clone)
            seen.add(key)
    out.extend(extras)
    return out


def inject_cookies(page: Any, cookies: Any, log: LogFn | None = None) -> int:
    """Inject cookies into page/browser. Returns count attempted."""
    log = log or _noop_log
    items = normalize_cookies(cookies)
    if not items or page is None:
        return 0
    # Only seed accounts.x.ai. Visiting grok.com/auth.x.ai is slow and noisy
    # (heavy SPA / occasional 404-like redirects) before device auth.
    for url in (
        "https://accounts.x.ai/",
    ):
        try:
            page.get(url)
            _sleep(0.25)
        except Exception:
            continue

    n = 0
    for target_name, target in (("page", page), ("browser", getattr(page, "browser", None))):
        if target is None:
            continue
        try:
            target.set.cookies(items)  # type: ignore[attr-defined]
            n = len(items)
            log(f"injected cookies bulk via {target_name}={n}")
            break
        except Exception as e:
            log(f"bulk set via {target_name} failed: {e}")

    if n == 0:
        for item in items:
            ok = False
            for target in (page, getattr(page, "browser", None)):
                if target is None:
                    continue
                try:
                    target.set.cookies(item)  # type: ignore[attr-defined]
                    ok = True
                    break
                except Exception:
                    continue
            if ok:
                n += 1
        log(f"injected cookies one-by-one={n}/{len(items)}")

    # JS document.cookie for non-httpOnly SSO cookies (best effort)
    try:
        js_items = [
            c
            for c in items
            if (not c.get("httpOnly")) and c.get("name") in {"sso", "sso-rw", "cf_clearance"}
        ]
        if js_items:
            try:
                cur = str(getattr(page, "url", "") or "")
            except Exception:
                cur = ""
            if "accounts.x.ai" not in cur:
                page.get("https://accounts.x.ai/")
            for c in js_items:
                name = str(c["name"])
                val = str(c["value"])
                # avoid quote breakage
                if "'" in name or "'" in val:
                    continue
                page.run_js(
                    "document.cookie='"
                    + name
                    + "="
                    + val
                    + "; path=/; domain=.x.ai; Secure; SameSite=None'"
                )
            log(f"js cookie fallback applied={len(js_items)}")
    except Exception as e:
        log(f"js cookie fallback: {e}")

    return n


def acquire_mint_browser(

    *,
    proxy: str | None = None,
    headless: bool = False,
    reuse: bool = True,
    recycle_every: int = 15,
    log: LogFn | None = None,
) -> tuple[Any, Any, bool]:
    """Return (browser, page, owned). owned=True means caller must close if not reusing.

    When reuse=True, browser is kept in thread-local and cleared between jobs.
    """
    log = log or _noop_log
    st = _mint_tls_get()
    if reuse and st.get("browser") is not None:
        # recycle if proxy/headless changed or served enough
        need_recycle = (
            st.get("proxy") != (proxy or None)
            or st.get("headless") != headless
            or (recycle_every > 0 and int(st.get("served") or 0) >= recycle_every)
        )
        if not need_recycle:
            page = st.get("page")
            browser = st.get("browser")
            clear_page_session(page, browser, log=log)
            log(f"mint browser reused served={st.get('served')}")
            return browser, page, False
        log("mint browser recycle (proxy/headless/served threshold)")
        try:
            close_standalone(st.get("browser"))
        except Exception:
            pass
        st["browser"] = None
        st["page"] = None
        st["served"] = 0

    browser, page = create_standalone_page(proxy=proxy, headless=headless, log=log)
    if reuse:
        st["browser"] = browser
        st["page"] = page
        st["proxy"] = proxy or None
        st["headless"] = headless
        st["served"] = 0
        return browser, page, False
    return browser, page, True


def release_mint_browser(
    *,
    owned: bool,
    success: bool = True,
    force_quit: bool = False,
    log: LogFn | None = None,
) -> None:
    log = log or _noop_log
    st = _mint_tls_get()
    if force_quit or owned:
        browser = st.get("browser") if not owned else None
        # if owned, caller passes via closing create path — handle both
        if owned:
            # owned browser not in tls
            return
        if browser is not None:
            close_standalone(browser)
        st["browser"] = None
        st["page"] = None
        st["served"] = 0
        log("mint browser quit")
        return
    if success:
        st["served"] = int(st.get("served") or 0) + 1
    else:
        # fail: drop browser to avoid dirty state
        if st.get("browser") is not None:
            close_standalone(st.get("browser"))
            st["browser"] = None
            st["page"] = None
            st["served"] = 0
            log("mint browser dropped after failure")


def shutdown_mint_browsers() -> None:
    st = getattr(_mint_tls, "state", None)
    if not st:
        return
    if st.get("browser") is not None:
        close_standalone(st.get("browser"))
    st["browser"] = None
    st["page"] = None
    st["served"] = 0


def _page_url(page: Any) -> str:
    try:
        return page.url or ""
    except Exception:
        return ""


def _visible_text(page: Any) -> str:
    try:
        t = page.run_js(
            "return (document.body && (document.body.innerText || document.body.textContent)) || '';"
        )
        if isinstance(t, str) and t.strip():
            return t
    except Exception:
        pass
    try:
        raw = getattr(page, "raw_text", None)
        if callable(raw):
            t = raw()
            if isinstance(t, str) and t.strip():
                return t
        if isinstance(raw, str) and raw.strip():
            return raw
    except Exception:
        pass
    return ""


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _find_button_exact(page: Any, label: str) -> Any | None:
    try:
        for el in page.eles("tag:button") or []:
            try:
                if _norm(el.text or "") == label:
                    return el
            except Exception:
                continue
    except Exception:
        pass
    try:
        return page.ele(f"xpath://button[normalize-space(.)='{label}']", timeout=0.3)
    except Exception:
        return None


def _click_exact(
    page: Any,
    labels: list[str],
    log: LogFn,
    *,
    real: bool = False,
) -> str | None:
    """Click button by EXACT visible text. real=True uses physical click (needed for consent)."""
    for label in labels:
        el = _find_button_exact(page, label)
        if not el:
            continue
        try:
            if real:
                try:
                    el.scroll.to_see()
                except Exception:
                    pass
                el.click()
                log(f"clicked REAL exact {label!r}")
            else:
                el.click(by_js=True)
                log(f"clicked JS exact {label!r}")
            return label
        except Exception as e:
            log(f"click {label!r} failed: {e}")
            if real:
                try:
                    el.click(by_js=True)
                    log(f"clicked JS fallback exact {label!r}")
                    return label
                except Exception as e2:
                    log(f"js fallback {label!r} failed: {e2}")
    return None


def _wait_turnstile(page: Any, log: LogFn, timeout: float = 45.0) -> bool:
    """Wait/click Cloudflare Turnstile on the mint browser page."""
    deadline = time.time() + timeout
    clicked = False
    while time.time() < deadline:
        try:
            el = page.ele("css:input[name='cf-turnstile-response']", timeout=0.3)
            if el is not None:
                v = (el.attr("value") or "").strip()
                if len(v) > 20:
                    log(f"turnstile ready len={len(v)}")
                    return True
        except Exception:
            pass

        # Mimic register-machine: shadow-root checkbox click
        try:
            challenge_input = page.ele("@name=cf-turnstile-response", timeout=0.2)
            if challenge_input is not None:
                wrapper = challenge_input.parent()
                iframe = None
                try:
                    iframe = wrapper.shadow_root.ele("tag:iframe")
                except Exception:
                    iframe = None
                if iframe is not None:
                    try:
                        iframe.run_js(
                            """
window.dtp = 1;
function getRandomInt(min, max) { return Math.floor(Math.random() * (max - min + 1)) + min; }
let sx = getRandomInt(800, 1200);
let sy = getRandomInt(400, 700);
Object.defineProperty(MouseEvent.prototype, 'screenX', { value: sx });
Object.defineProperty(MouseEvent.prototype, 'screenY', { value: sy });
                            """
                        )
                    except Exception:
                        pass
                    try:
                        body_sr = iframe.ele("tag:body").shadow_root
                        btn = body_sr.ele("tag:input")
                        if btn is not None:
                            btn.click()
                            if not clicked:
                                log("clicked turnstile shadow checkbox")
                                clicked = True
                    except Exception:
                        pass
        except Exception:
            pass

        if not clicked:
            try:
                page.run_js(
                    """
const nodes = Array.from(document.querySelectorAll('div,span,iframe')).filter((n) => {
  const txt = (n.className || '') + ' ' + (n.id || '') + ' ' + (n.getAttribute?.('src') || '');
  return String(txt).toLowerCase().includes('turnstile');
});
if (nodes.length && typeof nodes[0].click === 'function') nodes[0].click();
                    """
                )
                clicked = True
                log("clicked turnstile container via JS")
            except Exception:
                pass
        _sleep(0.9)
    log("turnstile not ready")
    return False


def approve_device_code(
    page: Any,
    *,
    verification_uri_complete: str,
    email: str,
    password: str,
    user_code: str = "",
    timeout_sec: float = 240.0,
    stop_event: threading.Event | None = None,
    log: LogFn | None = None,
) -> None:
    log = log or _noop_log
    if page is None:
        raise BrowserConfirmError("page is None")
    email = (email or "").strip()
    password = password or ""
    if not email or not password:
        raise BrowserConfirmError("email/password required")

    if not user_code and "user_code=" in (verification_uri_complete or ""):
        try:
            user_code = verification_uri_complete.split("user_code=", 1)[1].split("&", 1)[0]
        except Exception:
            user_code = ""

    log(f"open device url: {verification_uri_complete}")
    try:
        page.get(verification_uri_complete, timeout=60)
    except TypeError:
        page.get(verification_uri_complete)
    _sleep(1.0)

    deadline = time.time() + timeout_sec
    phase = "device"
    login_attempts = 0
    last_url = ""

    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            log("stop_event set — leave browser loop")
            return

        url = _page_url(page)
        text = _visible_text(page)
        if url != last_url:
            log(f"url: {url[:180]}")
            last_url = url
            snip = _norm(text)[:160]
            if snip:
                log(f"visible: {snip}")

        # Cloudflare 封禁页：当前 Resin 出口 IP 被 x.ai 拉黑，授权页整页 blocked，
        # 状态机无从操作、只会空转到超时。这是确定性失败（换 IP 才能解），立即抛出
        # 让上层换出口节点、重启浏览器重试，不浪费剩余的 timeout。
        low_all = (text or "").lower()
        if (
            "you have been blocked" in low_all
            or "unable to access" in low_all and "security service" in low_all
            or "attention required" in low_all and "cloudflare" in low_all
        ):
            log("device page CF-BLOCKED（当前出口 IP 被封）— 需换节点重试")
            raise BrowserConfirmError("cf_blocked")

        # Done page
        if "device/done" in url or "设备已授权" in text or "device authorized" in text.lower():
            log("device done page — waiting for token poll")
            _sleep(1.5)
            continue

        if "Invalid action" in text:
            log("Invalid action — reopen device uri")
            page.get(verification_uri_complete)
            _sleep(1.2)
            phase = "device"
            continue

        # xAI occasionally shows 404/not-found on stale device links or bad redirects
        low = (text or "").lower()
        if (
            "404" in (url or "")
            or "not found" in low
            or "页面不存在" in (text or "")
            or "找不到页面" in (text or "")
            or "this page could not be found" in low
        ):
            log(f"xAI 404/not-found on {(url or '')[:120]} — reopen device uri")
            try:
                page.get(verification_uri_complete)
            except Exception as e:
                log(f"reopen device uri failed: {e}")
            _sleep(1.2)
            phase = "device"
            continue

        # Consent page — REAL click exact 允许
        if "/consent" in url or "授权 Grok Build" in text or "Authorize Grok Build" in text:
            phase = "consent"
            # Prefer real click; React needs it to set form action=allow
            if _click_exact(page, ["允许", "Allow", "Authorize", "Approve"], log, real=True):
                _sleep(2.5)
                continue
            # last resort: set action and submit
            try:
                page.run_js(
                    """
                    const f=document.querySelector('form');
                    if(!f) return;
                    let a=f.querySelector('input[name=action]');
                    if(!a){a=document.createElement('input');a.type='hidden';a.name='action';f.appendChild(a);}
                    a.value='allow';
                    const btn=[...f.querySelectorAll('button')].find(b=>((b.innerText||'').trim())==='允许'||(b.innerText||'').trim()==='Allow');
                    if(btn) btn.click(); else f.submit();
                    """
                )
                log("consent form submit via JS fallback")
                _sleep(2.5)
            except Exception as e:
                log(f"consent fallback failed: {e}")
            continue

        # Device code entry
        if page.ele("css:input[name='user_code']", timeout=0.3) and "consent" not in url:
            phase = "device"
            if user_code:
                try:
                    uc = page.ele("css:input[name='user_code']")
                    cur = (uc.value or "") if uc else ""
                    if user_code.replace("-", "") not in cur.replace("-", ""):
                        uc.clear()
                        uc.input(user_code)
                        log("filled user_code")
                except Exception:
                    pass
            if _click_exact(page, ["继续", "Continue"], log, real=False):
                _sleep(2.0)
                continue
            try:
                el = page.ele("css:button[type='submit']", timeout=0.5)
                if el:
                    el.click(by_js=True)
                    log("clicked device submit")
                    _sleep(2.0)
                    continue
            except Exception:
                pass

        # Account redirect
        if "正在重定向" in text or ("/account" in url and "sign-in" not in url):
            if _click_exact(page, ["继续", "Continue"], log, real=False):
                _sleep(2.0)
                continue

        # Cookie banner (exact labels only)
        if "全部允许" in text or "隐私偏好" in text:
            _click_exact(page, ["全部允许", "全部拒绝"], log, real=False)
            _sleep(0.5)

        # Sign-in chooser
        if "使用邮箱登录" in text or "Continue with email" in text:
            if _click_exact(page, ["使用邮箱登录", "Continue with email", "Sign in with email"], log, real=False):
                _sleep(1.5)
                phase = "email"
                continue

        # Email only step
        if page.ele("css:input[type='email']", timeout=0.3) and not page.ele(
            "css:input[type='password']", timeout=0.2
        ):
            phase = "email"
            _fill(page, "css:input[type='email']", email, log, "email")
            if _click_exact(page, ["下一步", "Next", "Continue", "继续"], log, real=False):
                _sleep(1.8)
                continue

        # Password login
        if page.ele("css:input[type='password']", timeout=0.3):
            phase = "password"
            if login_attempts >= 5:
                _sleep(1.0)
                continue
            login_attempts += 1
            log(f"login attempt {login_attempts}")
            _fill(page, "css:input[type='email']", email, log, "email")
            _wait_turnstile(page, log, 25)
            _fill(page, "css:input[type='password']", password, log, "password")
            _wait_turnstile(page, log, 12)
            # REAL click login helps form submit
            if not _click_exact(page, ["登录", "Sign in", "Log in"], log, real=True):
                try:
                    el = page.ele("css:button[type='submit']", timeout=0.5) or page.ele(
                        "css:button[data-testid='sign-in-submit']", timeout=0.5
                    )
                    if el:
                        el.click()
                        log("clicked login submit real")
                except Exception as e:
                    log(f"login submit fail: {e}")
            # wait navigation
            for _ in range(24):
                if stop_event is not None and stop_event.is_set():
                    return
                _sleep(0.5)
                if not page.ele("css:input[type='password']", timeout=0.2):
                    break
                if "sign-in" not in _page_url(page):
                    break
            continue

        _sleep(1.0)

    if stop_event is not None and stop_event.is_set():
        log("browser finished via stop_event")
        return
    log(f"browser loop ended phase={phase} login_attempts={login_attempts}")


def mint_with_browser(
    *,
    email: str,
    password: str,
    page: Any | None = None,
    proxy: str | None = None,
    headless: bool = False,
    browser_timeout_sec: float = 240.0,
    poll_log: LogFn | None = None,
    cancel: Callable[[], bool] | None = None,
    force_standalone: bool = True,
    cookies: Any | None = None,
    reuse_browser: bool = True,
    recycle_every: int = 15,
) -> dict[str, Any]:
    """Request device code, approve in browser, poll tokens.

    force_standalone=True (default): do not reuse the *register* tab.
    Mint workers may still reuse their *own* Chromium via reuse_browser.
    cookies: optional register-browser cookie list to skip re-login.
    """
    from .oauth_device import OAuthDeviceError, poll_device_token, request_device_code
    from .proxyutil import proxy_log_label, resolve_proxy, set_runtime_proxy

    log = poll_log or _noop_log
    own_browser = None
    owned = False
    work_page = None if force_standalone else page
    resolved = resolve_proxy(proxy)
    set_runtime_proxy(resolved or None)
    success = False
    try:
        last_err: BaseException | None = None
        sess = None
        for attempt in range(1, 4):
            try:
                sess = request_device_code(proxy=resolved or None)
                last_err = None
                break
            except BaseException as e:  # noqa: BLE001
                last_err = e
                log(f"request_device_code attempt {attempt}/3 failed: {e}")
                _sleep(1.5 * attempt)
        if sess is None:
            raise last_err or RuntimeError("request_device_code failed")
        log(
            f"device user_code={sess.user_code} expires_in={sess.expires_in} "
            f"proxy={proxy_log_label(resolved) or '(none)'}"
        )

        stop_event = threading.Event()
        token_box: dict[str, Any] = {}
        err_box: dict[str, BaseException] = {}

        def _poll() -> None:
            try:
                time.sleep(1)
                tr = poll_device_token(
                    sess.device_code,
                    interval=max(sess.interval, 5),
                    expires_in=min(sess.expires_in, int(browser_timeout_sec) + 60),
                    log=log,
                    cancel=cancel,
                    proxy=resolved or None,
                )
                token_box["token"] = tr
                stop_event.set()
                log("token poll SUCCESS — stop_event set")
            except BaseException as e:  # noqa: BLE001
                err_box["err"] = e
                stop_event.set()

        t = threading.Thread(target=_poll, name="oauth-poll", daemon=True)
        t.start()

        def _inject_and_open(pg) -> None:
            """在给定页面注入 cookie 并让授权页就绪（approve 内部会打开 device url）。"""
            if cookies:
                n = inject_cookies(pg, cookies, log=log)
                log(f"cookie inject count={n}")
                try:
                    url = _page_url(pg)
                    if "accounts.x.ai" not in (url or ""):
                        pg.get("https://accounts.x.ai/")
                        _sleep(0.4)
                    log(f"post-inject session url={_page_url(pg)[:120]}")
                except Exception as e:
                    log(f"post-inject check: {e}")

        # 授权：若浏览器命中的 Resin 出口 IP 被 CF 封（cf_blocked），换节点重启浏览器
        # 重试。device_code 仍有效，poll 线程照常跑，只需换一个干净 IP 重开授权页。
        # force_standalone 时才由本函数管浏览器生命周期，可安全重启；复用外部 page 时不重启。
        cur_resolved = resolved
        max_browser_tries = 3 if work_page is None else 1
        for b_try in range(1, max_browser_tries + 1):
            if stop_event.is_set():
                break
            if work_page is None:
                own_browser, work_page, owned = acquire_mint_browser(
                    proxy=cur_resolved or None,
                    headless=headless,
                    reuse=reuse_browser,
                    recycle_every=recycle_every,
                    log=log,
                )
            _inject_and_open(work_page)
            try:
                approve_device_code(
                    work_page,
                    verification_uri_complete=sess.verification_uri_complete,
                    email=email,
                    password=password,
                    user_code=sess.user_code,
                    timeout_sec=browser_timeout_sec,
                    stop_event=stop_event,
                    log=log,
                )
                break  # 正常返回（含 stop_event 触发）——授权流程走完
            except BrowserConfirmError as e:
                if "cf_blocked" in str(e) and b_try < max_browser_tries and not stop_event.is_set():
                    from .oauth_device import _rotate_resin_node
                    cur_resolved = _rotate_resin_node(cur_resolved) or cur_resolved
                    log(f"CF 封禁，换出口节点重启 mint 浏览器（第 {b_try}/{max_browser_tries - 1} 次重试）")
                    # 关掉被封 IP 的浏览器，下轮用新节点重开
                    if own_browser is not None and owned:
                        try:
                            close_standalone(own_browser)
                        except Exception:
                            pass
                    own_browser, owned, work_page = None, False, None
                    continue
                log(f"browser confirm warning: {e}")
                break

        t.join(timeout=max(browser_timeout_sec, 60) + 30)
        if "token" in token_box:
            tr = token_box["token"]
            success = True
            return {
                "access_token": tr.access_token,
                "refresh_token": tr.refresh_token,
                "id_token": tr.id_token,
                "token_type": tr.token_type,
                "expires_in": tr.expires_in,
                "user_code": sess.user_code,
            }
        if "err" in err_box:
            raise err_box["err"]
        raise OAuthDeviceError("token poll thread ended without result")
    finally:
        if own_browser is not None:
            if owned:
                close_standalone(own_browser)
            else:
                release_mint_browser(owned=False, success=success, log=log)
