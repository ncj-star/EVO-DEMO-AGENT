"""路径安全：文件工具只允许访问配置允许的工作目录。

@author: ncj
@date: 2026/08/01
@description: 拒绝路径穿越（.. 逃逸）与符号链接逃逸：对输入路径做 normalize 后
    解析全部符号链接，再与工作目录（case-insensitive，Windows）比较前缀。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Union

from evo_agent import errors


def _normcase(path: Path) -> str:
    """平台归一化路径（Windows 忽略大小写）。"""
    return os.path.normcase(str(path))


def resolve_within(root: Union[str, Path], target: Union[str, Path]) -> Path:
    """把目标路径解析到工作目录内；越界则抛权限错误。

    参数:
        root: 允许的工作目录
        target: 用户提供的路径（相对或绝对）
    返回:
        解析后的绝对路径（已消除符号链接）
    异常:
        EvoError(permission.path_escape): 路径越界或无法解析
    """
    root_path = Path(root).resolve()
    target_str = str(target)
    if not target_str.strip():
        raise errors.permission_error(errors.E_PERMISSION_PATH, "路径为空")
    candidate = Path(target_str)
    if not candidate.is_absolute():
        candidate = root_path / candidate
    # 逐级解析符号链接，防止链接逃逸（strict=False 容忍目标不存在）
    resolved = candidate.resolve(strict=False)
    norm_root = _normcase(root_path)
    norm_resolved = _normcase(resolved)
    if norm_resolved == norm_root or norm_resolved.startswith(norm_root + os.sep):
        return resolved
    raise errors.permission_error(
        errors.E_PERMISSION_PATH,
        f"路径越界: {target_str} 不在工作目录 {root_path} 内",
    )
