"""个人网络部署平台 CLI：status / plan / deploy / rollback / verify / backups / explain。

默认命令是只读的 plan；deploy 必须显式 --apply，并在写任何文件前确认一次。
--yes 仅用于负责人已批准的非交互运行或测试。
"""

import argparse
import ctypes
import getpass
import json
import os
import sys
from pathlib import Path

import explain as explain_mod
import platform_diff
import platform_openclash
import platform_overview
import platform_state
import platform_windows
import verge_apply
from platform_ssh import DEFAULT_HOST, DEFAULT_PORT, DEFAULT_USER, SshRunner
from yaml_io import PLATFORMS, REPO_ROOT, PlatformError

ROOT = REPO_ROOT
DEFAULT_MIHOMO = verge_apply.DEFAULT_MIHOMO
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_UNCONFIRMED = 4


def _parser():
    parser = argparse.ArgumentParser(
        description="个人网络部署平台：Windows Clash Verge + iStoreOS OpenClash"
    )
    parser.add_argument(
        "command", nargs="?", default="plan",
        choices=("status", "plan", "deploy", "rollback", "verify", "backups", "explain"),
        help="默认 plan（只读）",
    )
    parser.add_argument("target", nargs="?", default=None,
                        help="explain 子命令的目标域名或 IP")
    parser.add_argument("--platform", choices=PLATFORMS + ("all",), default=None)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--state", type=Path, default=None,
                        help="状态目录；默认 LOCALAPPDATA 下的 ClashPlatform")
    parser.add_argument("--appdir", type=Path, default=None,
                        help="Clash Verge AppData 目录")
    parser.add_argument("--mihomo", type=Path, default=DEFAULT_MIHOMO)
    parser.add_argument("--workdir", type=Path, default=None)
    parser.add_argument("--profile", default=None, help="目标 Verge profile UID")
    parser.add_argument("--node-source", type=Path, default=None,
                        help="可选：覆盖 OpenClash 节点来源的本地 FIB profile（也可用 CLASH_NODE_SOURCE）；不指定时默认保留设备原有节点")
    parser.add_argument("--backup-dir", type=Path, default=None)
    parser.add_argument("--latest", action="store_true",
                        help="rollback 时自动选择最近一次备份")
    parser.add_argument("--limit", type=int, default=5,
                        help="backups 最多显示的条数（默认 5）")
    parser.add_argument("--live", action="store_true",
                        help="explain 时联动本机 Mihomo 控制接口解析当前活跃叶子节点")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--diff", action="store_true", help="plan 时输出完整脱敏 diff")
    return parser


def _require_platform(args, parser, allow_all=False):
    if not args.platform:
        parser.error("%s 需要指定 --platform" % args.command)
    if args.platform == "all" and not allow_all:
        parser.error("%s 不支持 --platform all，请显式指定 windows 或 openclash" % args.command)
    return args.platform


def _appdir(args):
    return args.appdir or verge_apply.appdata_root()


def _workdir(args):
    return args.workdir


def _ssh(args):
    return SshRunner(
        host=os.environ.get("CLASH_SSH_HOST", DEFAULT_HOST),
        user=os.environ.get("CLASH_SSH_USER", DEFAULT_USER),
        port=int(os.environ.get("CLASH_SSH_PORT", str(DEFAULT_PORT))),
        known_hosts=os.environ.get("CLASH_SSH_KNOWN_HOSTS") or None,
    )


def _node_source(args, parser=None):
    value = args.node_source or os.environ.get("CLASH_NODE_SOURCE")
    return Path(value) if value else None


def _public_plan(platform, plan):
    if platform == "windows":
        verge = plan["verge"]
        return {
            "platform": "windows",
            "profile": verge.get("profile_name"),
            "profile_uid": verge.get("profile_uid"),
            "proxies": verge.get("expected_proxies"),
            "rules": verge.get("expected_rules"),
            "summary": plan.get("summary"),
            "ipv6_enabled": plan.get("ipv6_enabled"),
            "dns_guard_ok": plan.get("dns_guard_ok"),
        }
    built = plan["built"]
    return {
        "platform": "openclash",
        "target": platform_openclash.NEW_CONFIG,
        "port": platform_openclash.PORT,
        "current_config": plan["state"].get("config_path"),
        "node_source_mode": built.get("node_source_mode", "local"),
        "node_source": built.get("node_source"),
        "dns_listen": built.get("dns_listen"),
        "total": built.get("total"),
        "usable": built.get("usable"),
        "static_bad": len(built.get("static_bad") or []),
        "summary": plan.get("summary"),
    }


