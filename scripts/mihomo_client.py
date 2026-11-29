"""Mihomo 控制接口客户端（TCP + Windows 命名管道，支持超时与可选密钥）。"""

import concurrent.futures
import json
import re
import time
import urllib.parse
import urllib.request

import win_ps
from yaml_io import PlatformError


def controller_base(config):
    value = (config or {}).get("external-controller")
    if not value:
        return None
    value = str(value).strip()
    if value.startswith("http://") or value.startswith("https://"):
        return value.rstrip("/")
    return "http://" + value


def controller_get(config, path, opener=None, timeout=3.0, error_cls=PlatformError):
    base = controller_base(config)
    if not base:
        raise error_cls("配置没有 external-controller")
    headers = {}
    if config.get("secret"):
        headers["Authorization"] = "Bearer %s" % config["secret"]
    request = urllib.request.Request(base + path, headers=headers)
    with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def mihomo_commands(ps_runner=None):
    """从正在运行的 verge-mihomo.exe 命令行取权威控制管道名。"""
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name = 'verge-mihomo.exe'\" "
        "| Select-Object -ExpandProperty CommandLine"
    )
    try:
        output = win_ps.run_powershell(script, runner=ps_runner)
    except Exception:
        return []
    return [line.strip() for line in (output or "").splitlines() if line.strip()]


def pipe_name_from_command(command):
    r"""从 -ext-ctl-pipe 参数提取 Windows 命名管道路径（\\.\pipe\... 形式）。"""
    if not isinstance(command, str):
        return None
    match = re.search(r'-ext-ctl-pipe\s+(?:"([^"]+)"|([^\s]+))', command)
    if not match:
        return None
    value = (match.group(1) or match.group(2) or "").strip('"')
    return value if value.startswith("\\\\.\\pipe\\") else None


def controller_pipe(config, commands_fn=None):
    """优先用运行进程的权威管道名，回退到配置里的 external-controller-pipe。"""
    for command in (commands_fn or mihomo_commands)():
        pipe = pipe_name_from_command(command)
        if pipe:
            return pipe
    value = (config or {}).get("external-controller-pipe")
    if value and str(value).startswith("\\\\.\\pipe\\"):
        return str(value)
    return None


def _parse_http_json(data):
    head, sep, rest = data.partition(b"\r\n\r\n")
    if not sep:
        return None
    if b"Transfer-Encoding: chunked" in head or b"transfer-encoding: chunked" in head.lower():
        buf = rest
        parts = []
        while True:
            match = re.match(rb"^([0-9a-fA-F]+)\r\n", buf)
            if not match:
                return None
            size = int(match.group(1), 16)
            buf = buf[match.end():]
            if size == 0:
                return json.loads(b"".join(parts).decode("utf-8"))
            if len(buf) < size + 2:
                return None
            parts.append(buf[:size])
            buf = buf[size + 2:]
    match = re.search(br"Content-Length:\s*(\d+)", head, re.I)
    if match and len(rest) >= int(match.group(1)):
        length = int(match.group(1))
        return json.loads(rest[:length].decode("utf-8"))
    return None


def _pipe_exchange(pipe, request_bytes, deadline, error_cls):
    handle = open(pipe, "r+b", buffering=0)
    try:
        handle.write(request_bytes)
        data = b""
        while time.monotonic() < deadline:
            chunk = handle.read(65536)
            if chunk:
                data += chunk
            parsed = _parse_http_json(data)
            if parsed is not None:
                return parsed
            time.sleep(0.02)
        raise error_cls("命名管道响应超时")
    finally:
        handle.close()


def pipe_get(pipe, path, timeout=3.0, secret=None, error_cls=PlatformError):
    """通过命名管道发 HTTP/1.1 GET，防 CRLF 注入并在工作线程中强制 deadline 超时。"""
    if not isinstance(path, str) or "\r" in path or "\n" in path:
        raise error_cls("非法的控制接口路径：%r" % (path,))
    headers = ["GET %s HTTP/1.1" % path, "Host: localhost", "Connection: close"]
    if secret:
        if "\r" in str(secret) or "\n" in str(secret):
            raise error_cls("控制接口 secret 含非法换行符")
        headers.append("Authorization: Bearer %s" % secret)
    request_bytes = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
    deadline = time.monotonic() + timeout
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_pipe_exchange, pipe, request_bytes, deadline, error_cls)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError as exc:
        raise error_cls("命名管道响应超时") from exc
    finally:
        executor.shutdown(wait=False)


def selected_proxy_name(
    config,
    opener=None,
    timeout=3.0,
    pipe_get_fn=None,
    commands_fn=None,
    error_cls=PlatformError,
    start_group="PROXY",
):
    """沿 start_group -> 子策略组 -> 叶子节点 读取当前选中项；不输出控制接口密钥。"""
    if controller_base(config):
        getter = lambda path: controller_get(config, path, opener, timeout, error_cls=error_cls)
    else:
        pipe = controller_pipe(config, commands_fn=commands_fn)
        if not pipe:
            raise error_cls("无法取得 Mihomo 控制接口（TCP/命名管道均不可用）")
        if pipe_get_fn is not None:
            getter = lambda path: pipe_get_fn(pipe, path, timeout)
        else:
            secret = (config or {}).get("secret")
            getter = lambda path: pipe_get(pipe, path, timeout, secret=secret, error_cls=error_cls)

    name = start_group or "PROXY"
    path = []
    for _ in range(6):
        encoded = urllib.parse.quote(name, safe="")
        data = getter("/proxies/" + encoded)
        path.append(name)
        now = data.get("now")
        if not now or now == name:
            return {"name": name, "type": data.get("type"), "path": path}
        name = now
    return {"name": name, "type": None, "path": path}
