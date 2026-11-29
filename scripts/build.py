"""Clash 配置构建器：把公共配置与平台配置合并成一份 Mihomo 配置。

用法：
    py scripts/build.py --platform all [--out dist]

合并契约见 docs/REQUIREMENTS.md §11：顶层浅合并，每个顶层键只有一个所有者；
白名单之外的键、公共与平台重复定义的键、同一文件内的重复键都会让构建失败。
"""

import sys
from pathlib import Path
from types import MappingProxyType

import yaml

from icons import IconError, load_icon
from providers import (
    ProviderError,
    load_provider_lock,
    render_rule_providers,
)
from regions import REGION_GROUPS, classify_node
from rules_compiler import (
    BUILTIN_POLICIES,
    RULE_LAYERS,
    RULE_TYPES,
    compile_rules as _compile_rules,
)
from validate_dns import (
    DNS_REQUIRED_KEYS,
    DNS_SERVER_KEYS,
    validate_dns as _validate_dns,
)
from yaml_io import (
    REPO_ROOT,
    PlatformError,
    load_yaml_dict,
)

# 公共配置的加载顺序即合并顺序，必须稳定。
COMMON_SOURCES = (
    "general.yaml",
    "proxies.yaml",
    "proxy-groups.yaml",
    "dns.yaml",
    "rules.yaml",
)

# 公共源文件允许的顶层键（不含由 providers/lock.yaml 自动生成的 rule-providers）。
COMMON_SOURCE_KEYS = (
    "mode",
    "log-level",
    "ipv6",
    "proxies",
    "proxy-groups",
    "dns",
    "rules",
)

# 公共配置最终必须具备的顶层键。
COMMON_KEYS = COMMON_SOURCE_KEYS + ("rule-providers",)

# 每个平台独占的顶层键（docs/REQUIREMENTS.md §11）。
PLATFORM_KEYS = MappingProxyType(
    {
        "windows": ("mixed-port", "allow-lan", "tun"),
        "openclash": ("port", "allow-lan", "bind-address"),
    }
)

# 输出键的固定顺序：相同输入必须产生字节一致的输出（§11 约束 5）。
KEY_ORDER = (
    "mode",
    "log-level",
    "ipv6",
    "mixed-port",
    "port",
    "allow-lan",
    "bind-address",
    "tun",
    "dns",
    "rule-providers",
    "proxies",
    "proxy-groups",
    "rules",
)

# 策略组源文件允许的键；include 与 icon 是构建期指令，不会原样进入最终产物（ENG-01）。
GROUP_SOURCE_KEYS = (
    "name",
    "type",
    "url",
    "interval",
    "tolerance",
    "proxies",
    "include",
    "icon",
)

# 支持的策略组类型：需要测速的组必须声明 url（构建期校验）。
GROUP_TYPES = ("select", "url-test", "fallback", "load-balance")
URL_TEST_TYPES = ("url-test", "fallback", "load-balance")

# 策略组输出键的固定顺序。
GROUP_OUTPUT_KEYS = ("name", "type", "url", "interval", "tolerance")

# 地区组没有节点时使用的兜底策略组（项目负责人 2026-11-10 确认）。
EMPTY_REGION_FALLBACK = "自动选择"


class ConfigError(PlatformError):
    """配置不满足合并契约或无法解析。"""


def load_yaml_file(path):
    """读取 YAML 文件，任何解析问题都转换为带文件名的 ConfigError。"""
    return load_yaml_dict(path, unique_keys=True, error_cls=ConfigError)


def compile_rules(rules, group_names, provider_names=()):
    return _compile_rules(rules, group_names, provider_names=provider_names, error_cls=ConfigError)


def validate_dns(dns, group_names=None):
    return _validate_dns(dns, group_names=group_names, error_cls=ConfigError)


def _is_plain_int(value):
    return not isinstance(value, bool) and isinstance(value, int)


