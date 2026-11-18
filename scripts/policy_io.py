#!/usr/bin/env python3
"""Shared stdlib-only TOML policy reader/writer helpers for codex-flow."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Optional

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

_DOUBLE_ESCAPE_MAP = {
    "\\": "\\",
    '"': '"',
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


def section_body_match(text: str, section_name: str) -> Optional[re.Match[str]]:
    """Return regex match spanning `[section_name]` header and its body text."""
    pattern = re.compile(
        rf"(?ms)^\[{re.escape(section_name)}\][ \t]*(?:#[^\r\n]*)?(?:\r?\n(.*?))?(?=^\[|\Z)"
    )
    return pattern.search(text)


def _unescape_double_quoted(raw: str) -> str:
    chars: list[str] = []
    idx = 0
    length = len(raw)
    while idx < length:
        ch = raw[idx]
        if ch == "\\" and idx + 1 < length:
            nxt = raw[idx + 1]
            if nxt in _DOUBLE_ESCAPE_MAP:
                chars.append(_DOUBLE_ESCAPE_MAP[nxt])
                idx += 2
                continue
            if nxt == "u" and idx + 6 <= length:
                try:
                    chars.append(chr(int(raw[idx + 2 : idx + 6], 16)))
                    idx += 6
                    continue
                except ValueError:
                    pass
            if nxt == "U" and idx + 10 <= length:
                try:
                    chars.append(chr(int(raw[idx + 2 : idx + 10], 16)))
                    idx += 10
                    continue
                except ValueError:
                    pass
        chars.append(ch)
        idx += 1
    return "".join(chars)


def strip_inline_comment_and_quotes(raw_value: str) -> str:
    """Strip inline `#` comments outside quotes and unwrap basic/literal TOML strings."""
    text = raw_value.strip()
    if not text:
        return ""
    if text[0] == '"':
        idx = 1
        escaped = False
        while idx < len(text):
            ch = text[idx]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                return _unescape_double_quoted(text[1:idx])
            idx += 1
        return _unescape_double_quoted(text[1:].rstrip())
    if text[0] == "'":
        end = text.find("'", 1)
        if end != -1:
            return text[1:end]
        return text[1:].rstrip()
    for idx, ch in enumerate(text):
        if ch == "#":
            return text[:idx].strip()
    return text.strip()


def _extract_key_from_block(block: str, key_name: str) -> Optional[str]:
    pattern = re.compile(rf"(?m)^[ \t]*{re.escape(key_name)}[ \t]*=[ \t]*(.+?)\r?$")
    match = pattern.search(block)
    if not match:
        return None
    return strip_inline_comment_and_quotes(match.group(1))


def read_text_utf8(path: Path) -> Optional[str]:
    """Read a UTF-8 file (stripping optional BOM), returning None on OS/decode errors."""
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None


def read_root_value_from_text(text: str, key_name: str) -> Optional[str]:
    """Read a top-level key before the first `[section]` header from TOML text."""
    section_start = re.search(r"(?m)^[ \t]*\[", text)
    head = text[: section_start.start()] if section_start else text
    return _extract_key_from_block(head, key_name)


def read_section_value_from_text(
    text: str,
    section_name: str,
    key_name: str,
) -> Optional[str]:
    """Read a scalar value under `[section_name]` from TOML text."""
    match = section_body_match(text, section_name)
    if not match or match.group(1) is None:
        return None
    return _extract_key_from_block(match.group(1), key_name)


def read_root_value(path: Path, key_name: str) -> Optional[str]:
    """Read a top-level key before the first `[section]` header in a TOML file."""
    text = read_text_utf8(path)
    if text is None:
        return None
    return read_root_value_from_text(text, key_name)


def read_section_value(path: Path, section_name: str, key_name: str) -> Optional[str]:
    """Read a scalar value under `[section_name]` in a TOML file."""
    text = read_text_utf8(path)
    if text is None:
        return None
    return read_section_value_from_text(text, section_name, key_name)


def parse_bool_scalar(
    raw_value: Optional[str],
    default: bool = False,
    *,
    strict: bool = False,
    section_name: str = "",
    key_name: str = "",
) -> bool:
    """Parse an already-extracted TOML scalar into a boolean."""
    if raw_value is None:
        return default
    lowered = raw_value.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    if strict:
        raise ValueError(
            f"invalid [{section_name}].{key_name}: {lowered or '<empty>'}; expected true or false"
        )
    return default


def read_section_bool(
    path: Path,
    section_name: str,
    key_name: str,
    default: bool = False,
    *,
    strict: bool = False,
) -> bool:
    """Read a boolean setting under `[section_name]`, falling back to `default`."""
    value = read_section_value(path, section_name, key_name)
    return parse_bool_scalar(
        value,
        default,
        strict=strict,
        section_name=section_name,
        key_name=key_name,
    )


def read_section_int(
    path: Path,
    section_name: str,
    key_name: str,
    default: int = 0,
) -> int:
    """Read an integer setting under `[section_name]`, falling back to `default`."""
    value = read_section_value(path, section_name, key_name)
    if value is None:
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def format_toml_string(value: str) -> str:
    """Format a Python string as a quoted TOML basic string."""
    return json.dumps(str(value), ensure_ascii=False)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode: Optional[int] = None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        if mode is not None:
            try:
                os.chmod(tmp_name, mode)
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def set_section_value(
    path: Path,
    section_name: str,
    key_name: str,
    rendered_value: str,
    *,
    create_if_missing: bool = False,
) -> None:
    """Upsert `key_name = rendered_value` under `[section_name]` atomically."""
    if not path.exists():
        if not create_if_missing:
            raise FileNotFoundError(f"policy not found: {path}")
        _atomic_write_text(path, f"[{section_name}]\n{key_name} = {rendered_value}\n")
        return

    text = path.read_text(encoding="utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    match = section_body_match(text, section_name)
    assignment = f"{key_name} = {rendered_value}"

    if not match:
        suffix = "" if (not text or text.endswith(("\n", "\r\n"))) else newline
        separator = "" if not text.strip() else newline
        updated = f"{text}{suffix}{separator}[{section_name}]{newline}{assignment}{newline}"
        _atomic_write_text(path, updated)
        return

    body = match.group(1) or ""
    key_pattern = re.compile(rf"(?m)^([ \t]*){re.escape(key_name)}[ \t]*=[^\r\n]*$")
    if key_pattern.search(body):
        new_body = key_pattern.sub(lambda m: f"{m.group(1)}{assignment}", body, count=1)
        body_start = match.start(1)
        body_end = match.end(1)
        updated = text[:body_start] + new_body + text[body_end:]
    else:
        body_clean = body.rstrip("\r\n")
        trailing_breaks = body[len(body_clean) :]
        if match.group(1) is None:
            new_section = f"{match.group(0)}{newline}{assignment}{newline}"
            updated = text[: match.start()] + new_section + text[match.end() :]
        else:
            inserted_body = (
                f"{body_clean}{newline}{assignment}"
                if body_clean
                else assignment
            )
            if trailing_breaks:
                inserted_body += trailing_breaks
            elif match.end() < len(text):
                inserted_body += newline + newline
            else:
                inserted_body += newline
            updated = text[: match.start(1)] + inserted_body + text[match.end(1) :]

    _atomic_write_text(path, updated)