def _print_plan(platform, plan, show_diff=False):
    print(platform_diff.render_summary(plan["summary"], platform), flush=True)
    if platform == "windows":
        print("目标 profile：%s；可用节点 %d；规则 %d" % (
            plan["verge"].get("profile_name"),
            plan["verge"].get("expected_proxies"),
            plan["verge"].get("expected_rules"),
        ), flush=True)
        if plan.get("ipv6_enabled"):
            print("将关闭物理网卡 IPv6：%s" % "、".join(plan["ipv6_enabled"]), flush=True)
        print("DNS 护栏：%s" % ("已就绪" if plan.get("dns_guard_ok") else "将补齐"), flush=True)
    else:
        built = plan["built"]
        source_mode = built.get("node_source_mode")
        source_label = built.get("node_source") or plan["state"].get("config_path")
        if source_mode == "remote":
            print("节点来源：保留设备原有节点（%s）" % source_label, flush=True)
        elif source_label:
            print("节点来源：本地文件（%s）" % source_label, flush=True)
        print("目标：%s；端口 %d；DNS %s" % (
            platform_openclash.NEW_CONFIG, platform_openclash.PORT, built.get("dns_listen")
        ), flush=True)
        print("节点：总 %d，静态过滤 %d，可用 %d" % (
            built.get("total"), len(built.get("static_bad") or []), built.get("usable")
        ), flush=True)
    if show_diff:
        print("", flush=True)
        print(plan.get("diff") or "配置内容无变化", flush=True)


def _windows_admin_error():
    """Windows 部署/回滚需要 High/System 完整性；Low 会被 MIC 拒绝写入。"""
    if os.name != "nt":
        return None
    try:
        level = platform_windows.integrity_level()
    except Exception as exc:
        return "无法确认 Windows 管理员权限：%s" % exc
    if level in ("high", "system"):
        return None
    return (
        "Windows 部署需要管理员权限：当前 Python 进程完整性级别为 %s。"
        "请用 deploy-windows.cmd，或在“以管理员身份运行”的 PowerShell 中运行。" % level
    )


def _stdin_is_console():
    if os.name != "nt":
        return sys.stdin.isatty()
    try:
        handle = ctypes.windll.kernel32.GetStdHandle(-10)
        mode = ctypes.c_uint()
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    except Exception:
        return False


def _confirm(args, action):
    if args.yes:
        return True
    if not _stdin_is_console():
        print("未检测到交互终端；非交互%s必须显式 --yes" % action, file=sys.stderr, flush=True)
        return False
    try:
        answer = input("确认%s？输入 y 继续：" % action).strip().lower()
    except EOFError:
        return False
    return answer == "y"


def _make_plan(args, parser):
    if args.platform == "windows":
        return platform_windows.plan_windows(
            _appdir(args), args.root, args.mihomo, _workdir(args), args.profile
        )
    return platform_openclash.plan_openclash(
        args.root, _node_source(args, parser), _ssh(args)
    )


def cmd_status(args, parser):
    platform = _require_platform(args, parser, allow_all=True)
    if platform == "all":
        overview = platform_overview.collect_overview(
            root=args.root,
            appdir=_appdir(args),
            ssh=_ssh(args),
            include_openclash=True,
        )
        if args.json:
            print(json.dumps(overview, ensure_ascii=False, indent=2), flush=True)
        else:
            print(platform_overview.render_overview(overview), flush=True)
        return EXIT_OK
    if platform == "windows":
        result = platform_windows.status_windows(_appdir(args))
    else:
        result = platform_openclash.status_openclash(_ssh(args))
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return EXIT_OK


def cmd_plan(args, parser):
    platform = _require_platform(args, parser, allow_all=False)
    if platform == "openclash":
        _node_source(args, parser)
    plan = _make_plan(args, parser)
    if args.json:
        print(json.dumps(_public_plan(platform, plan), ensure_ascii=False, indent=2),
              flush=True)
    else:
        _print_plan(platform, plan, args.diff)
    return EXIT_OK


def _prompt_openclash_proxy_auth(ssh, attempts=3):
    """部署前交互获取并预检一次性 7893 代理凭据，避免凭据错误导致无谓重启与回滚。"""
    print(
        "检测到 OpenClash 代理端口 %d 开启了认证（可在 OpenClash LuCI「全局设置 -> 访问控制」查看）。"
        % platform_openclash.PORT,
        flush=True,
    )
    for idx in range(1, attempts + 1):
        try:
            first = input("请输入代理用户名（或直接输入 用户名:密码，留空取消部署）：").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        if not first:
            return None
        if ":" in first:
            candidate = first
        else:
            try:
                secret = getpass.getpass("请输入代理密码（输入不回显）：")
            except (EOFError, KeyboardInterrupt):
                return None
            candidate = "%s:%s" % (first, secret)
        ok, detail = platform_openclash.verify_proxy_auth(ssh, candidate)
        if ok:
            print("代理凭据预检通过，开始部署 OpenClash...", flush=True)
            return candidate
        print(
            "代理凭据预检未通过（第 %d/%d 次）：%s" % (idx, attempts, detail),
            file=sys.stderr,
            flush=True,
        )
    return None


