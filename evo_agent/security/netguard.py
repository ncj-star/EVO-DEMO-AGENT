"""网络出口限制：协议白名单、私网地址拒绝、重定向逐跳复查。

@author: ncj
@date: 2026/08/01
@description: 远程 URL 访问前校验：仅允许 http/https；默认拒绝私网/回环/链路
    本地地址（防 SSRF）；重定向最多 N 跳且每跳重新校验。DNS 解析结果全部检查。
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, Optional, Tuple

from evo_agent import errors

logger = logging.getLogger("evo.security.netguard")

ALLOWED_SCHEMES = ("http", "https")

# 私网/保留地址判定集合
_PRIVATE_PREFIXES = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_private_ip(ip_str: str) -> bool:
    """判断 IP 是否私网/保留地址。"""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True  # 无法解析的 IP 一律拒绝
    if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
        return True
    return any(addr in net for net in _PRIVATE_PREFIXES)


def validate_url(url: str, *, allow_private: bool = False) -> str:
    """校验 URL 协议与目标地址（含 DNS 全解析检查）。

    参数:
        url: 目标 URL
        allow_private: 是否允许私网地址（默认拒绝）
    返回:
        规范化 URL
    异常:
        EvoError(permission.network_restricted): 协议/地址受限
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise errors.permission_error(
            errors.E_PERMISSION_NETWORK, f"协议受限: {parsed.scheme or '空'}（仅允许 http/https）")
    if not parsed.hostname:
        raise errors.permission_error(errors.E_PERMISSION_NETWORK, "URL 缺少主机名")
    if not allow_private:
        try:
            infos = socket.getaddrinfo(parsed.hostname, parsed.port or 80, proto=socket.IPPROTO_TCP)
        except socket.gaierror as exc:
            raise errors.permission_error(errors.E_PERMISSION_NETWORK,
                                          f"无法解析主机: {parsed.hostname}") from exc
        seen = set()
        for info in infos:
            ip = info[4][0]
            if ip in seen:
                continue
            seen.add(ip)
            if _is_private_ip(ip):
                raise errors.permission_error(
                    errors.E_PERMISSION_NETWORK,
                    f"目标地址受限（私网/保留地址）: {parsed.hostname} -> {ip}")
    return url


class SafeUrlOpener(urllib.request.OpenerDirector):
    """带逐跳校验的 URL 打开器。"""

    def __init__(self, max_redirects: int, allow_private: bool) -> None:
        super().__init__()
        self._max_redirects = max_redirects
        self._allow_private = allow_private
        self.add_handler(urllib.request.HTTPHandler())
        self.add_handler(urllib.request.HTTPSHandler())

    def open_with_check(self, url: str, timeout: float) -> Tuple[object, str]:
        """打开 URL：每跳（含重定向）都执行地址校验。

        返回:
            (response, final_url)
        """
        current = validate_url(url, allow_private=self._allow_private)
        redirects = 0
        response = None
        while True:
            req = urllib.request.Request(current, headers={"User-Agent": "evo-agent/0.1"})
            response = self.open(req, timeout=timeout)
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                if not location:
                    break
                redirects += 1
                if redirects > self._max_redirects:
                    raise errors.permission_error(
                        errors.E_PERMISSION_NETWORK, f"重定向超过上限({self._max_redirects})")
                current = validate_url(urllib.parse.urljoin(current, location),
                                       allow_private=self._allow_private)
                continue
            break
        return response, current


def safe_get(url: str, *, timeout: float = 10.0, max_redirects: int = 3,
             allow_private: bool = False, headers: Optional[Dict[str, str]] = None) -> Tuple[str, str]:
    """安全 GET 请求。

    参数:
        url: 目标 URL
        timeout: 超时秒数
        max_redirects: 最大重定向数
        allow_private: 是否允许私网
        headers: 附加请求头
    返回:
        (响应文本, 最终 URL)
    异常:
        EvoError(permission.network_restricted / timeout.network): 受限或超时
    """
    opener = SafeUrlOpener(max_redirects, allow_private)
    try:
        response, final_url = opener.open_with_check(url, timeout)
    except urllib.error.HTTPError as exc:
        raise errors.mcp_error(errors.E_TOOL_EXECUTION, f"HTTP 错误: {exc.code} {url}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError) or isinstance(exc.reason, socket.timeout):
            raise errors.mcp_error(errors.E_TIMEOUT_NETWORK, f"请求超时: {url}") from exc
        raise errors.mcp_error(errors.E_TOOL_EXECUTION, f"请求失败: {url} ({exc.reason})") from exc
    with response:
        body = response.read().decode("utf-8", errors="replace")
    return body[:20000], final_url
