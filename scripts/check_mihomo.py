"""ENG-05 Mihomo 版本与二进制固定校验（接缝：S5）。"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

from yaml_io import REPO_ROOT, load_yaml_dict, sha256_file

ROOT = REPO_ROOT
OFFICIAL_PREFIX = "https://github.com/MetaCubeX/mihomo/releases/download/"
GEOIP_OFFICIAL_PREFIX = "https://github.com/MetaCubeX/meta-rules-dat/releases/download/"
MANIFEST_KEYS = (
    "version",
    "url",
    "archive_sha256",
    "executable",
    "executable_sha256",
)
GEOIP_MANIFEST_KEYS = ("url", "filename", "sha256")
VERSION_RE = re.compile(r"^v\d+\.\d+\.\d+$")
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_TEXT_RE = re.compile(r"\bMihomo Meta\s+(v\d+\.\d+\.\d+)\b")


class MihomoError(ValueError):
    """Mihomo 清单或二进制不满足固定版本策略。"""


def load_manifest(path):
    path = Path(path)
    try:
        data = load_yaml_dict(path, unique_keys=True, error_cls=MihomoError)
    except MihomoError as exc:
        raise MihomoError("无法读取 Mihomo 清单 %s：%s" % (path, exc)) from exc

    for key in MANIFEST_KEYS:
        if data.get(key) in (None, ""):
            raise MihomoError("Mihomo 清单缺少字段：%s" % key)
    for key in data:
        if key not in MANIFEST_KEYS:
            raise MihomoError("Mihomo 清单存在未登记字段：%s" % key)

    version = data["version"]
    if not isinstance(version, str) or not VERSION_RE.match(version):
        raise MihomoError("Mihomo version 必须是 vX.Y.Z：%r" % version)
    for key in ("archive_sha256", "executable_sha256"):
        value = data[key]
        if not isinstance(value, str) or not HASH_RE.match(value):
            raise MihomoError(
                "Mihomo %s 必须是 64 位小写十六进制 SHA-256" % key
            )
    url = data["url"]
    if (
        not isinstance(url, str)
        or not url.startswith(OFFICIAL_PREFIX)
        or ".." in url
        or ("/" + version + "/") not in url
    ):
        raise MihomoError("Mihomo url 必须指向对应版本的官方 release：%r" % url)
    executable = data["executable"]
    if (
        not isinstance(executable, str)
        or not executable
        or Path(executable).name != executable
    ):
        raise MihomoError("Mihomo executable 必须是无路径的文件名：%r" % executable)
    return data


def verify_archive(path, manifest):
    actual = sha256_file(path)
    if actual != manifest["archive_sha256"]:
        raise MihomoError(
            "Mihomo 压缩包 SHA-256 不匹配：期望 %s，实际 %s"
            % (manifest["archive_sha256"], actual)
        )
    return actual


def verify_executable(path, manifest):
    actual = sha256_file(path)
    if actual != manifest["executable_sha256"]:
        raise MihomoError(
            "Mihomo 可执行文件 SHA-256 不匹配：期望 %s，实际 %s"
            % (manifest["executable_sha256"], actual)
        )
    return actual


def parse_version(text):
    match = VERSION_TEXT_RE.search(text or "")
    return match.group(1) if match else None


def verify_binary(path, manifest, runner=None):
    verify_executable(path, manifest)
    runner = runner or subprocess.run
    try:
        completed = runner(
            [str(path), "-v"], capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MihomoError("无法执行 Mihomo -v：%s" % exc) from exc
    output = (completed.stdout or "") + (completed.stderr or "")
    if completed.returncode != 0:
        raise MihomoError(
            "Mihomo -v 退出码非零：%s" % completed.returncode
        )
    version = parse_version(output)
    if version is None:
        raise MihomoError("无法识别 Mihomo -v 版本：%s" % output.strip())
    if version != manifest["version"]:
        raise MihomoError(
            "Mihomo 版本不匹配：期望 %s，实际 %s"
            % (manifest["version"], version)
        )
    return output


def load_geoip_manifest(path):
    """读取并校验 security/geoip.yaml（Country.mmdb URL 与 SHA-256 锁定）。"""
    path = Path(path)
    try:
        data = load_yaml_dict(path, unique_keys=True, error_cls=MihomoError)
    except MihomoError as exc:
        raise MihomoError("无法读取 GeoIP 清单 %s：%s" % (path, exc)) from exc

    for key in GEOIP_MANIFEST_KEYS:
        if data.get(key) in (None, ""):
            raise MihomoError("GeoIP 清单缺少字段：%s" % key)
    for key in data:
        if key not in GEOIP_MANIFEST_KEYS:
            raise MihomoError("GeoIP 清单存在未登记字段：%s" % key)

    url = data["url"]
    if not isinstance(url, str) or not url.startswith(GEOIP_OFFICIAL_PREFIX) or ".." in url:
        raise MihomoError("GeoIP url 必须指向官方 meta-rules-dat release：%r" % (url,))
    filename = data["filename"]
    if not isinstance(filename, str) or not filename or Path(filename).name != filename:
        raise MihomoError("GeoIP filename 必须是无路径的文件名：%r" % (filename,))
    digest = data["sha256"]
    if not isinstance(digest, str) or not HASH_RE.match(digest):
        raise MihomoError("GeoIP sha256 必须是 64 位小写十六进制")
    return data


def verify_geoip(path, manifest):
    actual = sha256_file(path)
    if actual != manifest["sha256"]:
        raise MihomoError(
            "Country.mmdb SHA-256 不匹配：期望 %s，实际 %s"
            % (manifest["sha256"], actual)
        )
    return actual


def main(argv=None):
    parser = argparse.ArgumentParser(description="校验 Mihomo / GeoIP 清单与二进制")
    parser.add_argument(
        "--manifest", default=str(ROOT / "security" / "mihomo.yaml")
    )
    parser.add_argument(
        "--geoip-manifest", default=str(ROOT / "security" / "geoip.yaml")
    )
    parser.add_argument("--archive")
    parser.add_argument("--binary")
    parser.add_argument("--geoip")
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        if args.archive:
            verify_archive(args.archive, manifest)
        if args.binary:
            verify_binary(args.binary, manifest)
        if args.geoip:
            geoip_manifest = load_geoip_manifest(args.geoip_manifest)
            verify_geoip(args.geoip, geoip_manifest)
    except MihomoError as exc:
        print("Mihomo 校验失败：%s" % exc, file=sys.stderr)
        return 1
    print("Mihomo 校验通过：%s" % manifest["version"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