def cmd_deploy(args, parser):
    platform = _require_platform(args, parser, allow_all=False)
    if not args.apply:
        print("部署必须显式 --apply；当前未做任何修改", file=sys.stderr, flush=True)
        return EXIT_UNCONFIRMED
    if not args.yes and not _stdin_is_console():
        print("未检测到交互终端；非交互部署必须显式 --yes", file=sys.stderr, flush=True)
        return EXIT_UNCONFIRMED
    if platform == "openclash":
        _node_source(args, parser)

    plan = _make_plan(args, parser)
    summary = plan.get("summary") or {}
    if not summary.get("has_changes"):
        print(platform_diff.render_summary(summary, platform), flush=True)
        print("没有需要变更的配置，已结束。", flush=True)
        return EXIT_OK
    if platform == "windows":
        error = _windows_admin_error()
        if error:
            print(error, file=sys.stderr, flush=True)
            return EXIT_FAIL
    _print_plan(platform, plan)
    if not _confirm(args, "部署"):
        print("已取消，未做任何修改", file=sys.stderr, flush=True)
        return EXIT_UNCONFIRMED

    ssh = _ssh(args) if platform == "openclash" else None
    one_time_proxy_auth = None
    if platform == "openclash" and not os.environ.get(platform_openclash.PROXY_AUTH_ENV):
        if _stdin_is_console() and platform_openclash.proxy_requires_auth(ssh):
            one_time_proxy_auth = _prompt_openclash_proxy_auth(ssh)
            if not one_time_proxy_auth:
                print("未通过代理凭据预检，已取消部署，未做任何修改", file=sys.stderr, flush=True)
                return EXIT_UNCONFIRMED

    run = platform_state.create_run(platform, state=args.state)
    platform_state.write_text(run["diff"], plan.get("diff") or "配置内容无变化\n")
    report = {
        "command": "deploy",
        "platform": platform,
        "started": run["run"].name,
        "plan": _public_plan(platform, plan),
        "backup": str(run["backup"]),
        "rolled_back": False,
    }
    try:
        if platform == "windows":
            applied = platform_windows.apply_windows(
                _appdir(args), plan, run["backup"], reload=verge_apply.restart_verge
            )
            report["applied"] = applied
            verification = platform_windows.verify_windows(
                _appdir(args), applied["proxies"], applied["rules"]
            )
            report["verify"] = verification
            report["ok"] = bool(verification.get("passed"))
            if not report["ok"]:
                report["note"] = "配置已保留；是否回滚等待负责人确认"
        else:
            applied = platform_openclash.apply_openclash(ssh, plan, run["backup"])
            report["applied"] = applied
            verification = platform_openclash.verify_openclash(
                ssh, proxy_auth=one_time_proxy_auth
            )
            report["verify"] = verification
            if verification.get("passed"):
                report["ok"] = True
            else:
                try:
                    platform_openclash.rollback_openclash(ssh, run["backup"])
                    report["rolled_back"] = True
                    report["note"] = "部署后验收失败，已自动恢复旧配置"
                except Exception as exc:
                    report["rollback_error"] = str(exc)
                    report["note"] = "验收失败且自动回滚失败，需要人工处理"
                report["ok"] = False
    except Exception as exc:
        report["ok"] = False
        report["error"] = str(exc)
        if getattr(exc, "restored", None) is not None:
            report["rolled_back"] = bool(exc.restored)
        print("部署失败：%s" % exc, file=sys.stderr, flush=True)
    finally:
        one_time_proxy_auth = None
    platform_state.write_json(run["report"], report)
    platform_state.prune_runs(platform, state=args.state)
    print("报告：%s" % run["report"], flush=True)
    if report.get("ok"):
        print("部署完成", flush=True)
        return EXIT_OK
    if report.get("note"):
        print("结果：%s" % report["note"], file=sys.stderr, flush=True)
    verify = report.get("verify")
    if isinstance(verify, dict):
        for key in ("device_http", "http", "dns", "exit"):
            item = verify.get(key)
            if isinstance(item, dict) and item.get("passed") is not True:
                detail = item.get("detail") or ("状态 %r != %r" % (item.get("status"), item.get("expected")))
                print("  验收未通过[%s]：%s" % (key, detail), file=sys.stderr, flush=True)
    return EXIT_FAIL


