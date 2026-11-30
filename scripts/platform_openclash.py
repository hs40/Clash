"""iStoreOS/OpenClash 平台适配器（S3）。

只通过 SSH 执行固定命令：独立配置文件、root-only 备份、mihomo -t、UCI
切换与回滚。完整真实配置只留在内存和设备 root-only 备份，不写入本地报告。
"""

import os
import shlex
import time
from datetime import datetime
from pathlib import Path

import yaml

import build
import platform_diff
import platform_probe
import platform_state
import platform_verify
import verge_apply
from platform_ssh import DEFAULT_HOST, SshError, _check_remote_path
from verge_preflight import PreflightError, filter_bad_short_ids
from yaml_io import PlatformError, load_yaml_dict

NEW_CONFIG = "/etc/openclash/config/clash-platform.yaml"
BACKUP_ROOT = "/etc/openclash/platform-backups"
CORE = "/etc/openclash/core/clash_meta"
COUNTRY_MMDB = "/etc/openclash/Country.mmdb"
TEMP_CONFIG = "/etc/openclash/config/.clash-platform.yaml.tmp"
PORT = 7893
PROXY_AUTH_ENV = "CLASH_PROXY_AUTH"


class OpenClashError(PlatformError):
    """OpenClash 规划、备份、切换或校验失败。"""


def _run(ssh, command, timeout=None, input_text=None):
    try:
        return ssh.run(command, timeout=timeout, input_text=input_text)
    except SshError as exc:
        raise OpenClashError(str(exc)) from exc


def _quote(path):
    return shlex.quote(path)


def _validate_remote_path(path):
    try:
        return _check_remote_path(path)
    except SshError as exc:
        raise OpenClashError(str(exc)) from exc


def _ssh_host(ssh):
    return getattr(ssh, "host", None) or DEFAULT_HOST


def _proxy_url(ssh):
    return "http://%s:%d" % (_ssh_host(ssh), PORT)


def read_state(ssh):
    """读取 UCI 路径、开关、目标文件是否存在及哈希；只读。"""
    target = _quote(NEW_CONFIG)
    script = f"""
cfg=$(uci -q get openclash.config.config_path)
printf 'CONFIG_PATH=%s\\n' "$cfg"
printf 'ENABLE=%s\\n' "$(uci -q get openclash.config.enable)"
printf 'DNS_PORT=%s\\n' "$(uci -q get openclash.config.dns_port)"
if [ -f {target} ]; then
    printf 'NEW_EXISTS=yes\\n'
    printf 'NEW_SHA=%s\\n' "$(sha256sum {target} | cut -d' ' -f1)"
else
    printf 'NEW_EXISTS=no\\n'
fi
if [ -n "$cfg" ] && [ -f "$cfg" ]; then
    printf 'CURRENT_SHA=%s\\n' "$(sha256sum "$cfg" | cut -d' ' -f1)"
fi
"""
    output = _run(ssh, script)
    state = {}
    for line in output.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            state[key.strip()] = value.strip()
    state["new_exists"] = state.get("NEW_EXISTS") == "yes"
    state["config_path"] = state.get("CONFIG_PATH") or ""
    if not state["config_path"]:
        raise OpenClashError("OpenClash 未设置 config_path")
    _validate_remote_path(state["config_path"])
    return state


def detect_default_node_source(appdir=None):
    """只读探测本机 Clash Verge 当前活跃订阅路径，供交互式入口作为默认选项。"""
    try:
        base = Path(appdir) if appdir is not None else verge_apply.appdata_root()
        profiles = load_yaml_dict(base / "profiles.yaml", unique_keys=False, error_cls=OpenClashError)
        uid = profiles.get("current")
        if not uid:
            return None
        item = verge_apply._find_item(profiles, uid)
        if not isinstance(item, dict):
            return None
        relative = item.get("file")
        if not relative or not isinstance(relative, str):
            return None
        profiles_dir = base / "profiles"
        profile_path = verge_apply._assert_contained(profiles_dir / relative, profiles_dir, "profile 文件")
        if not profile_path.is_file():
            return None
        name = str(item.get("name") or uid).strip()
        return name, str(profile_path)
    except Exception:
        return None


