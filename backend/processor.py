from __future__ import annotations

import argparse
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

try:
    from .classifier import ClassResult, check_ollama_ready, classify_document, unload_model
    from .extractor import compute_sha256, extract_snippet, parse_transit_name
    from .logger import NotesLogger
except ImportError:
    from classifier import ClassResult, check_ollama_ready, classify_document, unload_model
    from extractor import compute_sha256, extract_snippet, parse_transit_name
    from logger import NotesLogger


class AppConfig(BaseModel):
    inbox_dir: Path
    vault_dir: Path
    state_file: Path
    use_ai: bool = True
    model: str
    allowed_extensions: list[str]
    confidence_threshold: float
    snippet_max_chars: int
    min_text_chars: int
    categories: list[str]
    folder_map: dict[str, str] = Field(default_factory=dict)
    courses: dict[str, str] = Field(default_factory=dict)
    filename_rules: dict[str, list[str]] = Field(default_factory=dict)
    title_rules: dict[str, list[str]] = Field(default_factory=dict)


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load config.yaml and resolve all paths relative to its directory (with ~ expansion)."""
    resolved_cfg_path = (
        Path(config_path).resolve()
        if config_path is not None
        else Path(__file__).resolve().parent / "config.yaml"
    )
    base_dir = resolved_cfg_path.parent

    with resolved_cfg_path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    def _resolve_desktop_dir() -> Path:
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                desktop_val, _ = winreg.QueryValueEx(key, "Desktop")
                expanded = Path(os.path.expandvars(desktop_val)).expanduser()
                if expanded.exists():
                    return expanded
        except Exception:
            pass
        onedrive_desktop = Path.home() / "OneDrive" / "Desktop"
        if not (Path.home() / "Desktop").exists() and onedrive_desktop.exists():
            return onedrive_desktop
        return Path.home() / "Desktop"

    def _resolve_path(raw_val: str) -> Path:
        if raw_val == "~/Desktop" or raw_val.startswith("~/Desktop/") or raw_val.startswith("~/Desktop\\"):
            suffix = raw_val[len("~/Desktop"):].lstrip("/\\")
            desktop = _resolve_desktop_dir()
            return (desktop / suffix).resolve() if suffix else desktop.resolve()
        p = Path(raw_val).expanduser()
        return p.resolve() if p.is_absolute() else (base_dir / p).resolve()

    return AppConfig(
        inbox_dir=_resolve_path(raw["inbox_dir"]),
        vault_dir=_resolve_path(raw["vault_dir"]),
        state_file=_resolve_path(raw["state_file"]),
        use_ai=bool(raw.get("use_ai", True)),
        model=raw["model"],
        allowed_extensions=raw["allowed_extensions"],
        confidence_threshold=float(raw["confidence_threshold"]),
        snippet_max_chars=int(raw["snippet_max_chars"]),
        min_text_chars=int(raw["min_text_chars"]),
        categories=list(raw["categories"]),
        folder_map={k: str(v) for k, v in (raw.get("folder_map") or {}).items()},
        courses=dict(raw.get("courses") or {}),
        filename_rules={k: list(v) for k, v in (raw.get("filename_rules") or {}).items()},
        title_rules={k: list(v) for k, v in (raw.get("title_rules") or {}).items()},
    )


def _category_rel_dir(cfg: AppConfig, category: str) -> Path:
    """Resolve the relative folder path inside Notes_Vault for a category."""
    rel = cfg.folder_map.get(category, category)
    return Path(rel)


def ensure_vault_structure(cfg: AppConfig) -> None:
    """Create Notes_Vault and all configured category/nested subfolders."""
    cfg.vault_dir.mkdir(parents=True, exist_ok=True)
    for category in cfg.categories:
        (cfg.vault_dir / _category_rel_dir(cfg, category)).mkdir(parents=True, exist_ok=True)


def _category_from_path(cfg: AppConfig, file_path: Path) -> str:
    """Infer category name from a file's relative parent folder inside Notes_Vault."""
    rel_parent = file_path.relative_to(cfg.vault_dir).parent.as_posix()
    reverse_map = {Path(v).as_posix(): k for k, v in cfg.folder_map.items()}
    return reverse_map.get(rel_parent, file_path.parent.name)


def _sanitize_original_filename(original_name: str, fallback_ext: str) -> str:
    """Keep the original filename, stripping only Windows-disallowed characters."""
    cleaned = re.sub(r'[\\/:*?"<>|]', "", original_name or "").strip()
    if not cleaned:
        return f"document{fallback_ext}"
    if not Path(cleaned).suffix and fallback_ext:
        cleaned = f"{cleaned}{fallback_ext}"
    return cleaned


