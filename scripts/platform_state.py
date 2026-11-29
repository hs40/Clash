"""平台运行状态目录与报告保留（S2/S3 公共基础设施）。"""

import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from yaml_io import PLATFORMS, PlatformError

DEFAULT_KEEP = 5


class StateError(PlatformError):
    """状态目录不可用或结构不符合契约。"""


def state_dir(value=None):
    if value:
        return Path(value)
    env = os.environ.get("CLASH_PLATFORM_STATE")
    if env:
        return Path(env)
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise StateError("LOCALAPPDATA 未设置，无法定位平台状态目录")
    return Path(local) / "ClashPlatform"


def _platform(platform):
    if platform not in PLATFORMS:
        raise StateError("未知平台：%r" % platform)
    return platform


def _stamp(now=None):
    return (now or datetime.now()).strftime("%Y%m%d-%H%M%S-%f")


def create_run(platform, state=None, now=None):
    """创建一次运行目录和独立备份目录；报告与备份分开保留。"""
    platform = _platform(platform)
    root = state_dir(state) / platform
    stamp = _stamp(now)
    run = root / "runs" / stamp
    backup = root / "backups" / stamp
    run.mkdir(parents=True, exist_ok=False)
    backup.mkdir(parents=True, exist_ok=False)
    return {"run": run, "backup": backup, "report": run / "report.json", "diff": run / "config.diff"}


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def read_json(path, missing_ok=False):
    path = Path(path)
    if missing_ok and not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StateError("无法读取状态文件 %s：%s" % (path, exc)) from exc


def prune_runs(platform, keep=DEFAULT_KEEP, state=None):
    """只清理报告目录，保留 backups 目录，避免删除可回滚备份。"""
    platform = _platform(platform)
    if keep < 1:
        raise StateError("keep 必须 >= 1")
    runs = state_dir(state) / platform / "runs"
    if not runs.is_dir():
        return []
    candidates = sorted((p for p in runs.iterdir() if p.is_dir()), key=lambda p: p.name)
    removed = []
    for path in candidates[:-keep]:
        shutil.rmtree(path)
        removed.append(path)
    return removed


def latest_run(platform, state=None):
    platform = _platform(platform)
    runs = state_dir(state) / platform / "runs"
    if not runs.is_dir():
        return None
    candidates = sorted((p for p in runs.iterdir() if p.is_dir()), key=lambda p: p.name)
    return candidates[-1] if candidates else None


def list_backups(platform, state=None, limit=5):
    """按时间倒序列出最近可回滚备份（读取 manifest.yaml 或 openclash.json 摘要）。"""
    import yaml

    platform = _platform(platform)
    backups_dir = state_dir(state) / platform / "backups"
    if not backups_dir.is_dir():
        return []
    candidates = sorted(
        (p for p in backups_dir.iterdir() if p.is_dir()),
        key=lambda p: p.name,
        reverse=True,
    )
    items = []
    for path in candidates:
        manifest_yaml = path / "manifest.yaml"
        openclash_json = path / "openclash.json"
        if platform == "windows" and manifest_yaml.is_file():
            created = path.name
            file_count = 0
            try:
                data = yaml.safe_load(manifest_yaml.read_text(encoding="utf-8")) or {}
                created = str(data.get("created") or path.name)
                file_count = len(data.get("files") or {})
            except Exception:
                pass
            summary = "Verge 备份（%d 个文件）" % file_count
        elif platform == "openclash" and openclash_json.is_file():
            created = path.name
            old_cfg = ""
            try:
                data = json.loads(openclash_json.read_text(encoding="utf-8"))
                created = str(data.get("created") or path.name)
                old_cfg = str(data.get("old_config_path") or "")
            except Exception:
                pass
            summary = "OpenClash 备份（原配置 %s）" % (old_cfg or "未知")
        else:
            continue
        items.append(
            {
                "name": path.name,
                "path": str(path),
                "created": created,
                "summary": summary,
                "latest": len(items) == 0,
            }
        )
        if limit and len(items) >= limit:
            break
    return items


def latest_backup(platform, state=None):
    """返回最新一份有效可回滚备份目录路径；无备份时抛 StateError。"""
    items = list_backups(platform, state=state, limit=1)
    if not items:
        raise StateError("未找到 %s 平台的可回滚备份" % platform)
    return Path(items[0]["path"])
