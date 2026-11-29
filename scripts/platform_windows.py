"""Windows / Clash Verge Rev 平台适配器（S3）。

组合既有模块（verge_apply、dns_guard）与共享基础设施（win_ps、mihomo_client、
platform_state、yaml_io），提供 status / plan / apply / rollback / verify。
"""

from pathlib import Path

import build
import dns_guard
import mihomo_client
import platform_diff
import platform_probe
import platform_state
import platform_verify
import verge_apply
import win_ps
from yaml_io import PlatformError, load_yaml_dict

FILES = verge_apply.BACKUP_FILES
PROXY = "http://127.0.0.1:7897"
INTEGRITY_SIDS = win_ps.INTEGRITY_SIDS


class WindowsAdapterError(PlatformError):
    """Windows 适配器命令失败或返回不可解析的结果。"""


# 向后兼容别名，避免破坏已有测试/调用方；不再遮蔽内置异常语义。
WindowsError = WindowsAdapterError  # noqa: A001


def parse_integrity(text):
    return win_ps.parse_integrity(text)


def integrity_level(runner=None):
    return win_ps.integrity_level(runner=runner, error_cls=WindowsAdapterError)


def _ps_quote(value):
    return win_ps.ps_quote(value)


def run_powershell(script, runner=None):
    return win_ps.run_powershell(script, runner=runner, error_cls=WindowsAdapterError)


def _json_list(output):
    return win_ps.parse_json_list(output, error_cls=WindowsAdapterError)


BINDING_SCRIPT = """
$ErrorActionPreference = 'Stop'
$items = @(Get-NetAdapter -Physical | ForEach-Object {
    $binding = Get-NetAdapterBinding -Name $_.Name -ComponentID 'ms_tcpip6' -ErrorAction SilentlyContinue
    if ($null -ne $binding) {
        [pscustomobject]@{
            Name = $_.Name
            Description = $_.InterfaceDescription
            Enabled = [bool]$binding.Enabled
        }
    }
})
$items | ConvertTo-Json -Compress
"""


def physical_ipv6_bindings(runner=None):
    """返回物理网卡的 IPv6 绑定状态；虚拟网卡（Mihomo/Tailscale）不在此列。"""
    rows = _json_list(run_powershell(BINDING_SCRIPT, runner))
    result = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("Name"):
            continue
        result.append({
            "name": str(row["Name"]),
            "description": str(row.get("Description") or ""),
            "enabled": bool(row.get("Enabled")),
        })
    return result


def ipv6_states(bindings):
    return {item["name"]: item["enabled"] for item in bindings if item.get("name")}


def _binding(name, action, runner):
    script = "%s-NetAdapterBinding -Name %s -ComponentID 'ms_tcpip6' -Confirm:$false" % (
        action, _ps_quote(name)
    )
    run_powershell(script, runner)


def disable_ipv6(runner=None):
    """关闭所有物理网卡的 IPv6 绑定，返回改动前的状态供回滚。"""
    bindings = physical_ipv6_bindings(runner)
    previous = ipv6_states(bindings)
    changed = [item["name"] for item in bindings if item["enabled"]]
    done = []
    try:
        for name in changed:
            _binding(name, "Disable", runner)
            done.append(name)
    except Exception:
        for name in done:
            try:
                _binding(name, "Enable", runner)
            except Exception:
                pass
        raise
    return {"previous": previous, "changed": changed}


def restore_ipv6(previous, runner=None):
    """只恢复部署前确实启用的物理网卡绑定。"""
    restored = []
    for name, enabled in (previous or {}).items():
        if enabled:
            _binding(name, "Enable", runner)
            restored.append(name)
    return restored


def _read_yaml(path):
    return load_yaml_dict(path, unique_keys=False, error_cls=WindowsAdapterError, missing_ok=True)


def read_runtime_config(appdir):
    """读取 Clash Verge 运行时 clash-verge.yaml（对外公开接缝）。"""
    return _read_yaml(Path(appdir) / "clash-verge.yaml")


def _order_groups(config):
    """按 Verge Script 的固定顺序排列策略组，未知组保留在末尾。"""
    groups = config.get("proxy-groups")
    if not isinstance(groups, list):
        return config
    by_name = {
        group.get("name"): group for group in groups
        if isinstance(group, dict) and group.get("name")
    }
    ordered = [by_name[name] for name in verge_apply.GROUP_ORDER if name in by_name]
    ordered += [group for group in groups if group not in ordered]
    normalized = []
    for group in ordered:
        if group.get("name") == "Google" and group.get("type") == "fallback":
            group = dict(group)
            group.setdefault("url", verge_apply.URL_TEST)
            group.setdefault("interval", 300)
        normalized.append(group)
    result = dict(config)
    result["proxy-groups"] = normalized
    return result