def load_node_source(path):
    """读取负责人指定的 FIB profile；只接受内联 proxies。"""
    try:
        data = load_yaml_dict(Path(path), unique_keys=False, error_cls=OpenClashError)
    except OpenClashError as exc:
        raise OpenClashError("无法读取节点来源 %s：%s" % (path, exc)) from exc
    if data.get("proxy-providers"):
        raise OpenClashError("节点来源含 proxy-providers；平台只接受内联 proxies")
    proxies = data.get("proxies")
    if not isinstance(proxies, list) or not proxies:
        raise OpenClashError("节点来源缺少非空 proxies 列表")
    return proxies


def build_openclash_config_from_proxies(root, proxies, builder=None,
                                        dns_listen="127.0.0.1:7874",
                                        filter_nodes=True,
                                        node_source_mode="local",
                                        node_source_label=None):
    """基于给定节点列表生成 OpenClash 配置；filter_nodes=False 时原样保留设备现有节点。"""
    if not isinstance(proxies, list) or not proxies:
        raise OpenClashError("节点来源缺少非空 proxies 列表")
    if filter_nodes:
        try:
            good, bad = filter_bad_short_ids(proxies)
        except PreflightError as exc:
            raise OpenClashError(str(exc)) from exc
        if not good:
            raise OpenClashError("没有可用节点：全部被静态过滤")
    else:
        good = list(proxies)
        bad = []
    try:
        config = (builder or build.build_platform)(
            "openclash", root, proxies=good, dns_listen=dns_listen
        )
    except build.ConfigError as exc:
        raise OpenClashError("构建 OpenClash 配置失败：%s" % exc) from exc
    return {
        "config": config,
        "text": build.dump_yaml(config),
        "total": len(proxies),
        "static_bad": [item.get("name") for item in bad],
        "usable": len(good),
        "dns_listen": dns_listen,
        "node_source_mode": node_source_mode,
        "node_source": node_source_label,
    }


def build_openclash_config(root, node_source, builder=None,
                           dns_listen="127.0.0.1:7874"):
    """从本地 FIB profile 生成 OpenClash 配置；只过滤 REALITY short-id，运行时问题交给 -t。"""
    proxies = load_node_source(node_source)
    return build_openclash_config_from_proxies(
        root,
        proxies,
        builder=builder,
        dns_listen=dns_listen,
        filter_nodes=True,
        node_source_mode="local",
        node_source_label=str(node_source),
    )


def plan_openclash(root, node_source, ssh, builder=None):
    """只读规划：设备状态、脱敏差异和当前配置文件哈希。

    当 node_source 为 None 时，默认直接原样保留旁路由当前运行配置中的 proxies 节点，
    不更改订阅节点，仅更新规则/策略组/DNS 与平台参数。
    """
    built = None
    if node_source is not None:
        built = build_openclash_config(root, node_source, builder)
    state = read_state(ssh)
    try:
        before_text = ssh.read_file(state["config_path"])
    except Exception as exc:
        raise OpenClashError("无法读取当前 OpenClash 配置：%s" % exc) from exc
    try:
        before = yaml.safe_load(before_text) or {}
    except yaml.YAMLError as exc:
        raise OpenClashError("当前 OpenClash 配置 YAML 解析失败：%s" % exc) from exc
    if not isinstance(before, dict):
        raise OpenClashError("当前 OpenClash 配置顶层不是映射")
    if built is None:
        remote_proxies = before.get("proxies")
        if not isinstance(remote_proxies, list) or not remote_proxies:
            raise OpenClashError(
                "当前 OpenClash 配置（%s）缺少非空 proxies 列表；请使用 --node-source 指定节点来源"
                % state["config_path"]
            )
        built = build_openclash_config_from_proxies(
            root,
            remote_proxies,
            builder=builder,
            filter_nodes=False,
            node_source_mode="remote",
            node_source_label=state["config_path"],
        )
    safe_before = platform_diff.redact_config(before)
    safe_after = platform_diff.redact_config(built["config"])
    summary = platform_diff.summarize_config(
        safe_before, safe_after, files=[NEW_CONFIG]
    )
    return {
        "built": built,
        "state": state,
        "before": safe_before,
        "summary": summary,
        "diff": platform_diff.render_diff(safe_before, safe_after),
    }


