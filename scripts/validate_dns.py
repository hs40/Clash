"""ENG-03 DNS 基线校验（从 build.py 抽离的独立校验模块）。"""

import ipaddress
import re
import urllib.parse

from yaml_io import PlatformError

DNS_REQUIRED_KEYS = (
    "enable",
    "listen",
    "ipv6",
    "enhanced-mode",
    "fake-ip-range",
    "fake-ip-filter",
    "default-nameserver",
    "nameserver",
    "proxy-server-nameserver",
    "fallback",
    "fallback-filter",
)

DNS_SERVER_KEYS = (
    "default-nameserver",
    "nameserver",
    "proxy-server-nameserver",
    "fallback",
)


def _dns_error(detail, error_cls):
    raise error_cls("dns：" + detail)


def _validate_dns_list(dns, key, error_cls, ip_only=False):
    value = dns.get(key)
    if not isinstance(value, list) or not value:
        _dns_error("%s 必须是非空列表" % key, error_cls)
    seen = set()
    for item in value:
        if not isinstance(item, str) or not item or item != item.strip():
            _dns_error("%s 的条目必须是非空字符串" % key, error_cls)
        if item in seen:
            _dns_error("%s 存在重复条目：%r" % (key, item), error_cls)
        if "::" in item or item.startswith("["):
            _dns_error("%s 不得包含 IPv6 地址：%r" % (key, item), error_cls)
        if ip_only:
            try:
                address = ipaddress.ip_address(item)
            except ValueError:
                _dns_error("%s 必须是 IPv4 地址：%r" % (key, item), error_cls)
            if address.version != 4:
                _dns_error("%s 必须是 IPv4 地址：%r" % (key, item), error_cls)
        seen.add(item)
    return value


def _parse_dns_listen(value, error_cls):
    if not isinstance(value, str) or value.count(":") != 1:
        _dns_error("listen 必须是 IPv4:端口 形式", error_cls)
    host, port_text = value.split(":")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        _dns_error("listen 的主机必须是 IPv4 地址：%r" % host, error_cls)
    if address.version != 4:
        _dns_error("listen 的主机必须是 IPv4 地址：%r" % host, error_cls)
    if not re.fullmatch(r"[0-9]+", port_text):
        _dns_error("listen 的端口必须是整数", error_cls)
    port = int(port_text)
    if not 1 <= port <= 65535:
        _dns_error("listen 的端口必须在 1-65535 之间", error_cls)
    return host, port


def _extract_server_host_port(server):
    """解析 Mihomo DNS 服务器条目中的 (host, port)，不误判子串。"""
    base = server.split("#", 1)[0].strip()
    if "://" in base:
        parsed = urllib.parse.urlparse(base)
        host = parsed.hostname
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port is None:
            scheme = (parsed.scheme or "").lower()
            if scheme in ("https", "h3"):
                port = 443
            elif scheme in ("tls", "quic"):
                port = 853
            elif scheme in ("udp", "tcp"):
                port = 53
        return host, port
    # 裸 host 或 host:port
    if base.count(":") == 1:
        host, port_text = base.split(":", 1)
        if re.fullmatch(r"[0-9]+", port_text):
            return host, int(port_text)
    return base, 53


def _is_dns_self_reference(server, host, port):
    """精确检查 DNS 上游是否指向自身监听地址，避免 1053 误匹配 10530 或漏判隐式 53。"""
    srv_host, srv_port = _extract_server_host_port(server)
    if not srv_host or srv_port != port:
        return False
    srv_host = srv_host.lower()
    self_hosts = {host.lower()}
    if host == "0.0.0.0":
        self_hosts |= {"127.0.0.1", "localhost"}
    return srv_host in self_hosts


def validate_dns(dns, group_names=None, error_cls=PlatformError):
    """校验 ENG-03 的 DNS 基线，返回原字典。"""
    if not isinstance(dns, dict):
        _dns_error("必须是映射", error_cls)
    missing = [key for key in DNS_REQUIRED_KEYS if key not in dns]
    if missing:
        _dns_error("缺少键：%s" % ", ".join(missing), error_cls)
    if dns["enable"] is not True:
        _dns_error("enable 必须为 true", error_cls)
    if dns["ipv6"] is not False:
        _dns_error("ipv6 必须为 false（IPv4-only 基线）", error_cls)
    if dns["enhanced-mode"] != "fake-ip":
        _dns_error("enhanced-mode 必须为 fake-ip", error_cls)
    host, port = _parse_dns_listen(dns["listen"], error_cls)

    fake_range = dns["fake-ip-range"]
    if not isinstance(fake_range, str):
        _dns_error("fake-ip-range 必须是字符串", error_cls)
    try:
        network = ipaddress.ip_network(fake_range, strict=False)
    except ValueError:
        _dns_error("fake-ip-range 不是合法网段：%r" % fake_range, error_cls)
    if network.version != 4:
        _dns_error("fake-ip-range 必须是 IPv4 网段", error_cls)
    if not 8 <= network.prefixlen <= 30:
        _dns_error("fake-ip-range 的前缀长度必须在 8-30 之间", error_cls)

    filters = dns["fake-ip-filter"]
    if not isinstance(filters, list) or not filters:
        _dns_error("fake-ip-filter 必须是非空列表", error_cls)
    if any(not isinstance(item, str) or not item or item != item.strip() for item in filters):
        _dns_error("fake-ip-filter 的条目必须是非空字符串", error_cls)
    if len(set(filters)) != len(filters):
        _dns_error("fake-ip-filter 存在重复条目", error_cls)

    for key in DNS_SERVER_KEYS:
        _validate_dns_list(dns, key, error_cls, ip_only=(key == "default-nameserver"))

    overlap = set(dns["nameserver"]) & set(dns["fallback"])
    if overlap:
        _dns_error("nameserver 与 fallback 不能重叠：%s" % ", ".join(sorted(overlap)), error_cls)

    valid_groups = set(group_names) if group_names is not None else None
    for key in DNS_SERVER_KEYS:
        for server in dns[key]:
            if _is_dns_self_reference(server, host, port):
                _dns_error("%s 指向 DNS 自身监听地址，存在转发循环：%r" % (key, server), error_cls)
            if valid_groups is not None and "#" in server:
                proxy_ref = server.split("#", 1)[1].split("&", 1)[0].strip()
                if proxy_ref and proxy_ref not in valid_groups and proxy_ref != "DIRECT":
                    _dns_error(
                        "%s 引用了不存在的策略组 %r：%r" % (key, proxy_ref, server),
                        error_cls,
                    )

    fallback_filter = dns["fallback-filter"]
    if not isinstance(fallback_filter, dict):
        _dns_error("fallback-filter 必须是映射", error_cls)
    if fallback_filter.get("geoip") is not True:
        _dns_error("fallback-filter.geoip 必须为 true", error_cls)
    geoip_code = fallback_filter.get("geoip-code")
    if not isinstance(geoip_code, str) or geoip_code.upper() != "CN":
        _dns_error("fallback-filter.geoip-code 必须为 CN", error_cls)

    return dns
