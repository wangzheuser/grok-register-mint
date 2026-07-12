"""Probe free Grok 4.5 via cli-chat-proxy with a CPA access_token."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .proxyutil import resolve_proxy
from .schema import DEFAULT_BASE_URL, DEFAULT_CLIENT_HEADERS

# 与 oauth_device 一致：经 Resin 动态代理时个别出口节点会握手超时 / SSL EOF，
# 是瞬时抖动。probe 是对已导出授权的有效性验证，不能因网络抖动误判 token 无效，
# 所以网络层错误重试；HTTPError（服务端明确响应）不重试。
_NET_RETRIES = 4
_RETRY_BACKOFF = 1.2

import re as _re
import uuid as _uuid

_RESIN_NODE = _re.compile(r"(node\.)[0-9a-fA-F]{32}")


def _rotate_resin_node(proxy: str | None) -> str | None:
    """把 Resin 代理串里的 node.<uuid> 换成新随机 uuid（换出口节点），
    避免重试时死磕同一坏节点。非 Resin 格式原样返回。"""
    if not proxy:
        return proxy
    return _RESIN_NODE.sub(lambda m: m.group(1) + _uuid.uuid4().hex, proxy)


def _opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
    p = resolve_proxy(proxy)
    handlers: list[Any] = []
    if p:
        handlers.append(urllib.request.ProxyHandler({"http": p, "https": p}))
    return urllib.request.build_opener(*handlers) if handlers else urllib.request.build_opener()


def _open_with_retry(req, timeout, proxy, log: Callable[[str], None] | None = None):
    """打开请求，遇网络层瞬时错误换节点重试；HTTPError 直接抛（调用方按业务处理）。"""
    last_exc: Exception | None = None
    cur = proxy
    for attempt in range(1, _NET_RETRIES + 1):
        try:
            return _opener(cur).open(req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_exc = e
            if attempt < _NET_RETRIES:
                cur = _rotate_resin_node(cur)  # 换 Resin 出口节点
                if log:
                    log(f"probe 网络抖动，第 {attempt}/{_NET_RETRIES} 次换节点重试: {str(e)[:80]}")
                time.sleep(_RETRY_BACKOFF * attempt)
                continue
            raise
    if last_exc:
        raise last_exc


def probe_models(
    access_token: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = 30.0,
    proxy: str | None = None,
) -> dict[str, Any]:
    base = base_url.rstrip("/")
    url = f"{base}/models"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        **DEFAULT_CLIENT_HEADERS,
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with _open_with_retry(req, timeout, proxy) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            ids = [x.get("id") for x in body.get("data") or [] if isinstance(x, dict)]
            return {
                "ok": True,
                "status": getattr(resp, "status", 200),
                "model_ids": ids,
                "has_grok_45": any(i == "grok-4.5" for i in ids),
            }
    except urllib.error.HTTPError as e:
        return {
            "ok": False,
            "status": e.code,
            "error": e.read().decode("utf-8", errors="replace")[:500],
            "model_ids": [],
            "has_grok_45": False,
        }
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "status": 0,
            "error": str(e),
            "model_ids": [],
            "has_grok_45": False,
        }


def probe_mini_response(
    access_token: str,
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = 60.0,
    proxy: str | None = None,
) -> dict[str, Any]:
    base = base_url.rstrip("/")
    url = f"{base}/responses"
    payload = {
        "model": "grok-4.5",
        "stream": False,
        "input": "Reply with exactly MINT_OK",
        "reasoning": {"effort": "low"},
    }
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        **DEFAULT_CLIENT_HEADERS,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with _open_with_retry(req, timeout, proxy) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            texts: list[str] = []
            for item in body.get("output") or []:
                if item.get("type") == "message":
                    for c in item.get("content") or []:
                        if c.get("type") == "output_text":
                            texts.append(c.get("text") or "")
            return {
                "ok": True,
                "status": getattr(resp, "status", 200),
                "model": body.get("model"),
                "text": "\n".join(texts),
                "usage": body.get("usage"),
            }
    except urllib.error.HTTPError as e:
        return {
            "ok": False,
            "status": e.code,
            "error": e.read().decode("utf-8", errors="replace")[:800],
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": 0, "error": str(e)}