def _merge_source(merged, owners, path, allowed_keys, forbid_rule_providers=False):
    data = load_yaml_file(path)
    for key in data:
        if forbid_rule_providers and key == "rule-providers":
            raise ConfigError(
                "rule-providers 由 providers/lock.yaml 生成，不得在公共配置中定义"
            )
        if key not in allowed_keys:
            raise ConfigError(
                "%s：未登记的顶层键 %r（允许：%s）"
                % (path, key, ", ".join(allowed_keys))
            )
        if key in merged:
            raise ConfigError(
                "顶层键 %r 重复定义：%s 与 %s" % (key, owners[key], path)
            )
        merged[key] = data[key]
        owners[key] = path


def _proxy_names(proxies, path):
    """校验节点列表并返回名称序列，名称必须非空且唯一。"""
    if not isinstance(proxies, list) or not proxies:
        raise ConfigError("%s：proxies 必须是非空列表" % path)
    names = []
    for index, proxy in enumerate(proxies, start=1):
        if not isinstance(proxy, dict):
            raise ConfigError("%s：第 %d 个节点必须是映射" % (path, index))
        name = proxy.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError("%s：第 %d 个节点缺少非空 name" % (path, index))
        if name in names:
            raise ConfigError("%s：节点名称重复：%r" % (path, name))
        names.append(name)
    return names


def _validate_group_health_check(group, name, path):
    """测速型策略组必须声明 url；select 组不得携带 url；tolerance 只用于 url-test。"""
    group_type = group["type"]
    url = group.get("url")
    if group_type in URL_TEST_TYPES:
        if not isinstance(url, str) or not url.startswith(("http://", "https://")) or len(url) <= 8:
            raise ConfigError(
                "%s：策略组 %r 类型为 %s，必须声明 http(s) url"
                % (path, name, group_type)
            )
    elif url is not None:
        raise ConfigError(
            "%s：策略组 %r 为 %s，不应声明 url" % (path, name, group_type)
        )
    interval = group.get("interval")
    if interval is not None and (not _is_plain_int(interval) or interval <= 0):
        raise ConfigError("%s：策略组 %r 的 interval 必须是正整数" % (path, name))
    tolerance = group.get("tolerance")
    if tolerance is not None:
        if not _is_plain_int(tolerance) or tolerance < 0:
            raise ConfigError("%s：策略组 %r 的 tolerance 必须是非负整数" % (path, name))
        if group_type != "url-test":
            raise ConfigError(
                "%s：策略组 %r 的 tolerance 只用于 url-test" % (path, name)
            )


def _validate_groups(groups, proxy_names, path):
    """校验策略组外壳：名称唯一、键已登记、不与节点重名。"""
    if not isinstance(groups, list) or not groups:
        raise ConfigError("%s：proxy-groups 必须是非空列表" % path)
    names = []
    for index, group in enumerate(groups, start=1):
        if not isinstance(group, dict):
            raise ConfigError("%s：第 %d 个策略组必须是映射" % (path, index))
        name = group.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError("%s：第 %d 个策略组缺少非空 name" % (path, index))
        if name in names:
            raise ConfigError("%s：策略组名称重复：%r" % (path, name))
        if name in proxy_names:
            raise ConfigError("%s：策略组与节点重名：%r" % (path, name))
        group_type = group.get("type")
        if not isinstance(group_type, str) or not group_type:
            raise ConfigError("%s：策略组 %r 缺少 type" % (path, name))
        if group_type not in GROUP_TYPES:
            raise ConfigError(
                "%s：策略组 %r 的类型不受支持：%r（可用：%s）"
                % (path, name, group_type, ", ".join(GROUP_TYPES))
            )
        _validate_group_health_check(group, name, path)
        unknown = sorted(set(group) - set(GROUP_SOURCE_KEYS))
        if unknown:
            raise ConfigError(
                "%s：策略组 %r 含未登记的键：%s" % (path, name, ", ".join(unknown))
            )
        names.append(name)
    return names