def _resolve_unique_path(target_dir: Path, filename: str, ignore_path: Path | None = None) -> Path:
    """Resolve collisions in target_dir by appending _2, _3, etc. before extension."""
    candidate = target_dir / filename
    if (ignore_path is not None and candidate.resolve() == ignore_path.resolve()) or not candidate.exists():
        return candidate

    stem = Path(filename).stem
    suffix = Path(filename).suffix
    counter = 2
    while True:
        candidate = target_dir / f"{stem}_{counter}{suffix}"
        if (ignore_path is not None and candidate.resolve() == ignore_path.resolve()) or not candidate.exists():
            return candidate
        counter += 1


def _vault_files(vault_dir: Path, allowed_exts: set[str]) -> list[Path]:
    """Return all eligible files inside category subdirectories of vault_dir."""
    if not vault_dir.exists():
        return []
    files: list[Path] = []
    for p in sorted(vault_dir.rglob("*"), key=lambda x: str(x).lower()):
        if not p.is_file():
            continue
        if p.parent == vault_dir:
            continue
        if p.suffix.lower() in allowed_exts:
            files.append(p)
    return files


def _parse_date_key(msg_time_str: str, file_path: Path) -> str:
    """Return sortable YYYY-MM-DD HH:MM:SS key for earliest-date comparison."""
    if msg_time_str:
        return msg_time_str
    m = re.match(r"^(\d{4}-\d{2}-\d{2})_", file_path.name)
    if m:
        return f"{m.group(1)} 00:00:00"
    try:
        return datetime.fromtimestamp(file_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        return "9999-99-99 99:99:99"


def dedupe_vault(cfg: AppConfig, apply: bool = False) -> dict[str, int]:
    """Hash every file in Notes_Vault, keep earliest message date (tie: first in log), delete rest."""
    logger = NotesLogger(cfg.vault_dir)
    rows = logger.read_all_rows()
    allowed_exts = {ext.lower() for ext in cfg.allowed_extensions}
    files = _vault_files(cfg.vault_dir, allowed_exts)

    log_by_hash: dict[str, tuple[int, dict[str, str]]] = {}
    for idx, row in enumerate(rows):
        sha = row.get("SHA-256", "").strip()
        if sha and sha not in log_by_hash:
            log_by_hash[sha] = (idx, row)

    groups: dict[str, list[Path]] = {}
    for fp in files:
        try:
            sha = compute_sha256(fp)
        except (PermissionError, OSError) as exc:
            print(f"[WARN] Skipped locked/inaccessible file during dedupe: {fp.relative_to(cfg.vault_dir)} ({exc})")
            continue
        groups.setdefault(sha, []).append(fp)

    duplicates_found = 0
    deleted = 0
    kept_path_by_hash: dict[str, Path] = {}

    for sha, paths in groups.items():
        log_idx, log_row = log_by_hash.get(sha, (10**9, {}))
        msg_time_str = log_row.get("Message Time", "")

        def sort_key(p: Path) -> tuple[str, int, str]:
            return (_parse_date_key(msg_time_str, p), log_idx, str(p))

        ordered = sorted(paths, key=sort_key)
        kept = ordered[0]
        kept_path_by_hash[sha] = kept

        for dup in ordered[1:]:
            duplicates_found += 1
            if apply:
                try:
                    dup.unlink()
                    deleted += 1
                    print(f"[DEDUPE DELETED] {dup.relative_to(cfg.vault_dir)} (kept {kept.relative_to(cfg.vault_dir)})")
                except (PermissionError, OSError) as exc:
                    print(f"[WARN] Could not delete locked duplicate {dup.relative_to(cfg.vault_dir)}: {exc}")
            else:
                print(f"[DRY-RUN DELETE] {dup.relative_to(cfg.vault_dir)} (would keep {kept.relative_to(cfg.vault_dir)})")

    if apply and rows:
        seen_hashes: set[str] = set()
        new_rows: list[dict[str, str]] = []
        for row in rows:
            sha = row.get("SHA-256", "").strip()
            if sha:
                if sha in seen_hashes:
                    continue
                seen_hashes.add(sha)
                if sha in kept_path_by_hash:
                    kept = kept_path_by_hash[sha]
                    row["Final Path"] = str(kept)
                    row["New Filename"] = kept.name
                    row["Category"] = _category_from_path(cfg, kept)
            new_rows.append(row)

        logger.rewrite_all_rows(new_rows)

    stats = {
        "scanned": len(files),
        "unique_hashes": len(groups),
        "duplicates_found": duplicates_found,
        "deleted": deleted,
    }
    print(
        f"[DEDUPE SUMMARY] scanned={stats['scanned']}, unique_hashes={stats['unique_hashes']}, "
        f"duplicates_found={stats['duplicates_found']}, deleted={stats['deleted']}, apply={apply}"
    )
    return stats


def rebuild_vault(cfg: AppConfig, apply: bool = False) -> dict[str, int]:
    """Re-classify and move existing Notes_Vault files keeping original filenames, updating CSV rows by SHA-256."""
    logger = NotesLogger(cfg.vault_dir)
    rows = logger.read_all_rows()
    allowed_exts = {ext.lower() for ext in cfg.allowed_extensions}
    files = _vault_files(cfg.vault_dir, allowed_exts)

    row_by_hash = {row.get("SHA-256", "").strip(): row for row in rows if row.get("SHA-256", "").strip()}

    moved = 0
    unchanged = 0
    errors = 0

    try:
        for fp in files:
            try:
                sha = compute_sha256(fp)
                existing_row = row_by_hash.get(sha, {})

                source_chat = existing_row.get("Source Chat") or "Unknown"
                original_name = existing_row.get("Original Name") or fp.name

                snippet = extract_snippet(fp, cfg.snippet_max_chars)
                result = classify_document(cfg, original_name, source_chat, snippet)

                safe_name = _sanitize_original_filename(original_name, fp.suffix.lower())
                target_dir = cfg.vault_dir / _category_rel_dir(cfg, result.category)
                target_path = _resolve_unique_path(target_dir, safe_name, ignore_path=fp)

                old_rel = fp.relative_to(cfg.vault_dir)
                new_rel = target_path.relative_to(cfg.vault_dir)
                print(f"[REBUILD] {old_rel} -> {new_rel} ({result.reason})")

                if apply:
                    if fp.resolve() != target_path.resolve():
                        target_dir.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(fp), str(target_path))
                        moved += 1
                    else:
                        unchanged += 1

                    if sha in row_by_hash:
                        logger.update_row_by_hash(
                            sha,
                            {
                                "Category": result.category,
                                "Doc Type": result.doc_type,
                                "New Filename": target_path.name,
                                "Final Path": str(target_path),
                                "Summary": result.summary,
                                "Model Category": result.model_category,
                                "Confidence": f"{result.confidence:.2f}",
                                "Source": result.source,
                            },
                        )
                else:
                    if fp.resolve() != target_path.resolve():
                        moved += 1
                    else:
                        unchanged += 1

            except Exception as exc:
                print(f"[ERROR] {fp.name}: {exc}")
                errors += 1
    finally:
        unload_model(cfg.model)

    if apply:
        logger.rebuild_xlsx()

    stats = {"moved": moved, "unchanged": unchanged, "errors": errors}
    print(f"[REBUILD SUMMARY] moved={moved}, unchanged={unchanged}, errors={errors}, apply={apply}")
    return stats


