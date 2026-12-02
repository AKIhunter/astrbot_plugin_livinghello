"""QQ 原生表情 id → 中文名，供判定与主模型阅读。

启动时优先读平台数据目录下的 sys-face-catalog.json；读不到或格式无效时，
退回随插件发布的 qq_face_names.json。未知 id 保留 [表情:id]，不猜名称。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

FACE_COMPONENT_NAMES = frozenset({"face", "mface"})
FACE_TOKEN_RE = re.compile(r"\[表情:([0-9]+)\]")
CATALOG_NAME = "sys-face-catalog.json"
BUILTIN_NAME = "qq_face_names.json"


def _clean_name(value):
    return str(value or "").strip().lstrip("/").strip()


def _flat_names(payload):
    """平铺结构：{"14": "微笑"}。"""
    if not isinstance(payload, dict):
        return {}
    names = {}
    for key, value in payload.items():
        face_id = str(key).strip()
        name = _clean_name(value)
        if face_id.isdigit() and name:
            names[face_id] = name
    return names


def _catalog_names(payload):
    """SnowLuma 目录：packs[].emojis[]，只收数字 qSid，emoji 包自然跳过。"""
    if isinstance(payload, list):
        packs = payload
    elif isinstance(payload, dict):
        packs = payload.get("packs")
    else:
        packs = None
    names = {}
    for pack in packs if isinstance(packs, list) else []:
        emojis = pack.get("emojis") if isinstance(pack, dict) else None
        for item in emojis if isinstance(emojis, list) else []:
            if not isinstance(item, dict):
                continue
            face_id = item.get("qSid")
            face_id = "" if face_id is None else str(face_id).strip()
            name = _clean_name(item.get("qDes"))
            if face_id.isdigit() and name:
                names.setdefault(face_id, name)
    return names


def _bundled_names():
    try:
        payload = json.loads(Path(__file__).with_name(BUILTIN_NAME).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return _flat_names(payload)


BUILTIN_FACE_NAMES = _bundled_names()
FACE_NAMES = dict(BUILTIN_FACE_NAMES)


def catalog_paths(data_dir):
    """依次覆盖插件数据目录、plugin_data 目录与宿主 data 目录。"""
    if not data_dir:
        return ()
    base = Path(data_dir)
    return (base / CATALOG_NAME, base.parent / CATALOG_NAME,
            base.parent.parent / CATALOG_NAME)


def load_face_names(data_dir=None):
    """启动时调用：catalog 覆盖内置表，缺项仍可用内置名。"""
    global FACE_NAMES
    names, source = {}, "builtin"
    for path in catalog_paths(data_dir):
        try:
            payload = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        names = _catalog_names(payload) or _flat_names(payload)
        if names:
            source = str(path)
            break
    FACE_NAMES = {**BUILTIN_FACE_NAMES, **names}
    return FACE_NAMES, source


def format_face(face_id, names=None):
    """已知 id 输出 [表情:名称]；未知 id 保留编号；无 id 只留 [表情]。"""
    raw = "" if face_id is None else str(face_id).strip()
    if not raw:
        return "[表情]"
    name = (FACE_NAMES if names is None else names).get(raw)
    return f"[表情:{name}]" if name else f"[表情:{raw}]"


def rewrite_faces(text, names=None):
    """把正文里已有的 [表情:14] 一并换成可读名称，未知 id 原样保留。"""
    return FACE_TOKEN_RE.sub(
        lambda match: format_face(match.group(1), names), str(text or ""))