def _expand_include(include, group_name, proxy_names, group_names, path):
    """把 include 指令展开成成员列表。"""
    if include == "all":
        return list(proxy_names)
    if isinstance(include, str) and include.startswith("region:"):
        region = include[len("region:"):]
        if region not in REGION_GROUPS:
            raise ConfigError(
                "%s：策略组 %r 引用了未知地区 %r（可用：%s）"
                % (path, group_name, region, "、".join(REGION_GROUPS))
            )
        members = [name for name in proxy_names if classify_node(name) == region]
        if members:
            return members
        if EMPTY_REGION_FALLBACK not in group_names:
            raise ConfigError(
                "%s：地区 %r 没有节点，且缺少兜底策略组 %r"
                % (path, region, EMPTY_REGION_FALLBACK)
            )
        return [EMPTY_REGION_FALLBACK]
    raise ConfigError(
        "%s：策略组 %r 的 include 指令未知：%r（可用：all、region:<地区名>）"
        % (path, group_name, include)
    )


def _check_cycles(groups, path):
    """拒绝策略组之间的循环引用，避免运行时无法求值。"""
    graph = {group["name"]: list(group["proxies"]) for group in groups}
    state = {}
    stack = []

    def visit(name):
        state[name] = "visiting"
        stack.append(name)
        for member in graph[name]:
            if member not in graph:
                continue
            if state.get(member) == "visiting":
                cycle = stack[stack.index(member):] + [member]
                raise ConfigError(
                    "%s：策略组循环引用：%s" % (path, " → ".join(cycle))
                )
            if state.get(member) is None:
                visit(member)
        stack.pop()
        state[name] = "done"

    for name in graph:
        if state.get(name) is None:
            visit(name)


def _resolve_proxy_groups(groups, proxies, path, root):
    """解析 include 并校验所有引用，返回可直接输出的策略组列表。"""
    proxy_names = _proxy_names(proxies, path)
    group_names = _validate_groups(groups, proxy_names, path)
    missing_regions = [name for name in REGION_GROUPS if name not in group_names]
    if missing_regions:
        raise ConfigError(
            "%s：缺少地区入口策略组：%s" % (path, "、".join(missing_regions))
        )
    resolved = []
    for group in groups:
        name = group["name"]
        if "include" in group and "proxies" in group:
            raise ConfigError(
                "%s：策略组 %r 不能同时使用 include 与 proxies" % (path, name)
            )
        if "include" in group:
            members = _expand_include(
                group["include"], name, proxy_names, group_names, path
            )
        else:
            members = group.get("proxies")
            if not isinstance(members, list):
                raise ConfigError("%s：策略组 %r 缺少 proxies 列表" % (path, name))
        seen = set()
        for member in members:
            if not isinstance(member, str) or not member:
                raise ConfigError("%s：策略组 %r 含空成员" % (path, name))
            if (member not in proxy_names and member not in group_names
                    and member not in BUILTIN_POLICIES):
                raise ConfigError(
                    "%s：策略组 %r 引用了不存在的节点或策略组：%r"
                    % (path, name, member)
                )
            if member in seen:
                raise ConfigError("%s：策略组 %r 含重复成员：%r" % (path, name, member))
            seen.add(member)
        output = {key: group[key] for key in GROUP_OUTPUT_KEYS if key in group}
        if "icon" in group:
            try:
                output["icon"] = load_icon(group["icon"], root)
            except IconError as exc:
                raise ConfigError(
                    "%s：策略组 %r 的图标无效：%s" % (path, name, exc)
                ) from exc
        output["proxies"] = list(members)
        resolved.append(output)
    _check_cycles(resolved, path)
    return resolved


