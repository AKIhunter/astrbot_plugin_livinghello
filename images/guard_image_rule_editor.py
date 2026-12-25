"""Authenticated editor for the two image rule files managed in plugin data."""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import os
import stat
import uuid

from .guard_image_direction import FILENAME, MAX_BYTES, validate_scene
from .guard_image_prompt import BUILTIN, ImagePromptMapping, TableValidationError, TABLE_ERRORS

try:
    from ..reply.guard_native_reply import NativeReplyError
except ImportError:
    from reply.guard_native_reply import NativeReplyError

NOFOLLOW_DIR = (os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
                if os.name == "posix" and hasattr(os, "O_DIRECTORY")
                and hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd else None)


def validate(text, kind):
    try:
        table = json.loads(text)
        if kind == "scene":
            validate_scene(table)
        else:
            ImagePromptMapping.validate_table(table)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 语法错误（第{exc.lineno}行，第{exc.colno}列）") from None
    except TableValidationError as exc:
        prefix = f"第{exc.rule_index}条规则：" if exc.rule_index is not None else ""
        raise ValueError(prefix + TABLE_ERRORS[exc.reason]) from None
    except RecursionError:
        raise ValueError("JSON 嵌套过深。") from None


@contextmanager
def target(service, kind):
    if kind not in ("mapping", "scene"):
        raise NativeReplyError("规则类型无效。", 400)
    if NOFOLLOW_DIR is None:
        raise NativeReplyError("当前平台不支持安全目录操作，请在服务端维护规则文件。", 503)
    service.refresh()
    root = service.directory
    if root is None:
        raise NativeReplyError("插件数据目录不可用。", 503)
    name = (service.values.get("prompt_guard_rules_path") or "image_prompt_rules.json"
            if kind == "mapping" else FILENAME)
    path = Path(name)
    try:
        root = Path(root).resolve(strict=True)
        if path.is_absolute():
            path = path.relative_to(root)
        if (not path.parts or ".." in path.parts or path.suffix.lower() != ".json"
                or (kind == "mapping" and path.name in {FILENAME, "image_generation.json",
                                                       "image_handoff_drain.json"})):
            raise ValueError
    except (ValueError, OSError):
        raise NativeReplyError("网页仅可维护插件数据目录内的规则 JSON；请在服务端维护此路径。", 403) from None
    try:
        fd = os.open(root, NOFOLLOW_DIR)
        try:
            for part in path.parts[:-1]:
                child = os.open(part, NOFOLLOW_DIR, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd, path.name, (name, str(path))
        finally:
            os.close(fd)
    except OSError:
        raise NativeReplyError("规则目录或文件不可用；网页不跟随符号链接。", 403) from None


def read(service, kind, fd, name, identity):
    stamp = None
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        text = (service.direction.default if kind == "scene"
                else json.dumps(BUILTIN, ensure_ascii=False, indent=2) + "\n")
        source = "builtin"
    else:
        with os.fdopen(handle, "rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise NativeReplyError("规则必须是普通 JSON 文件。", 403)
            data = stream.read(MAX_BYTES + 1) if st.st_size <= MAX_BYTES else b""
        stamp = [st.st_ino, st.st_mtime_ns, st.st_size]
        if st.st_size > MAX_BYTES or len(data) > MAX_BYTES:
            raise NativeReplyError("规则文件超过 256 KiB，请在服务端维护。", 413)
        try:
            text = data.decode("utf-8-sig")
        except UnicodeError:
            raise NativeReplyError("文件不是 UTF-8，请在服务端维护。", 422) from None
        source = "file"
    warning = ""
    try:
        validate(text, kind)
    except ValueError as exc:
        warning = str(exc) + "；运行仍使用有效规则，可在此修正。"
    version = hashlib.sha256(
        json.dumps([kind, identity, source, stamp, text], ensure_ascii=False).encode()).hexdigest()
    return {"kind": kind, "text": text, "source": source, "version": version, "warning": warning}


def get(service, kind):
    with target(service, kind) as (fd, name, identity):
        return read(service, kind, fd, name, identity)


def save(service, body):
    if not isinstance(body, dict) or set(body) != {"kind", "text", "version"}:
        raise NativeReplyError("请提交规则类型、JSON 内容与读取版本。", 400)
    kind, text, version = body["kind"], body["text"], body["version"]
    if not isinstance(text, str) or not isinstance(version, str):
        raise NativeReplyError("JSON 内容或读取版本无效。", 400)
    if len(text) > MAX_BYTES:
        raise NativeReplyError("规则文件不能超过 256 KiB。", 413)
    try:
        data = text.encode("utf-8")
        validate(text, kind)
    except ValueError as exc:
        raise NativeReplyError(str(exc), 422) from None
    if len(data) > MAX_BYTES:
        raise NativeReplyError("规则文件不能超过 256 KiB。", 413)
    with target(service, kind) as (fd, name, identity):
        if read(service, kind, fd, name, identity)["version"] != version:
            raise NativeReplyError("规则或配置路径已变更。请复制草稿，重新读取后再合并修改。", 409)
        temporary = ".image-rules-" + uuid.uuid4().hex
        try:
            handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=fd)
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if get(service, kind)["version"] != version:
                raise NativeReplyError("规则或配置路径已变更。请复制草稿，重新读取后再合并修改。", 409)
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=fd)
            except FileNotFoundError:
                pass
        return read(service, kind, fd, name, identity)
