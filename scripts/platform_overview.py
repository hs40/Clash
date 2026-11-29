"""F4 双端统一状态总览与配置漂移检测（CLI 与 Windows 桌面托盘共用）。"""

from datetime import datetime
from pathlib import Path

import platform_diff
import platform_openclash
import platform_windows
import verge_global
from yaml_io import REPO_ROOT, PlatformError


def _rules_sha(rules):
    return platform_diff.sha256_text("\n".join(str(r) for r in (rules or [])))


def check_windows_drift(runtime_config, root=REPO_ROOT):
    """对比运行中 clash-verge.yaml 与仓库最新规则/策略组契约，返回漂移摘要。"""
    if not isinstance(runtime_config, dict) or not runtime_config:
        return {"in_sync": False, "reasons": ["运行时配置为空或未加载"]}
    expected_rules = verge_global.load_rules(Path(root))
    expected_sha = _rules_sha(expected_rules)
    actual_rules = runtime_config.get("rules") or []
    actual_sha = _rules_sha(actual_rules)
    actual_groups = [
        g.get("name") for g in (runtime_config.get("proxy-groups") or [])
        if isinstance(g, dict)
    ]
    reasons = []
    if actual_sha != expected_sha:
        reasons.append(
            "规则已漂移（运行 %d 条 vs 仓库 %d 条）" % (len(actual_rules), len(expected_rules))
        )
    if actual_groups != list(verge_global.GROUP_ORDER):
        reasons.append("策略组顺序与仓库基线不一致")
    return {
        "in_sync": not reasons,
        "reasons": reasons,
        "actual_rules_sha256": actual_sha[:12],
        "expected_rules_sha256": expected_sha[:12],
    }


def check_openclash_drift(state):
    """检查 OpenClash 是否运行在平台托管配置上。"""
    if not isinstance(state, dict):
        return {"in_sync": False, "reasons": ["未取得 OpenClash 状态"]}
    reasons = []
    cfg_path = state.get("config_path") or ""
    if cfg_path != platform_openclash.NEW_CONFIG:
        reasons.append("当前未启用托管配置（%s）" % (cfg_path or "未知"))
    if not state.get("port_open"):
        reasons.append("代理端口 %d 未监听" % platform_openclash.PORT)
    return {"in_sync": not reasons, "reasons": reasons}


def collect_windows_overview(appdir, root=REPO_ROOT, status_fn=None, runtime_fn=None):
    """采集 Windows 端状态与配置漂移；绝不抛出未捕获异常。"""
    try:
        status = (status_fn or platform_windows.status_windows)(appdir)
    except Exception as exc:
        return {
            "platform": "windows",
            "reachable": False,
            "ok": False,
            "error": str(exc),
            "drift": {"in_sync": False, "reasons": [str(exc)]},
        }
    try:
        runtime = (runtime_fn or platform_windows.read_runtime_config)(appdir)
        drift = check_windows_drift(runtime, root=root)
    except Exception as exc:
        drift = {"in_sync": False, "reasons": [str(exc)]}

    ipv6_enabled = sorted(
        name for name, enabled in (status.get("ipv6") or {}).items() if enabled
    )
    ok = bool(status.get("ok") and status.get("dns_guard_ok") and not ipv6_enabled)
    return {
        "platform": "windows",
        "reachable": True,
        "ok": ok,
        "status": status,
        "ipv6_enabled": ipv6_enabled,
        "drift": drift,
    }


def collect_openclash_overview(ssh, status_fn=None):
    """采集 OpenClash 端状态；SSH 不可达（如外出不在家）时优雅降级。"""
    try:
        state = (status_fn or platform_openclash.status_openclash)(ssh)
    except (PlatformError, OSError, ValueError) as exc:
        return {
            "platform": "openclash",
            "reachable": False,
            "ok": False,
            "error": str(exc),
            "drift": {"in_sync": False, "reasons": ["SSH 不可达"]},
        }
    drift = check_openclash_drift(state)
    return {
        "platform": "openclash",
        "reachable": True,
        "ok": bool(state.get("ok")),
        "status": state,
        "drift": drift,
    }


def collect_overview(
    root=REPO_ROOT,
    appdir=None,
    ssh=None,
    include_openclash=True,
    windows_collector=None,
    openclash_collector=None,
):
    """聚合双端状态与漂移摘要，供 status --platform all 和 GUI 共用。"""
    win = (
        windows_collector()
        if windows_collector is not None
        else collect_windows_overview(appdir, root=root)
    )
    platforms = {"windows": win}
    if include_openclash:
        oc = (
            openclash_collector()
            if openclash_collector is not None
            else collect_openclash_overview(ssh)
        )
        platforms["openclash"] = oc
    return {
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "platforms": platforms,
        "all_ok": all(item.get("ok") for item in platforms.values()),
        "all_in_sync": all(
            (item.get("drift") or {}).get("in_sync") for item in platforms.values()
        ),
    }


def render_overview(overview):
    """格式化为人类可读的中文双端总览表。"""
    lines = ["双端状态总览（%s）" % overview.get("checked_at", "")]
    for name, item in (overview.get("platforms") or {}).items():
        if not item.get("reachable"):
            lines.append("- %s：不可达（%s）" % (name, item.get("error") or "未知错误"))
            continue
        drift = item.get("drift") or {}
        sync_label = "已同步" if drift.get("in_sync") else "有漂移（%s）" % "；".join(drift.get("reasons") or [])
        if name == "windows":
            cfg = (item.get("status") or {}).get("config") or {}
            dns_label = "OK" if (item.get("status") or {}).get("dns_guard_ok") else "未就绪"
            lines.append(
                "- windows：%s | 端口 %s | 节点 %s | 规则 %s | DNS 护栏 %s | %s"
                % (
                    "正常" if item.get("ok") else "异常",
                    cfg.get("mixed_port"),
                    cfg.get("proxies"),
                    cfg.get("rules"),
                    dns_label,
                    sync_label,
                )
            )
        else:
            st = item.get("status") or {}
            lines.append(
                "- openclash：%s | 端口监听 %s | 当前配置 %s | %s"
                % (
                    "正常" if item.get("ok") else "异常",
                    "是" if st.get("port_open") else "否",
                    st.get("config_path"),
                    sync_label,
                )
            )
    return "\n".join(lines)
