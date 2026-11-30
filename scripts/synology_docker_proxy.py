#!/usr/bin/env python3
"""群晖 NAS Container Manager (dockerd) 显式代理配置与回滚脚本。

设计目标：
- 在群晖本机以 sudo 执行，直接读取本机 /etc/proxy.conf 中已有的 7893 代理配置，
  绝不把代理密码打印到终端或写入本仓库。
- 写入 root-only (0600) systemd drop-in 为 pkg-ContainerManager-dockerd.service 注入
  HTTP_PROXY / HTTPS_PROXY / NO_PROXY，并清理 dockerd.json 中可能存在的慢速 registry-mirrors。
- 自动备份变更前文件，支持 --rollback 一键恢复。

用法（在群晖 SSH 中执行）：
    sudo python3 synology_docker_proxy.py --check
    sudo python3 synology_docker_proxy.py --apply
    sudo python3 synology_docker_proxy.py --rollback <备份目录>
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

PROXY_CONF = Path("/etc/proxy.conf")
DOCKERD_JSON = Path("/var/packages/ContainerManager/etc/dockerd.json")
DROPIN_DIR = Path("/etc/systemd/system/pkg-ContainerManager-dockerd.service.d")
DROPIN_FILE = DROPIN_DIR / "http-proxy.conf"
SERVICE_NAME = "pkg-ContainerManager-dockerd.service"
BACKUP_PARENT = Path("/var/tmp")

DEFAULT_NO_PROXY = (
    "localhost,127.0.0.1,::1,"
    "192.168.0.0/16,10.0.0.0/8,172.16.0.0/12,100.64.0.0/10,"
    ".local,.lan"
)

_CRED_RE = re.compile(r"(https?://)([^/@\s]+)@")


class SynologyProxyError(RuntimeError):
    """群晖代理配置检查、写入或回滚失败。"""


def redact_url(text):
    """脱敏代理 URL 中的用户名与密码，用于安全日志输出。"""
    return _CRED_RE.sub(r"\1[REDACTED]@", str(text or ""))


def parse_proxy_conf(text):
    """解析群晖 /etc/proxy.conf 的 key=value 文本。"""
    result = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip().strip('"').strip("'")
    return result


def build_proxy_urls(conf):
    """从 /etc/proxy.conf 字典构造 HTTP/HTTPS 代理 URL（对凭据做 URL 编码）。"""
    if conf.get("proxy_enabled", "yes").lower() not in ("yes", "true", "1"):
        raise SynologyProxyError("/etc/proxy.conf 中 proxy_enabled 未开启")
    http_host = conf.get("http_host") or conf.get("https_host") or ""
    http_port = conf.get("http_port") or conf.get("https_port") or ""
    https_host = conf.get("https_host") or http_host
    https_port = conf.get("https_port") or http_port
    if not http_host or not http_port:
        raise SynologyProxyError("/etc/proxy.conf 缺少 http_host/http_port")

    auth_prefix = ""
    if conf.get("auth_enabled", "no").lower() in ("yes", "true", "1"):
        cred_user = urllib.parse.quote(conf.get("proxy_user", ""), safe="")
        cred_val = urllib.parse.quote(conf.get("proxy_pwd", ""), safe="")
        if cred_user or cred_val:
            auth_prefix = "%s:%s@" % (cred_user, cred_val)

    http_url = "http://%s%s:%s" % (auth_prefix, http_host, http_port)
    https_url = "http://%s%s:%s" % (auth_prefix, https_host, https_port)
    return http_url, https_url


def _systemd_escape(value):
    """systemd Environment 值中字面量 % 必须转义为 %%；双引号与反斜杠需转义。"""
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return escaped


def render_dropin(http_url, https_url, no_proxy=DEFAULT_NO_PROXY):
    """生成 systemd drop-in 文件内容。"""
    lines = [
        "# Managed by synology_docker_proxy.py",
        "[Service]",
        'Environment="HTTP_PROXY=%s"' % _systemd_escape(http_url),
        'Environment="HTTPS_PROXY=%s"' % _systemd_escape(https_url),
        'Environment="NO_PROXY=%s"' % _systemd_escape(no_proxy),
        "",
    ]
    return "\n".join(lines)


def clean_dockerd_mirrors(dockerd_path):
    """读取 dockerd.json；若存在非空 registry-mirrors 则返回清理后的 JSON 文本，否则返回 None。"""
    path = Path(dockerd_path)
    if not path.is_file():
        return None, []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SynologyProxyError("无法解析 %s：%s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise SynologyProxyError("%s 顶层不是 JSON 对象" % path)
    mirrors = data.get("registry-mirrors")
    if not mirrors:
        return None, []
    removed = list(mirrors) if isinstance(mirrors, list) else [mirrors]
    updated = dict(data)
    updated.pop("registry-mirrors", None)
    return json.dumps(updated, ensure_ascii=False, indent=2) + "\n", removed


def _write_private(path, content, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    finally:
        try:
            os.chmod(str(path), mode)
        except OSError:
            pass


def _run_cmd(args, runner=None):
    run = runner or subprocess.run
    completed = run(args, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise SynologyProxyError("命令执行失败（%s）：%s" % (" ".join(args), detail))
    return completed.stdout or ""


def check_status(proxy_conf=PROXY_CONF, dropin_file=DROPIN_FILE, dockerd_json=DOCKERD_JSON, runner=None):
    """只读检查当前群晖代理配置、drop-in 与 dockerd.json 镜像源状态（全程脱敏）。"""
    conf = parse_proxy_conf(Path(proxy_conf).read_text(encoding="utf-8")) if Path(proxy_conf).is_file() else {}
    http_url, https_url = ("", "")
    conf_error = None
    try:
        http_url, https_url = build_proxy_urls(conf)
    except SynologyProxyError as exc:
        conf_error = str(exc)

    mirrors = []
    if Path(dockerd_json).is_file():
        data = json.loads(Path(dockerd_json).read_text(encoding="utf-8"))
        raw_m = data.get("registry-mirrors") or []
        mirrors = list(raw_m) if isinstance(raw_m, list) else [raw_m]

    docker_proxy_lines = []
    if runner is not None or shutil.which("docker"):
        try:
            info = _run_cmd(["docker", "info"], runner=runner)
            for line in info.splitlines():
                if any(k in line.lower() for k in ("proxy:", "registry mirrors")):
                    docker_proxy_lines.append(redact_url(line.strip()))
        except SynologyProxyError as exc:
            docker_proxy_lines.append("docker info 失败: %s" % exc)

    return {
        "proxy_conf_ok": conf_error is None,
        "proxy_conf_error": conf_error,
        "http_proxy": redact_url(http_url),
        "https_proxy": redact_url(https_url),
        "dropin_exists": Path(dropin_file).is_file(),
        "registry_mirrors": mirrors,
        "docker_info": docker_proxy_lines,
    }


def apply_proxy(
    proxy_conf=PROXY_CONF,
    dropin_file=DROPIN_FILE,
    dockerd_json=DOCKERD_JSON,
    backup_parent=BACKUP_PARENT,
    no_proxy=DEFAULT_NO_PROXY,
    restart=True,
    runner=None,
):
    """备份现有配置 -> 写入 root-only drop-in -> 清理慢速镜像源 -> 重启 dockerd。"""
    if not Path(proxy_conf).is_file():
        raise SynologyProxyError("找不到群晖代理配置文件：%s" % proxy_conf)
    conf = parse_proxy_conf(Path(proxy_conf).read_text(encoding="utf-8"))
    http_url, https_url = build_proxy_urls(conf)

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(backup_parent) / ("clash-synology-docker-proxy-backup-%s" % ts)
    backup_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(backup_dir), 0o700)
    except OSError:
        pass

    manifest = {
        "created": ts,
        "dropin_file": str(dropin_file),
        "dropin_existed": Path(dropin_file).is_file(),
        "dockerd_json": str(dockerd_json),
        "dockerd_existed": Path(dockerd_json).is_file(),
    }
    if Path(dropin_file).is_file():
        shutil.copy2(str(dropin_file), str(backup_dir / "http-proxy.conf"))
    if Path(dockerd_json).is_file():
        shutil.copy2(str(dockerd_json), str(backup_dir / "dockerd.json"))
    _write_private(backup_dir / "manifest.json", json.dumps(manifest, indent=2) + "\n", mode=0o600)

    _write_private(dropin_file, render_dropin(http_url, https_url, no_proxy=no_proxy), mode=0o600)

    cleaned_json, removed_mirrors = clean_dockerd_mirrors(dockerd_json)
    if cleaned_json is not None:
        _write_private(dockerd_json, cleaned_json, mode=0o644)

    if restart:
        _run_cmd(["systemctl", "daemon-reload"], runner=runner)
        _run_cmd(["systemctl", "restart", SERVICE_NAME], runner=runner)

    return {
        "ok": True,
        "backup_dir": str(backup_dir),
        "http_proxy": redact_url(http_url),
        "https_proxy": redact_url(https_url),
        "removed_mirrors": removed_mirrors,
        "restarted": bool(restart),
    }


def rollback_proxy(backup_dir, restart=True, runner=None):
    """按备份目录恢复 drop-in 与 dockerd.json，并重启 dockerd。"""
    backup_dir = Path(backup_dir)
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise SynologyProxyError("备份目录缺少 manifest.json：%s" % backup_dir)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    dropin_file = Path(manifest["dropin_file"])
    if manifest.get("dropin_existed"):
        shutil.copy2(str(backup_dir / "http-proxy.conf"), str(dropin_file))
    elif dropin_file.exists():
        dropin_file.unlink()

    dockerd_json = Path(manifest["dockerd_json"])
    if manifest.get("dockerd_existed") and (backup_dir / "dockerd.json").is_file():
        shutil.copy2(str(backup_dir / "dockerd.json"), str(dockerd_json))

    if restart:
        _run_cmd(["systemctl", "daemon-reload"], runner=runner)
        _run_cmd(["systemctl", "restart", SERVICE_NAME], runner=runner)

    return {"ok": True, "restored_from": str(backup_dir), "restarted": bool(restart)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="群晖 Container Manager (dockerd) OpenClash 代理配置工具")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="只读检查当前代理与镜像源状态")
    group.add_argument("--apply", action="store_true", help="备份并写入 dockerd 代理配置后重启服务")
    group.add_argument("--rollback", type=Path, default=None, help="从指定备份目录恢复")
    parser.add_argument("--no-restart", action="store_true", help="仅写文件，不重启 dockerd")
    args = parser.parse_args(argv)

    try:
        if args.check:
            result = check_status()
        elif args.apply:
            result = apply_proxy(restart=not args.no_restart)
        else:
            result = rollback_proxy(args.rollback, restart=not args.no_restart)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (SynologyProxyError, OSError, ValueError) as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