def build_platform(platform, root=REPO_ROOT, proxies=None, dns_listen=None):
    """合并公共配置与指定平台配置，返回按键顺序排列的配置字典。

    proxies/dns_listen 只供部署平台覆盖运行时节点与监听地址；
    Windows 平台在 allow-lan: false 且未显式指定 dns_listen 时自动把 0.0.0.0:* 收窄为 127.0.0.1:*。
    """
    if platform not in PLATFORM_KEYS:
        raise ConfigError(
            "未知平台 %r，可用平台：%s" % (platform, ", ".join(sorted(PLATFORM_KEYS)))
        )
    root = Path(root)
    merged = {}
    owners = {}
    for name in COMMON_SOURCES:
        _merge_source(
            merged,
            owners,
            root / "configs" / "common" / name,
            COMMON_SOURCE_KEYS,
            forbid_rule_providers=True,
        )
    _merge_source(
        merged,
        owners,
        root / "configs" / platform / "platform.yaml",
        PLATFORM_KEYS[platform],
    )

    try:
        lock = load_provider_lock(root, verify_snapshots=False)
        merged["rule-providers"] = render_rule_providers(lock, root)
    except ProviderError as exc:
        raise ConfigError(str(exc)) from exc

    required = set(COMMON_KEYS) | set(PLATFORM_KEYS[platform])
    missing = sorted(required - set(merged))
    if missing:
        raise ConfigError("缺少顶层键：%s" % ", ".join(missing))

    if proxies is not None:
        merged["proxies"] = proxies

    dns = dict(merged["dns"]) if isinstance(merged.get("dns"), dict) else merged.get("dns")
    if dns_listen is not None:
        if isinstance(dns, dict):
            dns["listen"] = dns_listen
    elif (
        platform == "windows"
        and merged.get("allow-lan") is False
        and isinstance(dns, dict)
        and isinstance(dns.get("listen"), str)
        and dns["listen"].startswith("0.0.0.0:")
    ):
        dns["listen"] = "127.0.0.1:" + dns["listen"].split(":", 1)[1]
    merged["dns"] = dns

    if merged.get("ipv6") is not False:
        raise ConfigError("ipv6：必须为 false（IPv4-only 基线）")

    validate_dns(merged["dns"])
    dns_port = int(merged["dns"]["listen"].rsplit(":", 1)[1])
    for key in ("mixed-port", "port"):
        if key in merged:
            port_value = merged[key]
            if not _is_plain_int(port_value) or not 1 <= port_value <= 65535:
                raise ConfigError("%s 必须是 1-65535 之间的整数：%r" % (key, port_value))
            if port_value == dns_port:
                raise ConfigError("dns.listen 端口与 %s 冲突：%d" % (key, dns_port))
    if platform == "windows":
        tun = merged.get("tun")
        hijack = tun.get("dns-hijack") if isinstance(tun, dict) else None
        if not isinstance(hijack, list) or "any:53" not in hijack:
            raise ConfigError("tun.dns-hijack：Windows 必须包含 any:53")

    merged["proxy-groups"] = _resolve_proxy_groups(
        merged["proxy-groups"], merged["proxies"], owners["proxy-groups"], root
    )
    group_names = {group["name"] for group in merged["proxy-groups"]}
    validate_dns(merged["dns"], group_names=group_names)

    merged["rules"] = compile_rules(
        merged["rules"],
        group_names,
        set(merged["rule-providers"]),
    )

    return {key: merged[key] for key in KEY_ORDER if key in merged}


def dump_yaml(cfg):
    """把配置序列化为 UTF-8 文本；键顺序固定，不含时间戳。"""
    return yaml.safe_dump(
        cfg,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=4096,
    )


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="构建 Clash/Mihomo 配置")
    parser.add_argument(
        "--platform", required=True, choices=["all", "windows", "openclash"]
    )
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "dist")
    parser.add_argument(
        "--root", type=Path, default=REPO_ROOT,
        help="源文件根目录（默认为仓库根目录）",
    )
    args = parser.parse_args(argv)

    targets = tuple(PLATFORM_KEYS) if args.platform == "all" else (args.platform,)
    try:
        rendered = {
            platform: dump_yaml(build_platform(platform, args.root))
            for platform in targets
        }
    except ConfigError as exc:
        print("构建失败：%s" % exc, file=sys.stderr)
        return 2

    for platform, text in rendered.items():
        directory = args.out / platform
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "config.yaml"
        path.write_text(text, encoding="utf-8", newline="\n")
        print("已生成 %s" % path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
