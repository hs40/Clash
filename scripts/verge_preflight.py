"""Verge 全局迁移的节点预检（VERGE-GLOBAL）。

预检分两步：
1. 静态过滤 reality-opts.short-id 不是 8/16 位十六进制的节点；
2. 对剩余节点逐个调用 mihomo -t，发现静态规则覆盖不到的问题。

任一节点无法加载都从可用节点中剔除并记录；全部不可用时中止迁移。
"""

import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

import win_ps
from yaml_io import PlatformError, load_yaml_dict

SHORT_ID_RE = re.compile(r"^(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{16})$")


class PreflightError(PlatformError):
    """预检输入或 mihomo 执行失败，不能继续迁移。"""


def valid_short_id(value):
    """REALITY short-id 缺省或空串视为未设置；否则必须是 8/16 位十六进制。"""
    if value is None or value == "":
        return True
    if not isinstance(value, str):
        return False
    return SHORT_ID_RE.match(value) is not None


def filter_bad_short_ids(proxies):
    """返回 (可用节点, 静态坏节点)，保持原始顺序。"""
    good = []
    bad = []
    for proxy in proxies:
        if not isinstance(proxy, dict):
            raise PreflightError("proxies 中存在非映射条目")
        reality = proxy.get("reality-opts")
        short_id = reality.get("short-id") if isinstance(reality, dict) else None
        if valid_short_id(short_id):
            good.append(proxy)
        else:
            bad.append(proxy)
    return good, bad


def build_probe_config(proxies):
    """构造只包含指定节点、不触发 GeoIP 下载的最小配置。"""
    if not proxies:
        raise PreflightError("探测配置不能为空")
    name = proxies[0]["name"]
    return {
        "mixed-port": 7897,
        "proxies": list(proxies),
        "proxy-groups": [{"name": "PROBE", "type": "select", "proxies": [name]}],
        "rules": ["MATCH,PROBE"],
    }


def run_mihomo(mihomo, config, workdir=None, timeout=20):
    """执行 mihomo -t，返回 (是否成功, 合并后的输出)；始终清理明文探针文件。"""
    mihomo = Path(mihomo)
    if not mihomo.is_file():
        raise PreflightError("找不到 Mihomo 内核：%s" % mihomo)

    temp_ctx = None
    if workdir is None:
        temp_ctx = tempfile.TemporaryDirectory(prefix="clash-preflight-")
        target_dir = Path(temp_ctx.name)
    else:
        target_dir = Path(workdir)
        target_dir.mkdir(parents=True, exist_ok=True)

    probe = target_dir / "mvp-probe.yaml"
    try:
        probe.write_text(
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
            newline="\n",
        )
        command = [str(mihomo), "-t", "-f", str(probe), "-d", str(target_dir)]
        try:
            proc = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                **win_ps.hidden_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise PreflightError("mihomo -t 超时（%s）" % mihomo) from exc
        output = proc.stdout.decode("utf-8", errors="replace")
        return proc.returncode == 0, output
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
        if temp_ctx is not None:
            temp_ctx.cleanup()


def preflight(profile_path, mihomo, workdir=None, runner=None, timeout=20):
    """读取单个 profile，返回预检结果；全部节点不可用时抛错。"""
    data = load_yaml_dict(Path(profile_path), unique_keys=False, error_cls=PreflightError)
    providers = data.get("proxy-providers")
    if providers:
        raise PreflightError("当前 profile 含 proxy-providers；全局脚本只支持 inline proxies")
    proxies = data.get("proxies")
    if not isinstance(proxies, list) or not proxies:
        raise PreflightError("profile 缺少非空 proxies 列表")

    good, static_bad = filter_bad_short_ids(proxies)
    if runner is None:
        def runner(binary, cfg, directory):
            return run_mihomo(binary, cfg, directory, timeout=timeout)

    runtime_bad = []
    usable = []
    first_output = ""
    target_dir = Path(workdir) if workdir is not None else None
    for proxy in good:
        try:
            ok, output = runner(mihomo, build_probe_config([proxy]), target_dir)
        except PreflightError:
            raise
        except Exception as exc:
            raise PreflightError("调用 mihomo 失败：%s" % exc) from exc
        if not first_output:
            first_output = output
        if ok:
            usable.append(proxy)
        else:
            runtime_bad.append(proxy["name"])

    if not usable:
        detail = first_output.strip().splitlines()[-1] if first_output.strip() else "无输出"
        raise PreflightError("预检后没有可用节点（mihomo 输出：%s）" % detail)

    return {
        "total": len(proxies),
        "static_bad": static_bad,
        "runtime_bad": runtime_bad,
        "usable": usable,
    }


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="Verge profile 节点预检")
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--mihomo", required=True, type=Path)
    parser.add_argument("--workdir", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        result = preflight(args.profile, args.mihomo, args.workdir)
    except PreflightError as exc:
        print("预检失败：%s" % exc, file=sys.stderr)
        return 2
    print(
        "预检通过：总节点 %d，静态剔除 %d，运行时剔除 %d，可用 %d"
        % (
            result["total"],
            len(result["static_bad"]),
            len(result["runtime_bad"]),
            len(result["usable"]),
        )
    )
    for item in result["static_bad"]:
        print("  静态剔除：%s（short-id=%r）" % (
            item["name"], (item.get("reality-opts") or {}).get("short-id")
        ))
    for name in result["runtime_bad"]:
        print("  运行时剔除：%s" % name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
