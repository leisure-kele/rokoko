from __future__ import annotations

from pathlib import Path
from typing import Any


_CONFIG_CACHE: dict[str, Any] | None = None


def _parse_scalar(value: str) -> Any:
    text = value.strip()
    if text == 'true':
        return True
    if text == 'false':
        return False
    if text.startswith('[') and text.endswith(']'):
        inner = text[1:-1].strip()
        return [_parse_scalar(item) for item in inner.split(',')] if inner else []
    try:
        return float(text) if '.' in text else int(text)
    except ValueError:
        pass
    if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        return text[1:-1]
    return text


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]

    for raw_line in text.splitlines():
        line = raw_line.split('#', 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(' '))
        stripped = line.strip()
        if ':' not in stripped:
            raise RuntimeError(f'无效配置行: {raw_line}')
        key, raw_value = stripped.split(':', 1)

        while indent <= stack[-1][0]:
            stack.pop()

        parent = stack[-1][1]
        key = key.strip()
        raw_value = raw_value.strip()
        if not raw_value:
            parent[key] = {}
            stack.append((indent, parent[key]))
        else:
            parent[key] = _parse_scalar(raw_value)

    return root


def load_default_config() -> dict[str, Any]:
    global _CONFIG_CACHE
    if _CONFIG_CACHE is None:
        config_path = Path(__file__).resolve().parent.parent / 'config' / 'default.yaml'
        _CONFIG_CACHE = _parse_simple_yaml(config_path.read_text(encoding='utf-8'))
    return _CONFIG_CACHE


def get_config_value(dotted_path: str) -> Any:
    value: Any = load_default_config()
    for key in dotted_path.split('.'):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def require_config_value(dotted_path: str) -> Any:
    value = get_config_value(dotted_path)
    if value is None or value == '':
        raise RuntimeError(f'缺少配置项: {dotted_path}')
    return value
