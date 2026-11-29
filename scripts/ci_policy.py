"""ENG-05 CI 工作流与 CODEOWNERS 静态策略检查（接缝：S7）。"""

import re
import sys
from pathlib import Path

import yaml

from yaml_io import REPO_ROOT

ROOT = REPO_ROOT
FULL_SHA_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
SECRETS_RE = re.compile(
    r"\$\{\{\s*(?:secrets\s*(?:\.|\[)|toJSON\s*\(\s*secrets\s*\))",
    re.IGNORECASE,
)
PUSH_MAIN_RE = re.compile(
    r"git\s+(?:[^\n]*\s)?push\s+(?:[^\n]*\s)?(?:origin\s+)?(?:HEAD:|refs/heads/)?main\b"
)
REQUIRED_CODEOWNER_PATTERNS = (
    "*",
    "/.github/",
    "/scripts/",
    "/configs/common/",
    "/security/",
    "/docs/REQUIREMENTS.md",
)
OWNER = "@hs40"
PROVIDER_PERMISSIONS = {"contents": "write", "pull-requests": "write"}


def _load_yaml(text):
    try:
        data = yaml.load(text, Loader=yaml.BaseLoader)
    except yaml.YAMLError as exc:
        return None, ["CI 工作流 YAML 解析失败：%s" % exc]
    if not isinstance(data, dict):
        return None, ["CI 工作流根节点必须是映射"]
    return data, []


