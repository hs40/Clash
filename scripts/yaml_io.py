"""共享 YAML/原子文件 I/O、哈希与异常基类（全仓库单一基础设施）。"""

import hashlib
import os
import tempfile
import time
from pathlib import Path

try:
    import yaml
except ImportError:  # 允许仅使用标准库的子命令（如提权自启辅助）无 PyYAML 启动
    yaml = None

REPO_ROOT = Path(__file__).resolve().parents[1]
PLATFORMS = ("windows", "openclash")


class PlatformError(Exception):
    """平台配置、构建、部署与校验的公共异常基类。"""

    def __init__(self, message="", restored=None):
        super().__init__(message)
        self.restored = restored


class YamlIOError(PlatformError):
    """YAML 文件读取、解析或写入失败。"""


class _DuplicateKeyError(Exception):
    """内部标记：YAML 映射出现重复键。"""


if yaml is not None:
    class _UniqueKeyLoader(yaml.SafeLoader):
        """拒绝重复键的 SafeLoader：PyYAML 默认静默保留后一个值。"""


    def _construct_unique_mapping(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in mapping:
                raise _DuplicateKeyError("重复的键 %r" % (key,))
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping


    _UniqueKeyLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
    )
else:
    _UniqueKeyLoader = None


def load_yaml_dict(path, unique_keys=True, error_cls=YamlIOError, missing_ok=False):
    """读取 YAML 文件并确保顶层是映射；错误统一转为 error_cls。"""
    path = Path(path)
    if missing_ok and not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise error_cls("无法读取配置文件 %s：%s" % (path, exc)) from exc

    if unique_keys:
        loader = _UniqueKeyLoader(text)
        try:
            data = loader.get_single_data()
        except _DuplicateKeyError as exc:
            raise error_cls("%s：%s" % (path, exc)) from exc
        except yaml.YAMLError as exc:
            raise error_cls("%s：YAML 解析失败：%s" % (path, exc)) from exc
        finally:
            loader.dispose()
    else:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise error_cls("%s：YAML 解析失败：%s" % (path, exc)) from exc

    if data is None:
        raise error_cls("%s：文件为空" % path)
    if not isinstance(data, dict):
        raise error_cls("%s：顶层必须是映射" % path)
    return data


def dump_yaml(data):
    """统一 YAML 序列化格式（块样式、UTF-8、保持键序）。"""
    return yaml.safe_dump(
        data,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    )


def write_atomic(path, content):
    """同目录安全临时文件（mkstemp + fsync）+ os.replace，避免竞态与半写文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        data = content
    else:
        data = str(content).replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")

    fd, temp_name = tempfile.mkstemp(prefix=".%s." % path.name, suffix=".tmp", dir=str(path.parent))
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(temp, path)
                return path
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.2)
    except Exception:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def sha256_file(path):
    """流式计算文件 SHA-256 十六进制摘要（1 MiB 分块）。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
