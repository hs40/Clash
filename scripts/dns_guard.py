"""Windows DNS 泄漏护栏：阻断除 192.168.2.10 外对 192.168.2.0/24:53 的直连。

用法（--apply / --remove 需要管理员 PowerShell）：
    py scripts/dns_guard.py --check
    py scripts/dns_guard.py --apply
    py scripts/dns_guard.py --remove
"""

import argparse
import ctypes
import ipaddress
import json
import os
import sys

import win_ps
from yaml_io import PlatformError

RULE_GROUP = "Clash DNS Guard"
RULE_PREFIX = "Clash DNS Guard - Block LAN DNS"
PROTOCOLS = ("UDP", "TCP")

LAN_CIDR = "192.168.2.0/24"
ALLOWED_RESOLVER = "192.168.2.10/32"

# 192.168.2.0/24 排除 192.168.2.10/32（保留 OpenClash 旁路由直连 DNS）
REMOTE_ADDRESSES = tuple(
    str(net)
    for net in sorted(
        ipaddress.ip_network(LAN_CIDR).address_exclude(
            ipaddress.ip_network(ALLOWED_RESOLVER)
        ),
        key=lambda net: net.network_address,
    )
)
REMOTE_ADDRESS = ",".join(REMOTE_ADDRESSES)
REMOTE_PORT = 53
_WILDCARD_CHARS = ("*", "?", "[")


class DnsGuardError(PlatformError):
    """防火墙查询或配置失败。"""


def rule_name(protocol):
    proto = protocol.upper()
    if proto not in PROTOCOLS:
        raise ValueError("不支持的协议：%r" % (protocol,))
    return "%s (%s)" % (RULE_PREFIX, proto)


def rule_spec(protocol):
    proto = protocol.upper()
    if proto not in PROTOCOLS:
        raise ValueError("不支持的协议：%r" % (protocol,))
    return {
        "DisplayName": rule_name(proto),
        "Group": RULE_GROUP,
        "Direction": "Outbound",
        "Action": "Block",
        "Protocol": proto,
        "RemoteAddress": REMOTE_ADDRESS,
        "RemotePort": str(REMOTE_PORT),
        "Profile": "Any",
        "Enabled": True,
    }


STATUS_SCRIPT = """
$ErrorActionPreference = 'Stop'
Get-NetFirewallProfile | Out-Null
$rules = @(Get-NetFirewallRule -DisplayName 'Clash DNS Guard*' -ErrorAction SilentlyContinue | ForEach-Object {
    $port = $_ | Get-NetFirewallPortFilter
    $addr = $_ | Get-NetFirewallAddressFilter
    [pscustomobject]@{
        DisplayName = $_.DisplayName
        Enabled = $_.Enabled.ToString()
        Direction = $_.Direction.ToString()
        Action = $_.Action.ToString()
        Protocol = $port.Protocol
        RemoteAddress = ($addr.RemoteAddress -join ',')
        RemotePort = ($port.RemotePort -join ',')
        Profile = $_.Profile.ToString()
    }
})
$rules | ConvertTo-Json -Compress
"""


def _run_powershell(script):
    return win_ps.default_powershell(script, error_cls=DnsGuardError)


def list_rules(runner=None):
    run = runner or _run_powershell
    output = run(STATUS_SCRIPT)
    data = win_ps.parse_json_list(output, error_cls=DnsGuardError)
    return [item for item in data if isinstance(item, dict) and item.get("DisplayName")]


def _text(value):
    return str(value).strip()


def _normalize_address(value):
    try:
        return str(ipaddress.ip_network(value.strip(), strict=False))
    except ValueError:
        return value.strip()


def _address_set(value):
    return {_normalize_address(part) for part in _text(value).split(",") if part.strip()}


def is_expected(rule, protocol):
    spec = rule_spec(protocol)
    return (
        _text(rule.get("DisplayName")) == spec["DisplayName"]
        and _text(rule.get("Enabled")).lower() == "true"
        and _text(rule.get("Direction")).lower() == "outbound"
        and _text(rule.get("Action")).lower() == "block"
        and _text(rule.get("Protocol")).upper() == spec["Protocol"]
        and _address_set(rule.get("RemoteAddress")) == set(REMOTE_ADDRESSES)
        and _text(rule.get("RemotePort")) == spec["RemotePort"]
        and _text(rule.get("Profile")).lower() == "any"
    )