def _walk_uses(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "uses":
                yield item
            else:
                yield from _walk_uses(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_uses(item)


def _run_scripts(jobs):
    """提取所有 job.steps[*].run 的有效命令文本（忽略注释行）。"""
    lines = []
    for job in (jobs or {}).values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            run_text = step.get("run")
            if isinstance(run_text, str):
                for line in run_text.splitlines():
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        lines.append(stripped)
    return "\n".join(lines)


def _check_common_workflow(text, allowed_job_permissions=None):
    """三个工作流共用的基础安全策略检查。"""
    data, errors = _load_yaml(text)
    if data is None:
        return None, None, "", errors

    if "pull_request_target" in text:
        errors.append("不允许使用 pull_request_target")
    if SECRETS_RE.search(text):
        errors.append("工作流不得引用 Secrets 上下文")

    event = data.get("on")
    if isinstance(event, str):
        event = {event: None}

    jobs = data.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        errors.append("工作流缺少 jobs")
    else:
        for name, job in jobs.items():
            if not isinstance(job, dict):
                errors.append("job %s 必须是映射" % name)
                continue
            if job.get("runs-on") != "windows-latest":
                errors.append("job %s 必须使用 windows-latest" % name)
            job_perms = job.get("permissions")
            if job_perms is not None:
                if not isinstance(job_perms, dict):
                    errors.append("job %s 的 permissions 必须是映射" % name)
                elif allowed_job_permissions is None:
                    if any(val != "read" for val in job_perms.values()):
                        errors.append("job %s 的 permissions 必须全部为只读（read）" % name)
                else:
                    for key, val in job_perms.items():
                        if allowed_job_permissions.get(key) != val and val != "read":
                            errors.append(
                                "job %s 的 permissions 越权：%s: %s" % (name, key, val)
                            )

    for uses in _walk_uses(data.get("jobs")):
        if not isinstance(uses, str) or not FULL_SHA_RE.match(uses):
            errors.append("Action 必须固定完整 SHA：%r" % (uses,))

    for name, job in (jobs or {}).items():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            uses = step.get("uses", "")
            if isinstance(uses, str) and uses.startswith("actions/checkout@"):
                with_block = step.get("with") or {}
                if with_block.get("persist-credentials") != "false":
                    errors.append(
                        "checkout 必须设置 persist-credentials: false（job %s）" % name
                    )

    return data, event, _run_scripts(jobs), errors


def check_workflow(text):
    data, event, _run_text, errors = _check_common_workflow(text, allowed_job_permissions=None)
    if data is None:
        return errors

    permissions = data.get("permissions")
    if not isinstance(permissions, dict):
        errors.append("缺少只读 permissions 配置")
    elif any(value != "read" for value in permissions.values()):
        errors.append("permissions 必须全部为只读（read）")
    elif permissions.get("contents") != "read":
        errors.append("permissions 缺少 contents: read")

    if not isinstance(event, dict) or "pull_request" not in event:
        errors.append("工作流必须响应 pull_request")
    push = event.get("push") if isinstance(event, dict) else None
    branches = push.get("branches") if isinstance(push, dict) else None
    if not isinstance(branches, list) or "main" not in branches:
        errors.append("工作流必须在 push main 时运行")

    return errors


def check_provider_workflow(text):
    """检查每周 Provider 检查工作流：只允许建分支与 PR，不得推送 main。"""
    data, event, run_text, errors = _check_common_workflow(
        text, allowed_job_permissions=PROVIDER_PERMISSIONS
    )
    if data is None:
        return errors
    if data.get("permissions") != PROVIDER_PERMISSIONS:
        errors.append(
            "Provider 工作流 permissions 必须为 contents: write、pull-requests: write"
        )
    if not isinstance(event, dict):
        errors.append("Provider 工作流缺少 on 配置")
    else:
        if not isinstance(event.get("schedule"), list) or not event["schedule"]:
            errors.append("Provider 工作流必须包含 schedule")
        if "workflow_dispatch" not in event:
            errors.append("Provider 工作流必须支持 workflow_dispatch")

    if "update_providers.py --check" not in run_text:
        errors.append("Provider 工作流必须运行 update_providers.py --check")
    if "gh pr create" not in run_text:
        errors.append("Provider 工作流必须创建 PR，不得只开 issue")
    if "gh issue create" in run_text:
        errors.append("Provider 工作流不得再创建 issue")
    if "gh pr merge" in run_text:
        errors.append("Provider 工作流不得自动合并 PR")
    if PUSH_MAIN_RE.search(run_text):
        errors.append("Provider 工作流不得推送 main")
    return errors


def check_release_workflow(text):
    """检查发布工作流：仅 tag 触发，只允许 contents: write，动作固定 SHA。"""
    release_perms = {"contents": "write"}
    data, event, run_text, errors = _check_common_workflow(
        text, allowed_job_permissions=release_perms
    )
    if data is None:
        return errors
    if data.get("permissions") != release_perms:
        errors.append("Release 工作流 permissions 必须仅为 contents: write")
    if not isinstance(event, dict):
        errors.append("Release 工作流缺少 on 配置")
    else:
        push = event.get("push")
        tags = push.get("tags") if isinstance(push, dict) else None
        if not isinstance(tags, list) or "v*" not in tags:
            errors.append("Release 工作流必须由 v* tag 触发")
        if "pull_request" in event:
            errors.append("Release 工作流不得由 pull_request 触发")

    if "release.py --version" not in run_text or "release.py --verify" not in run_text:
        errors.append("Release 工作流必须构建并校验发布包")
    if "gh release create" not in run_text:
        errors.append("Release 工作流必须创建 GitHub Release")
    return errors


def check_codeowners(text):
    entries = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            # GitHub CODEOWNERS 语义：后出现的空 owner 规则会清空先前所有权。
            entries[parts[0]] = []
            continue
        entries[parts[0]] = parts[1:]

    errors = []
    for pattern in REQUIRED_CODEOWNER_PATTERNS:
        owners = entries.get(pattern)
        if owners is None:
            errors.append("CODEOWNERS 缺少核心路径：%s" % pattern)
        elif OWNER not in owners:
            errors.append("CODEOWNERS 核心路径必须由 %s 审查：%s" % (OWNER, pattern))
    return errors


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv:
        workflow = Path(argv[0])
        checks = [(workflow, check_workflow)]
    else:
        checks = [
            (ROOT / ".github" / "workflows" / "ci.yml", check_workflow),
            (ROOT / ".github" / "workflows" / "provider-check.yml", check_provider_workflow),
            (ROOT / ".github" / "workflows" / "release.yml", check_release_workflow),
        ]
    codeowners = (
        Path(argv[1]) if len(argv) > 1 else ROOT / ".github" / "CODEOWNERS"
    )
    checks.append((codeowners, check_codeowners))
    errors = []
    for path, checker in checks:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append("无法读取 %s：%s" % (path, exc))
            continue
        errors.extend("%s：%s" % (path.name, error) for error in checker(text))
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("CI 策略检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