def projected_config(root, proxies, builder=None):
    """用运行时节点定义生成预期配置；只用于差异摘要，不写入 Verge。"""
    normalized = []
    for item in proxies or []:
        if isinstance(item, dict):
            normalized.append(item)
        elif isinstance(item, str) and item:
            normalized.append({"name": item, "type": "ss"})
    return _order_groups(
        (builder or build.build_platform)("windows", root, proxies=normalized)
    )


def _dns_guard_check(runner=None, dns_list=None):
    dns_error = None
    if dns_list is None:
        try:
            state = dns_guard.check_status(runner=runner)
            return state["ok"], None
        except dns_guard.DnsGuardError as exc:
            return False, str(exc)
    state = dns_guard.check_status(rules=dns_list)
    return state["ok"], dns_error


def plan_windows(appdir, root, mihomo, workdir, target_uid=None,
                 prepare=None, builder=None, runner=None, dns_list=None):
    """只读规划：预检节点、生成预期配置、返回摘要与实际改动项。"""
    prepare = prepare or verge_apply.prepare_plan
    try:
        plan = prepare(appdir, root, mihomo, workdir, target_uid)
    except verge_apply.ApplyError as exc:
        raise WindowsAdapterError(str(exc)) from exc
    before = read_runtime_config(appdir)
    after = projected_config(
        root, plan.get("proxies") or plan.get("proxy_names") or [], builder
    )
    safe_after = platform_diff.redact_config(after)
    safe_before = platform_diff.align_owned(
        platform_diff.redact_config(before), safe_after
    )
    summary = platform_diff.summarize_config(safe_before, safe_after, files=list(FILES))
    bindings = physical_ipv6_bindings(runner)
    states = ipv6_states(bindings)
    dns_ok, dns_error = _dns_guard_check(runner=runner, dns_list=dns_list)
    ipv6_enabled = sorted(name for name, enabled in states.items() if enabled)
    summary["has_changes"] = bool(summary["has_changes"] or ipv6_enabled or not dns_ok)
    return {
        "verge": plan,
        "before": safe_before,
        "after": safe_after,
        "summary": summary,
        "diff": platform_diff.render_diff(safe_before, safe_after),
        "ipv6_bindings": bindings,
        "ipv6_states": states,
        "ipv6_enabled": ipv6_enabled,
        "dns_guard_ok": dns_ok,
        "dns_guard_error": dns_error,
    }


def apply_windows(appdir, plan, backup_dir, reload=None, runner=None,
                  dns_apply=None, verify_timeout=45, sleep=None):
    """应用 Verge 迁移、关闭物理网卡 IPv6、补齐 DNS 护栏。"""
    backup_dir = Path(backup_dir)
    apply_kwargs = {"reload": reload, "stop": verge_apply.stop_verge}
    if verify_timeout is not None:
        apply_kwargs["verify_timeout"] = verify_timeout
    if sleep is not None:
        apply_kwargs["sleep"] = sleep
    try:
        result = verge_apply.apply_migration(
            appdir, plan["verge"], backup_dir, **apply_kwargs
        )
    except verge_apply.ApplyError as exc:
        raise WindowsAdapterError(str(exc)) from exc

    ipv6 = None
    dns_result = None
    try:
        ipv6 = disable_ipv6(runner)
        platform_state.write_json(backup_dir / "ipv6.json", ipv6)
        dns_result = (dns_apply or dns_guard.apply)(
            **(dict(runner=runner) if runner is not None else {})
        )
        platform_state.write_json(
            backup_dir / "dnsguard.json",
            {"created": dns_result.get("created", []), "skipped": dns_result.get("skipped", [])},
        )
    except Exception as exc:
        if ipv6:
            try:
                restore_ipv6(ipv6.get("previous"), runner)
            except Exception:
                pass
        if dns_result:
            try:
                for protocol in dns_result.get("created", []):
                    run_powershell(dns_guard.build_remove_script(
                        dns_guard.rule_name(protocol)), runner)
            except Exception:
                pass
        try:
            verge_apply.restore(Path(appdir), backup_dir)
            if reload is not None:
                reload()
        except Exception:
            pass
        raise WindowsAdapterError("%s；已回滚 Verge 文件与 IPv6/DNS 改动" % exc) from exc

    return {
        "ok": True,
        "backup": str(backup_dir),
        "profile": result.get("profile_name"),
        "proxies": result.get("expected_proxies"),
        "rules": result.get("expected_rules"),
        "ipv6_changed": ipv6.get("changed", []),
        "dns_guard": dns_result,
    }