def _remote_backup_path(backup_dir):
    name = Path(backup_dir).name
    if not name or name in (".", ".."):
        raise OpenClashError("非法的备份目录名：%r" % (str(backup_dir),))
    return _validate_remote_path("%s/%s" % (BACKUP_ROOT, name))


def _backup_remote(ssh, state, backup_dir):
    remote = _remote_backup_path(backup_dir)
    config_path = _validate_remote_path(state["config_path"])
    _run(ssh, "umask 077 && mkdir -p %s && chmod 700 %s" % (_quote(remote), _quote(remote)))
    _run(ssh, "umask 077 && cp -p %s %s/current.yaml && chmod 600 %s/current.yaml" % (
        _quote(config_path), _quote(remote), _quote(remote)
    ))
    if state.get("new_exists"):
        _run(ssh, "umask 077 && cp -p %s %s/previous-platform.yaml && chmod 600 %s/previous-platform.yaml" % (
            _quote(NEW_CONFIG), _quote(remote), _quote(remote)
        ))
    return remote


def _restart(ssh):
    _run(ssh, "/etc/init.d/openclash restart", timeout=120)


def _listening_ports(text):
    """解析 /proc/net/tcp{,6}；0A 为 LISTEN，本地端口为十六进制。"""
    ports = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[3] != "0A":
            continue
        try:
            ports.add(int(fields[1].rsplit(":", 1)[1], 16))
        except (IndexError, ValueError):
            continue
    return ports


def _port_open(ssh, port=PORT):
    output = _run(ssh, "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null || true")
    return port in _listening_ports(output)


def _wait_port(ssh, port=PORT, timeout=60, sleep=time.sleep):
    deadline = time.monotonic() + timeout
    while True:
        if _port_open(ssh, port):
            return True
        if time.monotonic() >= deadline:
            return False
        sleep(1)


def _config_process(ssh):
    """确认新配置对应的 mihomo 进程已启动，避免旧进程仍占用端口造成假就绪。"""
    name = NEW_CONFIG.rsplit("/", 1)[-1]
    pattern = "[%s]%s" % (name[0], name[1:])
    command = "ps w 2>/dev/null | grep %s || true" % _quote(pattern)
    return bool(_run(ssh, command).strip())


def _wait_config_process(ssh, timeout=60, sleep=time.sleep):
    deadline = time.monotonic() + timeout
    while True:
        if _config_process(ssh):
            return True
        if time.monotonic() >= deadline:
            return False
        sleep(1)


def _proxy_auth(environ=None):
    """只读一次性环境变量；仅在内存中使用，绝不写入磁盘或报告。"""
    source = os.environ if environ is None else environ
    value = source.get(PROXY_AUTH_ENV, "")
    return value or None


def proxy_requires_auth(ssh, probe_fn=None):
    """探测代理端口是否要求 407 认证（只发无认证请求，绝不读取设备 UCI）。"""
    proxy_url = _proxy_url(ssh)
    probe = probe_fn or platform_probe.http_status
    try:
        status = probe(platform_probe.GSTATIC_URL, proxy=proxy_url, timeout=4.0)
        return status == 407
    except Exception as exc:
        return "407" in str(exc)