def check_status(runner=None, rules=None):
    """聚合 UDP/TCP 两条护栏规则的状态，供 CLI 与 platform_windows 共用。"""
    rule_items = list_rules(runner=runner) if rules is None else list(rules)
    by_name = {rule.get("DisplayName"): rule for rule in rule_items}
    status = {
        protocol: is_expected(by_name.get(rule_name(protocol), {}), protocol)
        for protocol in PROTOCOLS
    }
    return {"rules": rule_items, "ok": all(status.values()), "status": status}


def build_new_rule_script(protocol):
    spec = rule_spec(protocol)
    return (
        "New-NetFirewallRule -DisplayName %s -Group %s -Direction Outbound "
        "-Action Block -Protocol %s -RemoteAddress %s -RemotePort %s "
        "-Profile Any -Enabled True -Description %s"
        % (
            win_ps.ps_quote(spec["DisplayName"]),
            win_ps.ps_quote(spec["Group"]),
            spec["Protocol"],
            spec["RemoteAddress"],
            spec["RemotePort"],
            win_ps.ps_quote("Clash DNS Guard: block direct LAN DNS to prevent TUN bypass"),
        )
    )


def build_remove_script(name):
    if not isinstance(name, str) or not name.startswith(RULE_PREFIX):
        raise ValueError("拒绝删除非 Clash DNS Guard 规则：%r" % (name,))
    if any(ch in name for ch in _WILDCARD_CHARS):
        raise ValueError("规则名不得包含通配符：%r" % (name,))
    return "Remove-NetFirewallRule -DisplayName %s -ErrorAction SilentlyContinue" % win_ps.ps_quote(name)


def apply(runner=None):
    run = runner or _run_powershell
    existing = {rule.get("DisplayName"): rule for rule in list_rules(runner=run)}
    created = []
    skipped = []
    try:
        for protocol in PROTOCOLS:
            name = rule_name(protocol)
            current = existing.get(name)
            if current is not None and is_expected(current, protocol):
                skipped.append(protocol)
                continue
            if current is not None:
                run(build_remove_script(name))
            run(build_new_rule_script(protocol))
            created.append(protocol)
    except Exception:
        for protocol in created:
            try:
                run(build_remove_script(rule_name(protocol)))
            except Exception:
                pass
        raise
    return {"created": created, "skipped": skipped}


def remove(runner=None):
    run = runner or _run_powershell
    removed = []
    for protocol in PROTOCOLS:
        run(build_remove_script(rule_name(protocol)))
        removed.append(protocol)
    return removed


def is_admin():
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Windows DNS 泄漏护栏（阻断 LAN 53，保留 TUN DNS）")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="只读检查（默认）")
    action.add_argument("--apply", action="store_true", help="创建/修复两条出站阻断规则")
    action.add_argument("--remove", action="store_true", help="删除两条规则，恢复原状")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")
    args = parser.parse_args(argv)

    try:
        if args.apply:
            if not is_admin():
                raise DnsGuardError("需要管理员权限；请用管理员 PowerShell 或双击管理员脚本")
            result = apply()
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print("已创建/修复：%s；已存在：%s" % (result["created"], result["skipped"]))
            return 0
        if args.remove:
            if not is_admin():
                raise DnsGuardError("需要管理员权限；请用管理员 PowerShell 或双击管理员脚本")
            result = remove()
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print("已删除：%s" % result)
            return 0

        result = check_status()
        status = result["status"]
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            for protocol in PROTOCOLS:
                print("%s: %s" % (protocol, "OK" if status[protocol] else "MISSING/INVALID"))
            print("overall: %s" % ("OK" if result["ok"] else "NOT READY"))
        return 0 if result["ok"] else 1
    except (DnsGuardError, ValueError) as exc:
        print("DNS guard failed: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