def cmd_backups(args, parser):
    platform = _require_platform(args, parser, allow_all=False)
    items = platform_state.list_backups(platform, state=args.state, limit=max(1, args.limit))
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2), flush=True)
        return EXIT_OK
    if not items:
        print("未找到 %s 平台的可回滚备份" % platform, flush=True)
        return EXIT_OK
    for idx, item in enumerate(items, 1):
        tag = " [最新]" if item.get("latest") else ""
        print("%d. %s%s | %s | %s" % (idx, item["created"], tag, item["summary"], item["path"]), flush=True)
    return EXIT_OK


def cmd_rollback(args, parser):
    platform = _require_platform(args, parser, allow_all=False)
    if args.latest and args.backup_dir:
        parser.error("rollback 不能同时指定 --latest 与 --backup-dir")
    if args.latest:
        backup_dir = platform_state.latest_backup(platform, state=args.state)
    elif args.backup_dir:
        backup_dir = Path(args.backup_dir)
    else:
        parser.error("rollback 需要 --backup-dir 或 --latest")
    if not backup_dir.is_dir():
        parser.error("备份目录不存在：%s" % backup_dir)
    if platform == "windows":
        error = _windows_admin_error()
        if error:
            print(error, file=sys.stderr, flush=True)
            return EXIT_FAIL
    if not args.yes and not _stdin_is_console():
        print("未检测到交互终端；非交互回滚必须显式 --yes", file=sys.stderr, flush=True)
        return EXIT_UNCONFIRMED
    print("将回滚到备份：%s" % backup_dir, flush=True)
    if not _confirm(args, "回滚"):
        print("已取消，未做任何修改", file=sys.stderr, flush=True)
        return EXIT_UNCONFIRMED
    if platform == "windows":
        result = platform_windows.rollback_windows(
            _appdir(args), backup_dir, reload=verge_apply.restart_verge
        )
    else:
        result = platform_openclash.rollback_openclash(_ssh(args), backup_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return EXIT_OK


def _verify_windows_once(args):
    runtime = platform_windows.read_runtime_config(_appdir(args))
    expected_proxies = len(runtime.get("proxies") or [])
    expected_rules = len(runtime.get("rules") or [])
    run = platform_state.latest_run("windows", state=args.state)
    if run and (run / "report.json").is_file():
        previous = platform_state.read_json(run / "report.json")
        applied = previous.get("applied") or {}
        expected_proxies = applied.get("proxies", expected_proxies)
        expected_rules = applied.get("rules", expected_rules)
    return platform_windows.verify_windows(
        _appdir(args), expected_proxies, expected_rules
    )


def cmd_verify(args, parser):
    platform = _require_platform(args, parser, allow_all=True)
    if platform == "all":
        results = {}
        try:
            results["windows"] = _verify_windows_once(args)
        except Exception as exc:
            results["windows"] = {"passed": False, "error": str(exc)}
        try:
            results["openclash"] = platform_openclash.verify_openclash(_ssh(args))
        except Exception as exc:
            results["openclash"] = {"passed": False, "reachable": False, "error": str(exc)}
        overall = all(bool(item.get("passed")) for item in results.values())
        payload = {"passed": overall, "platforms": results}
        print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        return EXIT_OK if overall else EXIT_FAIL

    if platform == "windows":
        try:
            result = _verify_windows_once(args)
        except Exception as exc:
            print("读取当前配置失败：%s" % exc, file=sys.stderr, flush=True)
            return EXIT_FAIL
    else:
        result = platform_openclash.verify_openclash(_ssh(args))
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    return EXIT_OK if result.get("passed") else EXIT_FAIL


def cmd_explain(args, parser):
    if not args.target:
        parser.error("explain 需要提供目标域名或 IP，例如：explain chatgpt.com")
    runtime_cfg = None
    if args.live:
        try:
            runtime_cfg = platform_windows.read_runtime_config(_appdir(args))
        except Exception:
            runtime_cfg = {}
    result = explain_mod.explain_target(
        args.target,
        root=args.root,
        live=args.live,
        mihomo_config=runtime_cfg,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    else:
        print(explain_mod.render_explain(result), flush=True)
    return EXIT_OK


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            return cmd_status(args, parser)
        if args.command == "plan":
            return cmd_plan(args, parser)
        if args.command == "deploy":
            return cmd_deploy(args, parser)
        if args.command == "rollback":
            return cmd_rollback(args, parser)
        if args.command == "backups":
            return cmd_backups(args, parser)
        if args.command == "explain":
            return cmd_explain(args, parser)
        return cmd_verify(args, parser)
    except (PlatformError, OSError, ValueError) as exc:
        print("失败：%s" % exc, file=sys.stderr, flush=True)
        return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
