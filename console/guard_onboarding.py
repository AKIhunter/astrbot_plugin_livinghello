"""LivingHello 首次启用的新手引导状态。

只把状态写在插件数据目录的 onboarding.json，不改宿主配置：
- 加载时如果既没有状态文件、配置也是首次创建，就记为 pending；
- 老用户（加载前已有配置文件）自动记为 completed，不打扰；
- 只有控制台保存成功才把 pending 改成 completed，关闭引导不算完成。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

FILE_NAME = "onboarding.json"
PENDING = "pending"
COMPLETED = "completed"
VERSION = 1


def _path(plugin: Any) -> Path | None:
    data_dir = getattr(plugin, "data_dir", None)
    if not data_dir:
        return None
    return Path(data_dir) / FILE_NAME


def _read(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("status") not in {PENDING, COMPLETED}:
        return None
    return data


def _write(plugin: Any, data: dict[str, Any]) -> None:
    path = _path(plugin)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(path)
    except OSError:
        # 状态写不进去不影响插件运行；本次进程内仍用内存状态避免重复打扰。
        pass


def _first_enable(plugin: Any) -> bool:
    """加载前没有这个插件的配置文件，说明是首次安装/首次启用。"""
    config = getattr(plugin, "config", None)
    if bool(getattr(config, "first_deploy", False)):
        return True
    config_path = getattr(config, "config_path", None)
    if config_path:
        try:
            return not Path(config_path).is_file()
        except (OSError, TypeError, ValueError):
            return False
    return False


def resolve(plugin: Any) -> dict[str, Any]:
    cached = getattr(plugin, "_onboarding_state", None)
    if isinstance(cached, dict):
        return dict(cached)
    state = _read(_path(plugin))
    if state is None:
        first = _first_enable(plugin)
        now = int(time.time())
        state = {
            "version": VERSION,
            "status": PENDING if first else COMPLETED,
            "decided_at": now,
            "source": "first_enable" if first else "existing_user",
        }
        if not first:
            state["completed_at"] = now
        _write(plugin, state)
    setattr(plugin, "_onboarding_state", dict(state))
    return dict(state)


def snapshot(plugin: Any) -> dict[str, Any]:
    state = resolve(plugin)
    return {"pending": state["status"] == PENDING, "status": state["status"]}


def complete(plugin: Any, source: str = "console_save") -> dict[str, Any]:
    state = resolve(plugin)
    if state["status"] != COMPLETED:
        state.update(status=COMPLETED, completed_at=int(time.time()), source=source)
        _write(plugin, state)
        setattr(plugin, "_onboarding_state", dict(state))
    return dict(state)
