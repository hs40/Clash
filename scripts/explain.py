"""F1 分流诊断工具：离线精确模拟四层规则、内嵌 Provider 与 Fake-IP 过滤，可选 --live 查 Mihomo。"""

import fnmatch
import ipaddress
import urllib.parse
from pathlib import Path

import mihomo_client
import providers
import rules_compiler
from yaml_io import REPO_ROOT, PlatformError, load_yaml_dict


class ExplainError(PlatformError):
    """分流诊断输入非法或规则加载失败。"""


def normalize_target(raw):
    """标准化用户输入（支持裸域名、URL、host:port 或 IPv4/IPv6），返回 (target, kind)。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ExplainError("目标域名或 IP 不能为空")
    text = raw.strip()
    if "://" in text:
        parsed = urllib.parse.urlsplit(text)
        host = parsed.hostname
        if not host:
            raise ExplainError("无法从 URL 提取主机名：%r" % (raw,))
        text = host
    else:
        # 剥离路径与端口（保留 IPv6）
        text = text.split("/", 1)[0].strip()
        if text.startswith("[") and "]" in text:
            text = text[1:text.index("]")]
        elif text.count(":") == 1:
            host_part, port_part = text.split(":", 1)
            if port_part.isdigit():
                text = host_part
    text = text.rstrip(".").strip()
    if not text or any(ch.isspace() for ch in text):
        raise ExplainError("非法的目标域名或 IP：%r" % (raw,))
    try:
        ip_obj = ipaddress.ip_address(text)
        return str(ip_obj), ("ipv6" if ip_obj.version == 6 else "ipv4")
    except ValueError:
        return text.lower(), "domain"


def _match_fake_ip_filter(domain, filters):
    """检查域名是否命中 Mihomo fake-ip-filter（返回命中的过滤模式或 None）。"""
    for pattern in filters or ():
        pat = str(pattern).strip().lower()
        if not pat:
            continue
        if pat.startswith("+."):
            suffix = pat[2:]
            if domain == suffix or domain.endswith("." + suffix):
                return pattern
        elif pat.startswith("."):
            if domain.endswith(pat):
                return pattern
        elif "*" in pat or "?" in pat:
            if fnmatch.fnmatchcase(domain, pat):
                return pattern
        elif domain == pat:
            return pattern
    return None


def _build_domain_provider_index(payload):
    """把 domain 类型的 Provider 列表编译为 O(1)/O(标签数) 查找索引。"""
    exact = set()
    plus_suffix = set()  # +.foo.com 匹配 foo.com 及 *.foo.com
    dot_suffix = set()   # .foo.com 匹配 *.foo.com
    for raw in payload or ():
        item = str(raw).strip().lower()
        if not item:
            continue
        if item.startswith("+."):
            plus_suffix.add(item[2:])
        elif item.startswith("."):
            dot_suffix.add(item[1:])
        else:
            exact.add(item)
    return exact, plus_suffix, dot_suffix


def _match_domain_provider(domain, index):
    exact, plus_suffix, dot_suffix = index
    if domain in exact:
        return domain
    if domain in plus_suffix:
        return "+." + domain
    parts = domain.split(".")
    for idx in range(1, len(parts)):
        suffix = ".".join(parts[idx:])
        if suffix in plus_suffix:
            return "+." + suffix
        if suffix in dot_suffix:
            return "." + suffix
    return None


def _load_layered_rules(root):
    data = load_yaml_dict(
        Path(root) / "configs" / "common" / "rules.yaml",
        unique_keys=True,
        error_cls=ExplainError,
    )
    rules_map = data.get("rules")
    if not isinstance(rules_map, dict):
        raise ExplainError("configs/common/rules.yaml 缺少 rules 映射")
    ordered = []
    for layer in rules_compiler.RULE_LAYERS:
        entries = rules_map.get(layer) or []
        sorted_items = sorted(entries, key=lambda item: item["priority"])
        for entry in sorted_items:
            ordered.append((layer, entry["priority"], entry["rule"]))
    return ordered


def _load_provider_indexes(root):
    lock = providers.load_provider_lock(root, verify_snapshots=False)
    rendered = providers.render_rule_providers(lock, root)
    indexes = {}
    for name, item in rendered.items():
        if item.get("behavior") == "domain":
            indexes[name] = ("domain", _build_domain_provider_index(item.get("payload")))
        else:
            indexes[name] = (item.get("behavior"), list(item.get("payload") or ()))
    return indexes


def _match_rule(rule, target, kind, provider_indexes):
    parts = rule.split(",")
    rule_type = parts[0]
    if rule_type == "MATCH":
        return True, parts[1], None

    value = parts[1]
    policy = parts[2]
    if kind == "domain":
        if rule_type == "DOMAIN":
            return (target == value.lower()), policy, None
        if rule_type == "DOMAIN-SUFFIX":
            suffix = value.lower().lstrip(".")
            matched = target == suffix or target.endswith("." + suffix)
            return matched, policy, None
        if rule_type == "DOMAIN-KEYWORD":
            return (value.lower() in target), policy, None
        if rule_type == "RULE-SET":
            entry = provider_indexes.get(value)
            if entry and entry[0] == "domain":
                hit = _match_domain_provider(target, entry[1])
                return (hit is not None), policy, hit
        return False, policy, None

    # IPv4 / IPv6 目标
    ip_obj = ipaddress.ip_address(target)
    if rule_type == "GEOIP" and value.lower() in ("lan", "private"):
        is_priv = bool(ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local)
        return is_priv, policy, None
    if rule_type == "IP-CIDR" and kind == "ipv4":
        try:
            net = ipaddress.ip_network(value, strict=False)
            return (ip_obj in net), policy, None
        except ValueError:
            return False, policy, None
    if rule_type == "IP-CIDR6" and kind == "ipv6":
        try:
            net = ipaddress.ip_network(value, strict=False)
            return (ip_obj in net), policy, None
        except ValueError:
            return False, policy, None
    return False, policy, None


def explain_target(
    raw_target,
    root=REPO_ROOT,
    live=False,
    mihomo_config=None,
    selected_fn=None,
):
    """诊断指定域名或 IP 的离线规则命中结果；live=True 时联动 Mihomo 解析活跃节点。"""
    root = Path(root)
    target, kind = normalize_target(raw_target)
    dns_data = load_yaml_dict(
        root / "configs" / "common" / "dns.yaml",
        unique_keys=True,
        error_cls=ExplainError,
    )
    dns = dns_data.get("dns") or {}
    fake_ip_filter = None
    if kind == "domain":
        fake_ip_filter = _match_fake_ip_filter(target, dns.get("fake-ip-filter"))

    layered_rules = _load_layered_rules(root)
    provider_indexes = _load_provider_indexes(root)

    geoip_notes = []
    matched_result = None
    for layer, priority, rule in layered_rules:
        if rule.startswith("GEOIP,") and not rule.lower().startswith(("geoip,lan,", "geoip,private,")):
            geoip_notes.append(rule)
            continue
        hit, policy, provider_hit = _match_rule(rule, target, kind, provider_indexes)
        if hit:
            matched_result = {
                "target": target,
                "kind": kind,
                "layer": layer,
                "priority": priority,
                "rule": rule,
                "policy": policy,
                "provider_match": provider_hit,
                "fake_ip": (fake_ip_filter is None) if kind == "domain" else False,
                "fake_ip_filter": fake_ip_filter,
                "geoip_skipped": geoip_notes,
            }
            break

    if matched_result is None:
        raise ExplainError("规则表中未命中任何规则（缺少 MATCH 兜底）")

    if live:
        policy = matched_result["policy"]
        if policy in rules_compiler.BUILTIN_POLICIES:
            matched_result["live"] = {
                "policy": policy,
                "node": policy,
                "path": [policy],
            }
        else:
            try:
                resolver = selected_fn or mihomo_client.selected_proxy_name
                live_info = resolver(mihomo_config or {}, start_group=policy)
                matched_result["live"] = {
                    "policy": policy,
                    "node": live_info.get("name"),
                    "type": live_info.get("type"),
                    "path": list(live_info.get("path") or []),
                }
            except Exception as exc:
                matched_result["live"] = {"policy": policy, "error": str(exc)}
    return matched_result


def render_explain(result):
    """格式化为人类可读的中文诊断报告。"""
    lines = [
        "目标：%s（%s）" % (result["target"], result["kind"]),
        "命中规则层：%s（priority=%s）" % (result["layer"], result["priority"]),
        "命中规则：%s" % result["rule"],
    ]
    if result.get("provider_match"):
        lines.append("Provider 命中条目：%s" % result["provider_match"])
    lines.append("最终策略：%s" % result["policy"])
    if result["kind"] == "domain":
        if result["fake_ip"]:
            lines.append("Fake-IP：启用（将分配 198.18.0.0/16 虚拟 IP）")
        else:
            lines.append("Fake-IP：绕过（命中 fake-ip-filter：%s）" % result["fake_ip_filter"])
    if result.get("geoip_skipped"):
        lines.append(
            "说明：离线模式跳过运行时 GeoIP 规则（%s），若目标 IP 属于对应地区运行时可能先命中该规则"
            % "、".join(result["geoip_skipped"])
        )
    live = result.get("live")
    if isinstance(live, dict):
        if live.get("error"):
            lines.append("实时节点：查询失败（%s）" % live["error"])
        else:
            chain = " → ".join(live.get("path") or [])
            lines.append("实时活跃节点：%s（链路：%s）" % (live.get("node"), chain))
    return "\n".join(lines)