def verify_proxy_auth(ssh, proxy_auth, probe_fn=None):
    """部署前预检一次性代理凭据是否通过 7893 认证（仅在内存使用，不落盘）。"""
    if not proxy_auth or ":" not in proxy_auth:
        return False, "凭据格式需包含用户名与密码"
    proxy_url = _proxy_url(ssh)
    probe = probe_fn or platform_probe.http_status
    try:
        status = probe(
            platform_probe.GSTATIC_URL, proxy=proxy_url, proxy_auth=proxy_auth, timeout=6.0
        )
        if status == 204:
            return True, None
        return False, "返回 HTTP %s" % status
    except Exception as exc:
        return False, str(exc)


def _test_config(ssh):
    command = (
        "umask 077 && testdir=$(mktemp -d /etc/openclash/.platform-test.XXXXXX) && "
        "trap 'rm -rf \"$testdir\"' EXIT; "
        "cp -f %s \"$testdir/Country.mmdb\" 2>/dev/null || true; "
        "%s -t -f %s -d \"$testdir\""
        % (_quote(COUNTRY_MMDB), _quote(CORE), _quote(TEMP_CONFIG))
    )
    return _run(ssh, command, timeout=120)


def _restore_remote(ssh, manifest):
    remote = _validate_remote_path(manifest.get("remote_backup"))
    old_config_path = _validate_remote_path(manifest.get("old_config_path"))
    if manifest.get("new_exists"):
        _run(ssh, "umask 077 && cp -p %s/previous-platform.yaml %s && chmod 600 %s" % (
            _quote(remote), _quote(NEW_CONFIG), _quote(NEW_CONFIG)
        ))
    else:
        _run(ssh, "rm -f %s" % _quote(NEW_CONFIG))
    _run(ssh, "uci set openclash.config.config_path=%s" % _quote(old_config_path))
    _run(ssh, "uci commit openclash")
    _restart(ssh)


def apply_openclash(ssh, plan, backup_dir, verify_timeout=60, sleep=time.sleep):
    """上传临时文件 -> mihomo -t -> 原子替换 -> UCI 切换 -> 重启验收。"""
    backup_dir = Path(backup_dir)
    built = plan["built"]
    state = plan["state"]
    remote = _backup_remote(ssh, state, backup_dir)
    manifest = {
        "created": datetime.now().astimezone().isoformat(timespec="seconds"),
        "remote_backup": remote,
        "old_config_path": state["config_path"],
        "old_sha": state.get("CURRENT_SHA"),
        "new_exists": bool(state.get("new_exists")),
        "new_sha": platform_diff.sha256_text(built["text"]),
        "target": NEW_CONFIG,
    }
    platform_state.write_json(backup_dir / "openclash.json", manifest)

    changed = False
    try:
        try:
            ssh.put_file(TEMP_CONFIG, built["text"], private=True)
        except TypeError:
            ssh.put_file(TEMP_CONFIG, built["text"])
        _run(ssh, "chmod 600 %s" % _quote(TEMP_CONFIG))
        output = _test_config(ssh)
        _run(ssh, "mv %s %s && chmod 600 %s" % (
            _quote(TEMP_CONFIG), _quote(NEW_CONFIG), _quote(NEW_CONFIG)
        ))
        changed = True
        _run(ssh, "uci set openclash.config.config_path=%s" % _quote(NEW_CONFIG))
        _run(ssh, "uci commit openclash")
        _restart(ssh)
        if not _wait_config_process(ssh, verify_timeout, sleep):
            raise OpenClashError("OpenClash 重启后未加载目标配置")
        if not _wait_port(ssh, PORT, verify_timeout, sleep):
            raise OpenClashError("OpenClash 重启后 %d 端口未监听" % PORT)
    except Exception as exc:
        restored = False
        restore_error = None
        try:
            _run(ssh, "rm -f %s" % _quote(TEMP_CONFIG))
            if changed:
                _restore_remote(ssh, manifest)
            restored = True
        except Exception as restore_exc:
            restore_error = str(restore_exc)
        if restored:
            message = "%s；已恢复旧 config_path" % exc
        else:
            message = "%s；恢复旧 config_path 失败：%s" % (exc, restore_error)
        raise OpenClashError(message, restored=restored) from exc
    return {
        "ok": True,
        "backup": str(backup_dir),
        "remote_backup": remote,
        "proxies": built["usable"],
        "static_bad": len(built["static_bad"]),
        "port": PORT,
        "new_sha": manifest["new_sha"],
        "test_output": output.strip()[-500:],
    }


