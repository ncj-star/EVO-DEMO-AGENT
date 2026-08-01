"""JSON Schema 参数校验（最小子集，客户端侧执行）。

@author: ncj
@date: 2026/08/01
@description: 支持 type / required / properties / items / enum / minLength /
    maxLength / minimum / maximum / additionalProperties；校验失败的工具调用
    在到达真实操作之前即被拦截（验收场景 4）。
"""

from __future__ import annotations

from typing import Any, Dict, List

_NUMBER_TYPES = ("integer", "number")


def validate_args(schema: Dict[str, Any], args: Dict[str, Any]) -> List[str]:
    """校验参数是否符合 Schema。

    参数:
        schema: 工具输入 JSON Schema
        args: 待校验参数
    返回:
        错误消息列表；空列表表示校验通过
    异常:
        无
    """
    errors: List[str] = []
    if not schema:
        return errors
    if not isinstance(args, dict):
        return [f"参数必须是对象，实际为 {type(args).__name__}"]
    _validate_object(schema, args, errors, path="$")
    return errors


def _validate_object(schema: Dict[str, Any], value: Any, errors: List[str], path: str) -> None:
    """校验对象（含 properties/required）。"""
    if not isinstance(value, dict):
        errors.append(f"{path}: 期望 object，实际为 {type(value).__name__}")
        return
    required = schema.get("required") or []
    for name in required:
        if name not in value:
            errors.append(f"{path}.{name}: 缺少必填字段")
    properties = schema.get("properties") or {}
    for name, sub_schema in properties.items():
        if name in value:
            _validate_value(sub_schema, value[name], errors, f"{path}.{name}")
    if schema.get("additionalProperties") is False:
        for name in value:
            if name not in properties:
                errors.append(f"{path}.{name}: 不允许的额外字段")


def _validate_value(schema: Dict[str, Any], value: Any, errors: List[str], path: str) -> None:
    """校验单个值。"""
    if schema.get("enum") is not None and value not in schema["enum"]:
        errors.append(f"{path}: 值 {value!r} 不在枚举 {schema['enum']} 中")
        return
    schema_type = schema.get("type")
    if schema_type == "object":
        _validate_object(schema, value, errors, path)
    elif schema_type == "array":
        if not isinstance(value, list):
            errors.append(f"{path}: 期望 array，实际为 {type(value).__name__}")
            return
        items_schema = schema.get("items")
        if items_schema:
            for i, item in enumerate(value):
                _validate_value(items_schema, item, errors, f"{path}[{i}]")
    elif schema_type == "string":
        if not isinstance(value, str):
            errors.append(f"{path}: 期望 string，实际为 {type(value).__name__}")
            return
        min_len = schema.get("minLength")
        max_len = schema.get("maxLength")
        if min_len is not None and len(value) < min_len:
            errors.append(f"{path}: 长度小于 minLength({min_len})")
        if max_len is not None and len(value) > max_len:
            errors.append(f"{path}: 长度大于 maxLength({max_len})")
    elif schema_type in _NUMBER_TYPES:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"{path}: 期望 {schema_type}，实际为 {type(value).__name__}")
            return
        if schema_type == "integer" and isinstance(value, float) and not value.is_integer():
            errors.append(f"{path}: 期望 integer，实际为浮点数")
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if minimum is not None and value < minimum:
            errors.append(f"{path}: 小于 minimum({minimum})")
        if maximum is not None and value > maximum:
            errors.append(f"{path}: 大于 maximum({maximum})")
    elif schema_type == "boolean":
        if not isinstance(value, bool):
            errors.append(f"{path}: 期望 boolean，实际为 {type(value).__name__}")
    elif schema_type is None:
        # 未声明 type 的字段仅做深度检查（对象/数组）
        if isinstance(value, dict):
            _validate_object({"properties": schema.get("properties") or {}, "required": schema.get("required") or []},
                             value, errors, path)
        elif isinstance(value, list):
            errors.append(f"{path}: 未声明 type 的字段不接受数组")