def rollback_windows(appdir, backup_dir, reload=None, runner=None, stop=None):
    """按备份清单恢复 Verge 文件、IPv6 绑定和本次新建的防火墙规则。"""
    backup_dir = Path(backup_dir)
    ipv6 = platform_state.read_json(backup_dir / "ipv6.json", missing_ok=True)
    dns_state = platform_state.read_json(backup_dir / "dnsguard.json", missing_ok=True)
    ipv6_restored = []
    if ipv6:
        ipv6_restored = restore_ipv6(ipv6.get("previous"), runner)
    for protocol in dns_state.get("created", []):
        run_powershell(
            dns_guard.build_remove_script(dns_guard.rule_name(protocol)), runner
        )
    stopper = stop if stop is not None else (verge_apply.stop_verge if reload is not None else None)
    if stopper is not None:
        stopper()
    try:
        manifest = verge_apply.restore(Path(appdir), backup_dir)
    except verge_apply.ApplyError as exc:
        raise WindowsAdapterError(str(exc)) from exc
    if reload is not None:
        reload()
    return {"ok": True, "files": list(manifest.get("files", {})),
            "ipv6_restored": ipv6_restored, "backup": str(backup_dir)}


def controller_base(config):
    return mihomo_client.controller_base(config)


def _mihomo_commands():
    return mihomo_client.mihomo_commands()


def pipe_name_from_command(command):
    return mihomo_client.pipe_name_from_command(command)


def controller_pipe(config):
    return mihomo_client.controller_pipe(config, commands_fn=_mihomo_commands)


def _pipe_get(pipe, path, timeout=3.0):
    return mihomo_client.pipe_get(pipe, path, timeout=timeout, error_cls=WindowsAdapterError)


def selected_proxy_name(config, opener=None, timeout=3.0, pipe_get=None):
    return mihomo_client.selected_proxy_name(
        config,
        opener=opener,
        timeout=timeout,
        pipe_get_fn=pipe_get,
        commands_fn=_mihomo_commands,
        error_cls=WindowsAdapterError,
    )


def status_windows(appdir, runner=None, dns_list=None):
    """只读状态：当前运行时配置计数、物理网卡 IPv6、DNS 护栏。"""
    try:
        config = read_runtime_config(appdir)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "config": {}}
    bindings = physical_ipv6_bindings(runner)
    states = ipv6_states(bindings)
    dns_ok, dns_error = _dns_guard_check(runner=runner, dns_list=dns_list)
    return {
        "ok": True,
        "config": {
            "mixed_port": config.get("mixed-port"),
            "port": config.get("port"),
            "socks_port": config.get("socks-port"),
            "mode": config.get("mode"),
            "ipv6": config.get("ipv6"),
            "proxies": len(config.get("proxies") or []),
            "groups": len(config.get("proxy-groups") or []),
            "rules": len(config.get("rules") or []),
            "tun": (config.get("tun") or {}).get("enable"),
        },
        "ipv6": states,
        "dns_guard_ok": dns_ok,
        "dns_guard_error": dns_error,
    }


def verify_windows(appdir, expected_proxies, expected_rules, runner=None,
                   dns_query=None, http_check=None, ip_info=None,
                   selected=None):
    """真实环境验收：配置契约、IPv6、DNS 不泄漏、代理 204、出口地区。"""
    runtime = read_runtime_config(appdir)
    try:
        verge_apply.verify_config(runtime, expected_proxies, expected_rules)
    except verge_apply.ApplyError as exc:
        raise WindowsAdapterError(str(exc)) from exc
    bindings = physical_ipv6_bindings(runner)
    ipv6 = platform_verify.ipv6_disabled(ipv6_states(bindings))
    dns = platform_verify.dns_no_leak(dns_query or platform_probe.dns_query)
    if http_check is None:
        try:
            status = platform_probe.http_status(
                platform_probe.GSTATIC_URL, proxy=PROXY
            )
        except Exception as exc:
            http = {"status": None, "expected": 204, "passed": False,
                    "detail": str(exc)}
        else:
            http = platform_verify.http_ok(status)
    else:
        http = http_check
    try:
        info = ip_info() if ip_info is not None else platform_probe.public_ip_info(proxy=PROXY)
    except Exception as exc:
        info = {"error": str(exc)}
    try:
        current = selected() if selected is not None else selected_proxy_name(runtime)
        node = current.get("name") if isinstance(current, dict) else None
        chain = list(current.get("path") or []) if isinstance(current, dict) else []
    except Exception:
        node = None
        chain = []
    country = platform_verify.exit_country_for_node(info, node)
    passed = bool(ipv6["passed"] and dns["passed"] and http["passed"]
                  and country["passed"] is True)
    return {
        "passed": passed,
        "config": {"proxies": expected_proxies, "rules": expected_rules},
        "ipv6": ipv6,
        "dns": dns,
        "http": http,
        "exit": country,
        "selected": node,
        "selected_path": chain,
        "ip": {key: info.get(key) for key in ("ip", "country", "org", "error") if key in info},
    }