def rollback_openclash(ssh, backup_dir):
    """按本机清单恢复设备旧 config_path 和旧文件，再重启 OpenClash。"""
    manifest = platform_state.read_json(Path(backup_dir) / "openclash.json", missing_ok=True)
    if not manifest:
        raise OpenClashError("备份目录缺少 openclash.json：%s" % backup_dir)
    _restore_remote(ssh, manifest)
    return {"ok": True, "restored": manifest.get("old_config_path"),
            "backup": str(backup_dir)}


def status_openclash(ssh):
    state = read_state(ssh)
    state["port_open"] = _port_open(ssh, PORT)
    state["ok"] = bool(state["config_path"] and state["port_open"])
    return state


def _local_http_command():
    """设备本机 curl；认证通过 curl -K - 经 stdin 传入，绝不出现在命令行或 /proc/cmdline。"""
    return (
        'IFS= read -r auth; '
        'if command -v curl >/dev/null 2>&1; then '
        'if [ -n "$auth" ]; then '
        f'printf \'proxy-user = "%s"\\n\' "$auth" | '
        f'curl -s -o /dev/null -w "%{{http_code}}" --max-time 8 '
        f'-x http://127.0.0.1:{PORT} -K - '
        f'{platform_probe.GSTATIC_URL}; '
        'else '
        f'curl -s -o /dev/null -w "%{{http_code}}" --max-time 8 '
        f'-x http://127.0.0.1:{PORT} '
        f'{platform_probe.GSTATIC_URL}; '
        'fi; else echo NO_CURL; fi'
    )


def verify_openclash(ssh, http_check=None, dns_query=None, ip_info=None,
                     dns_attempts=3, dns_sleep=time.sleep, proxy_auth=None):
    """Q24 可自动观测项；真实 LAN 客户端/WebRTC/重启观察仍为人工项。"""
    auth = proxy_auth if proxy_auth is not None else _proxy_auth()
    host = _ssh_host(ssh)
    proxy_url = _proxy_url(ssh)
    port = _port_open(ssh, PORT)
    try:
        local_status = _run(
            ssh, _local_http_command(), timeout=20,
            input_text=(auth or "") + "\n",
        ).strip()
    except OpenClashError:
        local_status = ""
    device_http = platform_verify.http_ok(
        int(local_status) if local_status.isdigit() else None
    )
    if http_check is None:
        try:
            code = platform_probe.http_status(
                platform_probe.GSTATIC_URL, proxy=proxy_url,
                proxy_auth=auth,
            )
        except Exception as exc:
            http = {"status": None, "expected": 204, "passed": False, "detail": str(exc)}
        else:
            http = platform_verify.http_ok(code)
    else:
        http = http_check
    query = dns_query or (lambda name, server: platform_probe.dns_query(
        name, host, 53
    ))
    dns = None
    for attempt in range(max(1, dns_attempts)):
        dns = platform_verify.dns_no_leak(
            query,
            fake_server=host,
            lan_server=None,
            public_server=None,
        )
        if dns.get("fake_ip", {}).get("passed"):
            break
        if attempt + 1 < dns_attempts:
            dns_sleep(1)
    try:
        info = ip_info() if ip_info is not None else platform_probe.public_ip_info(
            proxy=proxy_url, proxy_auth=auth
        )
    except Exception as exc:
        info = {"error": str(exc)}
    country = platform_verify.exit_country(info, None)
    passed = bool(port and device_http["passed"] and http["passed"]
                  and dns["passed"] and country["passed"] is True)
    return {
        "passed": passed,
        "port": port,
        "device_http": device_http,
        "http": http,
        "dns": dns,
        "exit": country,
        "ip": {key: info.get(key) for key in ("ip", "country", "org", "error") if key in info},
    }