def process_inbox(cfg: AppConfig) -> dict[str, int]:
    """Process all eligible documents in cfg.inbox_dir and sort into cfg.vault_dir."""
    ensure_vault_structure(cfg)
    logger = NotesLogger(cfg.vault_dir)
    known_hashes = logger.load_hashes()
    allowed_exts = {ext.lower() for ext in cfg.allowed_extensions}

    counts = {
        "sorted": 0,
        "duplicates": 0,
        "needs_review": 0,
        "errors": 0,
    }

    if not cfg.inbox_dir.exists():
        print("[INFO] WA_Inbox folder does not exist yet — no new files to sort.")
        dedupe_vault(cfg, apply=True)
        logger.rebuild_xlsx()
        return counts

    files = sorted(
        (p for p in cfg.inbox_dir.iterdir() if p.is_file() and p.suffix.lower() in allowed_exts),
        key=lambda p: p.name.lower(),
    )

    if not files:
        print("[INFO] WA_Inbox is empty — no new files to sort.")
        dedupe_vault(cfg, apply=True)
        logger.rebuild_xlsx()
        return counts

    if not logger.is_writable():
        print(
            f"[ERROR] notes_log.xlsx is currently open in Excel. "
            f"Close Excel and re-run — leaving {len(files)} file(s) in WA_Inbox."
        )
        counts["errors"] += 1
        return counts

    if getattr(cfg, "use_ai", True):
        ollama_ok, ollama_reason = check_ollama_ready(cfg.model)
        if not ollama_ok:
            print(f"[ERROR] {ollama_reason}")
            print(
                f"[HINT] Start Ollama and run 'ollama pull {cfg.model}' "
                f"(or set use_ai: false in backend/config.yaml). Leaving {len(files)} file(s) in WA_Inbox."
            )
            counts["errors"] += 1
            return counts

    sync_date_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    used_ai = False

    try:
        for file_path in files:
            try:
                if file_path.stat().st_size == 0:
                    chat, msg_ts, original_name = parse_transit_name(file_path)
                    msg_time_str = datetime.fromtimestamp(msg_ts).strftime("%Y-%m-%d %H:%M:%S")
                    safe_name = _sanitize_original_filename(original_name, file_path.suffix.lower())
                    rel_dir = _category_rel_dir(cfg, "Needs_Review")
                    target_dir = cfg.vault_dir / rel_dir
                    target_dir.mkdir(parents=True, exist_ok=True)
                    target_path = _resolve_unique_path(target_dir, safe_name)
                    shutil.move(str(file_path), str(target_path))
                    logger.append_row(
                        {
                            "Sync Date": sync_date_str,
                            "Message Time": msg_time_str,
                            "Source Chat": chat,
                            "Category": "Needs_Review",
                            "Doc Type": "Invalid_Download",
                            "Confidence": "0.00",
                            "Source": "rule",
                        }
                    )
                    counts["sorted"] += 1
                    counts["needs_review"] += 1
                    print(f"[NEEDS REVIEW] {original_name} -> {rel_dir.as_posix()}/{target_path.name} (empty 0-byte file)")
                    continue

                file_hash = compute_sha256(file_path)

                if file_hash in known_hashes:
                    file_path.unlink()
                    counts["duplicates"] += 1
                    print(f"[DUPLICATE SKIPPED] {file_path.name}")
                    continue

                chat, msg_ts, original_name = parse_transit_name(file_path)
                snippet = extract_snippet(file_path, cfg.snippet_max_chars)
                result: ClassResult = classify_document(cfg, original_name, chat, snippet)
                if result.source in {"llm", "hybrid"}:
                    used_ai = True

                msg_dt = datetime.fromtimestamp(msg_ts)
                msg_time_str = msg_dt.strftime("%Y-%m-%d %H:%M:%S")

                safe_name = _sanitize_original_filename(original_name, file_path.suffix.lower())
                rel_dir = _category_rel_dir(cfg, result.category)
                target_dir = cfg.vault_dir / rel_dir
                target_dir.mkdir(parents=True, exist_ok=True)
                target_path = _resolve_unique_path(target_dir, safe_name)

                shutil.move(str(file_path), str(target_path))

                logger.append_row(
                    {
                        "Sync Date": sync_date_str,
                        "Message Time": msg_time_str,
                        "Source Chat": chat,
                        "Category": result.category,
                        "Doc Type": result.doc_type,
                        "Original Name": original_name,
                        "New Filename": target_path.name,
                        "Final Path": str(target_path),
                        "Summary": result.summary,
                        "SHA-256": file_hash,
                        "Model Category": result.model_category,
                        "Confidence": f"{result.confidence:.2f}",
                        "Source": result.source,
                    }
                )
                known_hashes.add(file_hash)

                counts["sorted"] += 1
                if result.category == "Needs_Review":
                    counts["needs_review"] += 1

                print(
                    f"[SORTED] {original_name} -> {rel_dir.as_posix()}/{target_path.name} "
                    f"(conf {result.confidence:.2f}, {result.reason})"
                )

            except Exception as exc:
                print(f"[ERROR] {file_path.name}: {exc}")
                counts["errors"] += 1
                continue
    finally:
        if used_ai:
            unload_model(cfg.model)

    dedupe_vault(cfg, apply=True)
    logger.rebuild_xlsx()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Sorter Vault Processor")
    parser.add_argument("--dedupe-vault", action="store_true", help="Deduplicate existing files in Notes_Vault")
    parser.add_argument("--rebuild-vault", action="store_true", help="Re-classify and move files in Notes_Vault")
    parser.add_argument("--apply", action="store_true", help="Apply deletions/moves (default is dry run)")
    args = parser.parse_args()

    config = load_config(Path(__file__).resolve().parent / "config.yaml")

    if args.dedupe_vault:
        dedupe_vault(config, apply=args.apply)
        return

    if args.rebuild_vault:
        rebuild_vault(config, apply=args.apply)
        return

    summary = process_inbox(config)
    print(
        f"[SUMMARY] sorted={summary['sorted']}, duplicates={summary['duplicates']}, "
        f"needs_review={summary['needs_review']}, errors={summary['errors']}"
    )


if __name__ == "__main__":
    main()
