"""Clash Verge 全局迁移：备份、原子写入、重启校验与失败自动回滚。

用法（建议先 --dry-run）：
    py scripts/verge_apply.py --dry-run
    py scripts/verge_apply.py --apply --restart
    py scripts/verge_apply.py --rollback <备份目录> [--restart]

说明：
- 本脚本只改用户本机 %APPDATA%\\io.github.clash-verge-rev.clash-verge-rev 下的文件，
  不把任何节点或凭据写回仓库。
- 校验对象是 Verge 实际生成的 clash-verge.yaml（Verge 启动后由 Merge/Script 产出）。
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

import win_ps
from regions import REGION_GROUPS
from verge_global import (
    GOOGLE_FALLBACK,
    GROUP_ORDER,
    OPENAI_FALLBACK,
    PROVIDER_NAMES as PROVIDERS,
    URL_TEST,
    build_merge,
    build_script,
    load_rules,
)
from verge_preflight import PreflightError, preflight
from yaml_io import (
    REPO_ROOT,
    PlatformError,
    load_yaml_dict,
    sha256_file,
    write_atomic as _write_atomic_io,
)

write_atomic = _write_atomic_io

APP_DIR_NAME = "io.github.clash-verge-rev.clash-verge-rev"
DEFAULT_MIHOMO = Path(r"C:\Program Files\Clash Verge\verge-mihomo.exe")
BACKUP_FILES = (
    "profiles/Merge.yaml",
    "profiles/Script.js",
    "profiles.yaml",
    "verge.yaml",
)
REQUIRED_SETTINGS = ("enable_tun_mode", "enable_system_proxy", "verge_mixed_port")
RESTART_IMAGES = ("clash-verge.exe", "verge-mihomo.exe")


class ApplyError(PlatformError):
    """迁移或回滚失败。"""


def appdata_root():
    value = os.environ.get("APPDATA")
    if not value:
        raise ApplyError("APPDATA 未设置，无法定位 Clash Verge 配置目录")
    return Path(value) / APP_DIR_NAME


def _read_yaml(path):
    return load_yaml_dict(path, unique_keys=False, error_cls=ApplyError)


def _assert_contained(candidate, base, label):
    resolved_base = Path(base).resolve()
    resolved_candidate = Path(candidate).resolve()
    try:
        resolved_candidate.relative_to(resolved_base)
    except ValueError as exc:
        raise ApplyError("%s 路径越界：%s" % (label, candidate)) from exc
    return resolved_candidate


def backup(appdir, backup_dir):
    """把迁移会改动的文件复制到备份目录，并写 manifest.yaml。"""
    appdir = Path(appdir)
    backup_dir = Path(backup_dir)
    if backup_dir.exists() and any(backup_dir.iterdir()):
        raise ApplyError("备份目录非空：%s" % backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    files = {}
    for relative in BACKUP_FILES:
        source = appdir / relative
        if not source.is_file():
            raise ApplyError("备份源文件不存在：%s" % source)
        target = backup_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        files[relative] = {"sha256": sha256_file(source), "size": source.stat().st_size}
    manifest = {
        "created": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": str(appdir),
        "files": files,
    }
    _write_atomic_io(
        backup_dir / "manifest.yaml",
        yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False),
    )
    return manifest


def restore(appdir, backup_dir):
    """按备份目录恢复被改动的文件；强制校验白名单、路径边界与 SHA-256。"""
    appdir = Path(appdir)
    backup_dir = Path(backup_dir)
    manifest_path = backup_dir / "manifest.yaml"
    if not manifest_path.is_file():
        raise ApplyError("备份目录缺少 manifest.yaml：%s" % backup_dir)
    manifest = _read_yaml(manifest_path)
    entries = manifest.get("files")
    if not isinstance(entries, dict):
        raise ApplyError("manifest.yaml 缺少有效的 files 映射")
    allowed = set(BACKUP_FILES)
    plan = []
    for relative, meta in entries.items():
        if not isinstance(relative, str) or relative not in allowed:
            raise ApplyError("manifest.yaml 含未允许的恢复路径：%r" % (relative,))
        source = _assert_contained(backup_dir / relative, backup_dir, "备份源文件")
        if not source.is_file():
            raise ApplyError("备份文件缺失：%s" % source)
        if isinstance(meta, dict) and meta.get("sha256"):
            actual_sha = sha256_file(source)
            if actual_sha != meta["sha256"]:
                raise ApplyError("备份文件 SHA-256 校验失败：%s" % relative)
        target = _assert_contained(appdir / relative, appdir, "恢复目标文件")
        plan.append((source, target))
    for source, target in plan:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return manifest


def set_setting(path, key, value):
    """只替换一个顶层标量，保留 Verge 配置的注释和其他键（防 re.sub 反斜杠转义）。"""
    path = Path(path)
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    literal = json.dumps(value, ensure_ascii=False)
    replacement = "%s: %s" % (key, literal)
    pattern = re.compile(r"^%s[ \t]*:.*$" % re.escape(key), re.MULTILINE)
    if pattern.search(text):
        text = pattern.sub(lambda _match: replacement, text, count=1)
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        text += replacement + "\n"
    write_atomic(path, text)


def snapshot_settings(appdir):
    data = _read_yaml(Path(appdir) / "verge.yaml")
    return {key: data.get(key) for key in REQUIRED_SETTINGS}


def _find_item(profiles, uid):
    for item in profiles.get("items") or []:
        if item.get("uid") == uid:
            return item
    return None


def prepare_plan(appdir, root, mihomo, workdir, target_uid=None):
    """读取目标 profile、预检节点并生成待写入内容；不修改任何文件。"""
    appdir = Path(appdir)
    profiles = _read_yaml(appdir / "profiles.yaml")
    uid = target_uid or profiles.get("current")
    if not uid:
        raise ApplyError("profiles.yaml 没有 current")
    item = _find_item(profiles, uid)
    if item is None:
        raise ApplyError("找不到 profile：%s" % uid)
    relative = item.get("file")
    if not relative or not isinstance(relative, str):
        raise ApplyError("profile %s 缺少 file" % uid)
    profiles_dir = appdir / "profiles"
    profile_path = _assert_contained(profiles_dir / relative, profiles_dir, "profile 文件")
    if not profile_path.is_file():
        raise ApplyError("profile 文件不存在：%s" % profile_path)
    try:
        result = preflight(profile_path, mihomo, workdir)
    except PreflightError as exc:
        raise ApplyError("节点预检失败：%s" % exc) from exc
    name = item.get("name") or uid
    bad = [node["name"] for node in result["static_bad"]] + list(result["runtime_bad"])
    try:
        merge = build_merge(root)
        script = build_script(root, exclusions={name: bad})
    except Exception as exc:
        raise ApplyError("生成全局扩展失败：%s" % exc) from exc
    return {
        "merge": merge,
        "script": script,
        "profile_uid": uid,
        "profile_name": name,
        "settings": snapshot_settings(appdir),
        "expected_proxies": len(result["usable"]),
        "proxy_names": [node["name"] for node in result["usable"]],
        "proxies": result["usable"],
        "expected_rules": len(load_rules(root)),
        "preflight": {
            "total": result["total"],
            "static_bad": [node["name"] for node in result["static_bad"]],
            "runtime_bad": list(result["runtime_bad"]),
            "usable": len(result["usable"]),
        },
    }


def _group(groups, name):
    for item in groups:
        if item.get("name") == name:
            return item
    raise ApplyError("缺少策略组：%s" % name)


def verify_config(config, expected_proxies, expected_rules):
    """校验 Verge 生成的 clash-verge.yaml 是否符合 MVP 固定契约。"""
    if not isinstance(config, dict):
        raise ApplyError("clash-verge.yaml 顶层不是映射")
    if config.get("mixed-port") != 7897:
        raise ApplyError("mixed-port 不是 7897：%r" % config.get("mixed-port"))
    if config.get("mode") != "rule":
        raise ApplyError("mode 不是 rule：%r" % config.get("mode"))
    if config.get("ipv6") is not False:
        raise ApplyError("ipv6 不是 false")
    if config.get("allow-lan") is not False:
        raise ApplyError("allow-lan 不是 false")
    tun = config.get("tun")
    if not isinstance(tun, dict) or tun.get("enable") is not True or tun.get("stack") != "gvisor":
        raise ApplyError("tun.enable 不是 true 或 stack 不是 gvisor")
    dns = config.get("dns")
    if not isinstance(dns, dict) or dns.get("listen") not in ("0.0.0.0:1053", "127.0.0.1:1053"):
        raise ApplyError("dns.listen 不是 0.0.0.0:1053 或 127.0.0.1:1053")
    proxies = config.get("proxies")
    if not isinstance(proxies, list) or len(proxies) != expected_proxies:
        raise ApplyError("节点数不是 %d：%r" % (
            expected_proxies, len(proxies) if isinstance(proxies, list) else proxies
        ))
    groups = config.get("proxy-groups")
    if not isinstance(groups, list) or [g.get("name") for g in groups] != list(GROUP_ORDER):
        raise ApplyError("策略组名称或顺序不符合固定契约")
    proxy_group = _group(groups, "PROXY")
    if proxy_group.get("type") != "select" or proxy_group.get("proxies") != (
        ["自动选择"] + list(REGION_GROUPS) + ["DIRECT"]
    ):
        raise ApplyError("PROXY 组成员或类型不符合契约")
    google = _group(groups, "Google")
    if google.get("type") != "fallback" or google.get("proxies") != list(GOOGLE_FALLBACK):
        raise ApplyError("Google 回退顺序不符合契约")
    auto = _group(groups, "自动选择")
    if (
        auto.get("type") != "url-test"
        or auto.get("url") != URL_TEST
        or auto.get("interval") != 300
        or auto.get("tolerance") != 50
        or len(auto.get("proxies") or []) != expected_proxies
    ):
        raise ApplyError("自动选择组不符合契约")
    openai = _group(groups, "OpenAI")
    if (
        openai.get("type") != "fallback"
        or openai.get("proxies") != list(OPENAI_FALLBACK)
        or openai.get("url") != URL_TEST
        or openai.get("interval") != 300
    ):
        raise ApplyError("OpenAI 回退顺序或类型不符合契约")
    for name in ("Claude", "Cursor"):
        group = _group(groups, name)
        if group.get("type") != "select" or group.get("proxies") != [
            "自动选择"
        ] + list(REGION_GROUPS):
            raise ApplyError("%s 组成员或类型不符合契约" % name)
    for name in REGION_GROUPS:
        group = _group(groups, name)
        if (
            group.get("type") != "url-test"
            or group.get("url") != URL_TEST
            or group.get("interval") != 300
            or group.get("tolerance") != 50
            or not group.get("proxies")
        ):
            raise ApplyError("%s 组为空或测速契约不符" % name)
    providers = config.get("rule-providers")
    if not isinstance(providers, dict) or set(providers) != set(PROVIDERS):
        raise ApplyError("rule-providers 不是且仅是两个内嵌 Provider")
    rules = config.get("rules")
    if not isinstance(rules, list) or len(rules) != expected_rules:
        raise ApplyError("规则数不是 %d：%r" % (
            expected_rules, len(rules) if isinstance(rules, list) else rules
        ))
    if rules[-1] != "MATCH,PROXY" or any(rule == "MATCH,PROXY" for rule in rules[:-1]):
        raise ApplyError("MATCH,PROXY 必须是唯一且最后一条")
    return True


def _switch_current(profiles_path, uid):
    if not isinstance(uid, str) or not uid or any(ch in uid for ch in ("\r", "\n", "\x00")):
        raise ApplyError("非法的 profile UID：%r" % (uid,))
    text = profiles_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    pattern = re.compile(r"^current[ \t]*:.*$", re.MULTILINE)
    if not pattern.search(text):
        raise ApplyError("profiles.yaml 缺少 current")
    replacement = "current: %s" % uid
    text = pattern.sub(lambda _match: replacement, text, count=1)
    write_atomic(profiles_path, text)


def _wait_for_config(appdir, expected_proxies, expected_rules, timeout, sleep,
                     min_mtime_ns=None):
    deadline = time.monotonic() + timeout
    last_error = None
    runtime = Path(appdir) / "clash-verge.yaml"
    while True:
        try:
            if min_mtime_ns is not None:
                if runtime.stat().st_mtime_ns <= min_mtime_ns:
                    raise ApplyError("clash-verge.yaml 尚未重新生成")
            data = _read_yaml(runtime)
            verify_config(data, expected_proxies, expected_rules)
            return True
        except ApplyError as exc:
            last_error = exc
        except OSError as exc:
            last_error = ApplyError("无法读取 clash-verge.yaml：%s" % exc)
        if time.monotonic() >= deadline:
            raise ApplyError("等待新配置超时：%s" % last_error)
        sleep(0.5)


def apply_migration(appdir, plan, backup_dir, reload=None, dry_run=False,
                    verify_timeout=45, sleep=time.sleep, stop=None):
    """执行迁移；任何异常都恢复备份（dry_run 不写文件）。"""
    appdir = Path(appdir)
    if dry_run:
        return {
            "dry_run": True,
            "profile_uid": plan["profile_uid"],
            "expected_proxies": plan["expected_proxies"],
            "expected_rules": plan["expected_rules"],
            "merge_bytes": len(plan["merge"].encode("utf-8")),
            "script_bytes": len(plan["script"].encode("utf-8")),
        }
    if backup_dir is None:
        raise ApplyError("apply 模式必须提供备份目录")
    print("[1/6] 备份到 %s" % backup_dir, flush=True)
    manifest = backup(appdir, backup_dir)
    original_current = _read_yaml(appdir / "profiles.yaml").get("current")
    try:
        if stop is not None:
            print("[2/6] 停止 Verge 并写入全局 Merge/Script", flush=True)
            stop()
        else:
            print("[2/6] 写入全局 Merge/Script", flush=True)
        write_atomic(appdir / "profiles" / "Merge.yaml", plan["merge"])
        write_atomic(appdir / "profiles" / "Script.js", plan["script"])
        print("[3/6] 切换 current -> %s" % plan["profile_uid"], flush=True)
        _switch_current(appdir / "profiles.yaml", plan["profile_uid"])
        print("[4/6] 保留 TUN/系统代理/混合端口设置", flush=True)
        for key, value in (plan.get("settings") or {}).items():
            set_setting(appdir / "verge.yaml", key, value)
        if reload is not None:
            print("[5/6] 重启 Verge，等待生成新配置", flush=True)
            runtime = appdir / "clash-verge.yaml"
            before_mtime = runtime.stat().st_mtime_ns if runtime.is_file() else None
            reload()
            if verify_timeout is not None:
                _wait_for_config(
                    appdir, plan["expected_proxies"], plan["expected_rules"],
                    verify_timeout, sleep, min_mtime_ns=before_mtime,
                )
            print("[6/6] 校验通过", flush=True)
    except Exception as exc:
        try:
            restore(appdir, backup_dir)
        except Exception as restore_exc:
            raise ApplyError("%s；自动回滚也失败：%s" % (exc, restore_exc)) from exc
        if reload is not None:
            try:
                reload()
            except Exception:
                pass
        raise ApplyError("%s；已回滚到迁移前文件" % exc) from exc
    return {
        "ok": True,
        "backup": str(backup_dir),
        "profile_uid": plan["profile_uid"],
        "profile_name": plan["profile_name"],
        "previous_current": original_current,
        "expected_proxies": plan["expected_proxies"],
        "expected_rules": plan["expected_rules"],
        "preflight": plan.get("preflight"),
        "files": manifest["files"],
    }


def stop_verge(wait=0.5):
    """按镜像名结束 Verge UI/核心，释放 profiles 文件句柄。"""
    for image in RESTART_IMAGES:
        subprocess.run(
            ["taskkill", "/IM", image, "/F"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            **win_ps.hidden_subprocess_kwargs(),
        )
    if wait:
        time.sleep(wait)


def restart_verge(task_name="Clash Verge (Admin)", wait=3.0):
    """强制结束 Verge UI/核心，再用计划任务以管理员身份启动。"""
    stop_verge(wait=0)
    time.sleep(wait)
    proc = subprocess.run(
        ["schtasks", "/Run", "/TN", task_name],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=15,
        **win_ps.hidden_subprocess_kwargs(),
    )
    output = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise ApplyError("启动 Verge 计划任务失败：%s" % output)


def main(argv=None):
    parser = argparse.ArgumentParser(description="把仓库 MVP 设置应用到 Verge 全局扩展")
    parser.add_argument("--appdir", type=Path, default=None)
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--mihomo", type=Path, default=DEFAULT_MIHOMO)
    parser.add_argument("--workdir", type=Path, default=None)
    parser.add_argument("--profile", default=None, help="目标 profile UID；默认当前 profile")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--backup-dir", type=Path, default=None)
    parser.add_argument("--rollback", type=Path, default=None)
    parser.add_argument("--restart", action="store_true")
    args = parser.parse_args(argv)
    appdir = args.appdir or appdata_root()

    try:
        if args.rollback:
            if args.restart:
                stop_verge()
            restore(appdir, args.rollback)
            if args.restart:
                restart_verge()
            print("已从 %s 恢复" % args.rollback, flush=True)
            return 0
        plan = prepare_plan(appdir, args.root, args.mihomo, args.workdir, args.profile)
        print(
            "预检：总节点 %(total)d，静态剔除 %(static_bad)d，运行时剔除 %(runtime_bad)d，可用 %(usable)d"
            % {
                "total": plan["preflight"]["total"],
                "static_bad": len(plan["preflight"]["static_bad"]),
                "runtime_bad": len(plan["preflight"]["runtime_bad"]),
                "usable": plan["preflight"]["usable"],
            }
        )
        if args.dry_run or not args.apply:
            result = apply_migration(appdir, plan, None, dry_run=True)
            print("dry-run：Merge %d 字节，Script %d 字节；未写入" % (
                result["merge_bytes"], result["script_bytes"]
            ))
            return 0
        backup_dir = args.backup_dir or (
            appdir.parent / ("clash-verge-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        )
        result = apply_migration(
            appdir, plan, backup_dir,
            reload=restart_verge if args.restart else None,
            verify_timeout=45 if args.restart else None,
            stop=stop_verge if args.restart else None,
        )
        print("迁移完成：profile=%s，节点=%d，备份=%s" % (
            result["profile_name"], result["expected_proxies"], result["backup"]
        ))
        return 0
    except ApplyError as exc:
        print("迁移失败：%s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
