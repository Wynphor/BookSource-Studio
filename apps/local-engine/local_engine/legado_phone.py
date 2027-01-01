"""Phone Legado verification helpers: offline JSON QR, LAN URL QR, and direct Web Service push."""

from __future__ import annotations

import base64
import io
import ipaddress
import json
import socket
import time
from typing import Any
from urllib.parse import quote

import httpx
import segno

OFFLINE_QR_MAX_BYTES = 1800


def _is_fake_ip_tun(addr: ipaddress.IPv4Address) -> bool:
    """Detect Clash/proxy TUN Fake-IP benchmark range (198.18.0.0/15)."""
    return addr in ipaddress.IPv4Network("198.18.0.0/15")


def filter_and_sort_lan_ips(raw_ips: list[str]) -> list[str]:
    """Filter out loopback/link-local/Fake-IP addresses and prioritize physical LAN ranges."""
    seen: set[str] = set()
    preferred: list[str] = []
    secondary: list[str] = []
    for raw in raw_ips:
        text = str(raw).strip()
        if not text or text in seen:
            continue
        try:
            addr = ipaddress.ip_address(text)
        except ValueError:
            continue
        if not isinstance(addr, ipaddress.IPv4Address):
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            continue
        if _is_fake_ip_tun(addr):
            continue
        seen.add(text)
        if text.startswith(("192.168.", "10.")):
            preferred.append(text)
        else:
            secondary.append(text)
    return preferred + secondary


def detect_lan_ipv4_candidates() -> list[str]:
    """Return usable local IPv4 addresses sorted with physical LAN subnets first."""
    found: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if isinstance(ip, str):
                found.append(ip)
    except OSError:
        pass
    return filter_and_sort_lan_ips(found)


def make_qr_svg_data_uri(payload: str, *, error: str = "l", scale: int = 5, border: int = 2) -> str:
    """Render payload as a crisp inline SVG data URI QR code."""
    qr = segno.make(payload, error=error)
    buf = io.BytesIO()
    qr.save(buf, kind="svg", xmldecl=False, scale=scale, border=border, dark="#111111", light="#ffffff")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def build_share_payload(
    legado_json_str: str,
    *,
    project_id: str,
    port: int,
    host_bound: str,
    override_lan_ip: str | None = None,
) -> dict[str, Any]:
    """Build offline JSON QR + LAN network URL + legado:// one-click import payloads."""
    parsed = json.loads(legado_json_str)
    minified_str = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    minified_bytes = len(minified_str.encode("utf-8"))

    offline_qr_ready = minified_bytes <= OFFLINE_QR_MAX_BYTES
    offline_qr_svg: str | None = None
    if offline_qr_ready:
        offline_qr_svg = make_qr_svg_data_uri(minified_str, error="l", scale=4, border=2)

    lan_candidates = detect_lan_ipv4_candidates()
    clean_override = (override_lan_ip or "").strip()
    if clean_override:
        selected_ip = clean_override
    elif lan_candidates:
        selected_ip = lan_candidates[0]
    else:
        selected_ip = "127.0.0.1"

    lan_json_url = f"http://{selected_ip}:{port}/api/projects/{project_id}/legado.json"
    legado_import_url = f"legado://import/bookSource?src={quote(lan_json_url, safe='')}"
    lan_url_qr_svg = make_qr_svg_data_uri(lan_json_url, error="m", scale=5, border=2)
    legado_import_qr_svg = make_qr_svg_data_uri(legado_import_url, error="m", scale=5, border=2)
    lan_listening = host_bound in ("0.0.0.0", "::")

    return {
        "minifiedBytes": minified_bytes,
        "offlineQrMaxBytes": OFFLINE_QR_MAX_BYTES,
        "offlineQrReady": offline_qr_ready,
        "offlineQrSvg": offline_qr_svg,
        "minifiedJson": minified_str,
        "lanIpCandidates": lan_candidates,
        "selectedLanIp": selected_ip,
        "lanListening": lan_listening,
        "lanJsonUrl": lan_json_url,
        "legadoImportUrl": legado_import_url,
        "lanUrlQrSvg": lan_url_qr_svg,
        "legadoImportQrSvg": legado_import_qr_svg,
        "recommendedMode": "offline_qr" if offline_qr_ready else "lan_url_qr",
    }


def _normalize_web_url(web_url: str) -> str:
    base = web_url.strip().rstrip("/")
    if not base:
        return ""
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    return base


def _auth_headers(token: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    clean = token.strip()
    if clean:
        headers["X-Legado-Token"] = clean
    return headers


def _check_legado_response(resp: httpx.Response) -> tuple[bool, Any, str | None]:
    if resp.status_code >= 400:
        return False, None, f"HTTP {resp.status_code}: {resp.text[:200]}"
    try:
        payload = resp.json()
    except Exception:
        return True, resp.text, None
    if isinstance(payload, dict) and payload.get("isSuccess") is False:
        return False, payload, str(payload.get("errorMsg") or "Legado returned isSuccess=false")
    data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    return True, data, None


async def test_legado_web(web_url: str, *, token: str = "", timeout: float = 8.0) -> dict[str, Any]:
    """Ping phone Legado's built-in Web Service (trust_env=False to bypass PC proxy)."""
    base = _normalize_web_url(web_url)
    if not base:
        return {"ok": False, "error": "请先填写手机 Legado Web 服务地址（例如 http://192.168.1.10:1122）"}
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.get(f"{base}/getBookSources", headers=_auth_headers(token))
            ok, data, err = _check_legado_response(resp)
            latency_ms = int((time.monotonic() - t0) * 1000)
            if ok:
                count = len(data) if isinstance(data, list) else None
                return {"ok": True, "latencyMs": latency_ms, "sourceCount": count}
            return {"ok": False, "latencyMs": latency_ms, "error": err}
    except Exception as exc:
        return {"ok": False, "error": f"无法连接手机 Legado（请确认同 Wi-Fi 且已开启 Web 服务）：{exc}"}


async def push_to_legado_web(
    web_url: str,
    legado_json_str: str,
    *,
    token: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Push exported Legado JSON directly to phone Legado via POST /saveBookSources."""
    base = _normalize_web_url(web_url)
    if not base:
        return {"ok": False, "error": "请先在设置中填写手机 Legado Web 服务地址"}
    try:
        parsed = json.loads(legado_json_str)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"Invalid Legado JSON: {exc}"}
    sources = parsed if isinstance(parsed, list) else [parsed]
    if not sources or not isinstance(sources[0], dict):
        return {"ok": False, "error": "Legado JSON must contain a book source object"}
    source_name = str(sources[0].get("bookSourceName") or "")

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.post(
                f"{base}/saveBookSources",
                headers=_auth_headers(token),
                json=sources,
            )
            ok, _data, err = _check_legado_response(resp)
            latency_ms = int((time.monotonic() - t0) * 1000)
            return {
                "ok": ok,
                "latencyMs": latency_ms,
                "sourceName": source_name,
                "error": err,
            }
    except Exception as exc:
        return {
            "ok": False,
            "latencyMs": int((time.monotonic() - t0) * 1000),
            "sourceName": source_name,
            "error": f"推送失败（请确认手机与电脑同 Wi-Fi 且 Legado Web 服务已开启）：{exc}",
        }
