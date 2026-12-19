"""Per-PC Discord category/channel to local project workspace mapping."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .config import PROJECT_ROOT

logger = logging.getLogger("discord-bot")

USER_WORKSPACES_PATH = Path.home() / ".discord-agent-hub" / "workspaces.json"
LOCAL_WORKSPACES_PATH = PROJECT_ROOT / "workspaces.json"


@dataclass(frozen=True)
class WorkspaceRule:
    """Single mapping entry pointing to a local project directory."""

    path: Path
    raw_path: str
    description: str = ""
    label: str = ""
    extra_dirs: tuple[Path, ...] = ()
    source_file: str = ""

    @property
    def exists(self) -> bool:
        return self.path.is_dir()


@dataclass(frozen=True)
class WorkspaceMatch:
    """Resolved workspace match metadata for a Discord channel or thread."""

    rule: WorkspaceRule
    matched_by: str
    matched_key: str


@dataclass
class WorkspaceConfig:
    """Merged workspace mappings loaded dynamically per PC (and optional local override)."""

    categories: dict[str, WorkspaceRule] = field(default_factory=dict)
    channels: dict[str, WorkspaceRule] = field(default_factory=dict)
    default: WorkspaceRule | None = None
    loaded_files: list[Path] = field(default_factory=list)


def _expand_path(raw: str) -> Path:
    expanded = os.path.expandvars(raw.strip())
    return Path(expanded).expanduser().resolve(strict=False)


def _parse_entry(raw: Any, source_file: str) -> WorkspaceRule | None:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None
        return WorkspaceRule(
            path=_expand_path(cleaned),
            raw_path=cleaned,
            source_file=source_file,
        )

    if isinstance(raw, dict):
        raw_path = str(raw.get("path") or "").strip()
        if not raw_path:
            return None
        desc = str(raw.get("description") or "").strip()
        label = str(raw.get("label") or "").strip()
        raw_extras = raw.get("extra_dirs") or []
        extras: list[Path] = []
        if isinstance(raw_extras, list):
            for item in raw_extras:
                if isinstance(item, str) and item.strip():
                    extras.append(_expand_path(item))
        return WorkspaceRule(
            path=_expand_path(raw_path),
            raw_path=raw_path,
            description=desc,
            label=label,
            extra_dirs=tuple(extras),
            source_file=source_file,
        )

    return None


def _merge_file_into(config: WorkspaceConfig, path: Path) -> None:
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to parse workspace config %s: %s", path, exc)
        return
    if not isinstance(data, dict):
        logger.warning("Workspace config %s must be a JSON object.", path)
        return

    src = str(path)
    config.loaded_files.append(path)

    raw_cats = data.get("categories")
    if isinstance(raw_cats, dict):
        for key, val in raw_cats.items():
            k = str(key).strip()
            if not k:
                continue
            rule = _parse_entry(val, src)
            if rule is not None:
                config.categories[k] = rule

    raw_chs = data.get("channels")
    if isinstance(raw_chs, dict):
        for key, val in raw_chs.items():
            k = str(key).strip()
            if not k:
                continue
            rule = _parse_entry(val, src)
            if rule is not None:
                config.channels[k] = rule

    if "default" in data:
        if data["default"] is None:
            config.default = None
        else:
            rule = _parse_entry(data["default"], src)
            if rule is not None:
                config.default = rule


def load_workspace_config(explicit_path: str = "") -> WorkspaceConfig:
    """Dynamically load and merge PC-shared, repo-local, and explicit workspace maps."""
    config = WorkspaceConfig()
    seen: set[Path] = set()
    candidates: list[Path] = [USER_WORKSPACES_PATH, LOCAL_WORKSPACES_PATH]
    if explicit_path.strip():
        candidates.append(_expand_path(explicit_path))

    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        _merge_file_into(config, resolved)

    return config


def _lookup_case_insensitive(
    mapping: dict[str, WorkspaceRule], target: str, *, strip_hash: bool = False
) -> tuple[str, WorkspaceRule] | None:
    if not target:
        return None
    norm = target.strip()
    if strip_hash:
        norm = norm.lstrip("#")
    norm_lower = norm.lower()
    if not norm_lower:
        return None

    for key, rule in mapping.items():
        k_norm = key.strip()
        if strip_hash:
            k_norm = k_norm.lstrip("#")
        if k_norm.lower() == norm_lower:
            return key, rule
    return None


def resolve_workspace(
    config: WorkspaceConfig,
    *,
    channel_id: str = "",
    channel_name: str = "",
    category_id: str = "",
    category_name: str = "",
) -> WorkspaceMatch | None:
    """Resolve the matching workspace using strict precedence:

    1. Channel ID
    2. Channel Name (case-insensitive, ignores leading '#')
    3. Category ID (also covers Forum posts / Threads inside that category)
    4. Category Name (case-insensitive exact match)
    5. Default fallback
    """
    ch_id = channel_id.strip()
    if ch_id and ch_id in config.channels:
        return WorkspaceMatch(
            rule=config.channels[ch_id],
            matched_by="channel_id",
            matched_key=ch_id,
        )

    ch_hit = _lookup_case_insensitive(config.channels, channel_name, strip_hash=True)
    if ch_hit is not None:
        return WorkspaceMatch(
            rule=ch_hit[1],
            matched_by="channel_name",
            matched_key=ch_hit[0],
        )

    cat_id = category_id.strip()
    if cat_id and cat_id in config.categories:
        return WorkspaceMatch(
            rule=config.categories[cat_id],
            matched_by="category_id",
            matched_key=cat_id,
        )

    cat_hit = _lookup_case_insensitive(config.categories, category_name)
    if cat_hit is not None:
        return WorkspaceMatch(
            rule=cat_hit[1],
            matched_by="category_name",
            matched_key=cat_hit[0],
        )

    if config.default is not None:
        return WorkspaceMatch(
            rule=config.default,
            matched_by="default",
            matched_key="*",
        )

    return None


def _read_raw_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"categories": {}, "channels": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("categories", {})
            data.setdefault("channels", {})
            return data
    except Exception:
        pass
    return {"categories": {}, "channels": {}}


def upsert_workspace_mapping(
    target_path: Path,
    *,
    scope: Literal["category", "channel", "default"],
    key: str,
    folder_path: str,
    description: str = "",
    label: str = "",
) -> Path:
    """Create or update a workspace mapping entry in target_path."""
    data = _read_raw_json(target_path)
    entry: dict[str, Any] = {"path": folder_path.strip()}
    if description.strip():
        entry["description"] = description.strip()
    if label.strip():
        entry["label"] = label.strip()

    if scope == "default":
        data["default"] = entry
    elif scope == "category":
        cats = data.setdefault("categories", {})
        cats[key.strip()] = entry
    elif scope == "channel":
        chs = data.setdefault("channels", {})
        chs[key.strip()] = entry
    else:
        raise ValueError(f"Unsupported scope: {scope}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target_path


def remove_workspace_mapping(
    target_path: Path,
    *,
    scope: Literal["category", "channel", "default"],
    key: str,
) -> bool:
    """Remove a workspace mapping entry from target_path. Returns True if removed."""
    if not target_path.is_file():
        return False
    data = _read_raw_json(target_path)
    removed = False
    if scope == "default":
        if "default" in data:
            del data["default"]
            removed = True
    elif scope == "category":
        cats = data.get("categories")
        if isinstance(cats, dict) and key.strip() in cats:
            del cats[key.strip()]
            removed = True
    elif scope == "channel":
        chs = data.get("channels")
        if isinstance(chs, dict) and key.strip() in chs:
            del chs[key.strip()]
            removed = True

    if removed:
        target_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return removed


def format_workspace_summary(
    config: WorkspaceConfig,
    *,
    machine_label: str = "",
) -> str:
    """Render a readable Japanese summary of loaded workspace bindings."""
    title_suffix = f" [{machine_label}]" if machine_label else ""
    lines = [f"=== プロジェクトフォルダ紐付け設定{title_suffix} ==="]
    if config.loaded_files:
        lines.append("読み込みファイル:")
        for fp in config.loaded_files:
            lines.append(f"  - {fp}")
    else:
        lines.append(f"読み込みファイル: なし (既定パス: {USER_WORKSPACES_PATH})")

    if config.categories:
        lines.append("\n[カテゴリ紐付け]")
        for key, rule in config.categories.items():
            mark = "✅" if rule.exists else "⚠️ 未存在"
            desc = f" — {rule.description}" if rule.description else ""
            disp = f"{rule.label} (ID: {key})" if (rule.label and rule.label != key) else key
            lines.append(f"  - {disp} -> {rule.path} ({mark}){desc}")

    if config.channels:
        lines.append("\n[チャンネル個別紐付け（カテゴリより優先）]")
        for key, rule in config.channels.items():
            mark = "✅" if rule.exists else "⚠️ 未存在"
            desc = f" — {rule.description}" if rule.description else ""
            disp = f"{rule.label} (ID: {key})" if (rule.label and rule.label != key) else key
            lines.append(f"  - {disp} -> {rule.path} ({mark}){desc}")

    if config.default is not None:
        mark = "✅" if config.default.exists else "⚠️ 未存在"
        desc = f" — {config.default.description}" if config.default.description else ""
        lines.append("\n[デフォルト]")
        lines.append(f"  - * -> {config.default.path} ({mark}){desc}")

    if not config.categories and not config.channels and config.default is None:
        lines.append(
            "\n紐付けルールはまだ登録されていません。\n"
            "例: discord-cli workspace set --category \"研究\" --path \"~/Desktop/Research\""
        )
    return "\n".join(lines)
