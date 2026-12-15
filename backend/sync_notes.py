from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

try:
    from .processor import ensure_vault_structure, load_config, process_inbox
except ImportError:
    from processor import ensure_vault_structure, load_config, process_inbox

FETCH_MARKER = "FETCH_RESULT_JSON:"


def _load_sync_state(state_file: Path) -> tuple[dict[str, int], dict[str, int]]:
    if not state_file.exists():
        return {}, {}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            src = raw.get("chats") if isinstance(raw.get("chats"), dict) else raw
            chats = {
                str(k): int(v)
                for k, v in src.items()
                if isinstance(v, (int, float))
            }
            raw_retries = raw.get("retries") if isinstance(raw.get("retries"), dict) else {}
            retries = {
                str(k): int(v)
                for k, v in raw_retries.items()
                if isinstance(v, (int, float)) and int(v) > 0
            }
            return chats, retries
    except Exception:
        pass
    return {}, {}


def _save_sync_state(
    state_file: Path,
    merged_chats: dict[str, int],
    retries: dict[str, int] | None = None,
) -> None:
    tmp_path = state_file.with_name(f"{state_file.name}.tmp")
    payload: dict[str, object] = {"chats": merged_chats}
    if retries:
        payload["retries"] = retries
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(
            json.dumps(payload, indent=2),
            encoding="utf-8",
        )
        os.replace(str(tmp_path), str(state_file))
    except OSError as exc:
        print(f"[WARN] Failed to save sync state ({state_file}): {exc}")
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _check_prerequisites(cfg: object, project_root: Path, fetcher_script: Path) -> bool:
    if not shutil.which("node"):
        print("[ERROR] Node.js was not found in PATH.")
        print("[HINT] Install Node.js LTS and run setup.bat again.")
        return False

    if not fetcher_script.exists():
        print(f"[ERROR] Fetcher script not found: {fetcher_script}")
        return False

    node_modules = project_root / "wa_fetcher" / "node_modules"
    if not node_modules.exists():
        print(f"[ERROR] WhatsApp fetcher dependencies not installed: {node_modules}")
        print("[HINT] Run setup.bat (or run 'npm install' inside wa_fetcher) first.")
        return False

    try:
        cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
        cfg.vault_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"[ERROR] Cannot access or create required folders: {exc}")
        return False

    return True


def _count_inbox_files(inbox_dir: Path, allowed_extensions: list[str]) -> int:
    if not inbox_dir.exists():
        return 0
    allowed = {ext.lower() for ext in allowed_extensions}
    return sum(1 for p in inbox_dir.iterdir() if p.is_file() and p.suffix.lower() in allowed)


def _print_sort_notes(summary: dict[str, int], downloaded: int = 0, expired: int = 0, failed: int = 0) -> None:
    if expired > 0:
        print(f"[NOTE] {expired} file(s) could not be downloaded (media expired on WhatsApp or timed out).")
    if failed > 0:
        print(f"[NOTE] {failed} file(s) failed to save to WA_Inbox.")
    if summary.get("needs_review", 0) > 0:
        print(f"[NOTE] {summary['needs_review']} file(s) moved to Needs_Review — check Desktop\\Notes_Vault\\Needs_Review.")
    if summary.get("errors", 0) > 0:
        print(f"[WARN] {summary['errors']} file(s) had errors during sorting (check if notes_log.xlsx is open in Excel).")
    if downloaded == 0 and expired == 0 and failed == 0 and summary.get("sorted", 0) == 0 and summary.get("duplicates", 0) == 0:
        print("[SYNC DONE] Everything is up to date — no new WhatsApp documents or pending files.")
    else:
        print(
            f"[SYNC DONE] downloaded={downloaded}, expired={expired}, failed={failed}, "
            f"sorted={summary['sorted']}, duplicates={summary['duplicates']}, "
            f"needs_review={summary['needs_review']}, errors={summary['errors']}"
        )


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _acquire_sync_lock(lock_file: Path) -> bool:
    if lock_file.exists():
        try:
            raw = lock_file.read_text(encoding="utf-8").strip()
            existing_pid = int(raw)
            if existing_pid != os.getpid() and _is_pid_running(existing_pid):
                return False
        except (ValueError, OSError):
            pass
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text(str(os.getpid()), encoding="utf-8")
        return True
    except OSError as exc:
        print(f"[WARN] Could not create lock file ({lock_file}): {exc}")
        return True


def _release_sync_lock(lock_file: Path) -> None:
    try:
        if lock_file.exists():
            lock_file.unlink()
    except OSError:
        pass


def run_sync() -> int:
    cfg_path = Path(__file__).resolve().parent / "config.yaml"
    try:
        cfg = load_config(cfg_path)
    except Exception as exc:
        print(f"[ERROR] Failed to load configuration ({cfg_path}): {exc}")
        return 1

    project_root = Path(__file__).resolve().parent.parent
    fetcher_script = project_root / "wa_fetcher" / "fetcher.js"

    if not _check_prerequisites(cfg, project_root, fetcher_script):
        return 1

    lock_file = cfg.state_file.parent / "sync.lock"
    if not _acquire_sync_lock(lock_file):
        print("[WARN] Another sync is already running. Wait for it to finish and try again.")
        return 1

    try:
        return _run_sync_locked(cfg, project_root, fetcher_script)
    finally:
        _release_sync_lock(lock_file)


def _run_sync_locked(cfg: object, project_root: Path, fetcher_script: Path) -> int:
    ensure_vault_structure(cfg)

    cmd = ["node", str(fetcher_script), "--state-file", str(cfg.state_file)]
    print(f"[SYNC] Starting WhatsApp fetcher -> {cfg.inbox_dir}")

    proc = subprocess.Popen(
        cmd,
        cwd=str(project_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    fetch_result: dict | None = None
    assert proc.stdout is not None
    for line in proc.stdout:
        stripped = line.rstrip("\r\n")
        if stripped.startswith(FETCH_MARKER):
            payload = stripped[len(FETCH_MARKER):].strip()
            try:
                fetch_result = json.loads(payload)
            except json.JSONDecodeError as exc:
                print(f"[WARN] Failed to parse FETCH_RESULT_JSON: {exc}")
        else:
            print(stripped, flush=True)

    return_code = proc.wait()
    if return_code != 0:
        reason_map = {
            2: "WhatsApp sync stopped: no internet connection or WhatsApp Web unreachable.",
            3: "WhatsApp sync stopped: Chrome or Microsoft Edge was not found.",
            4: "WhatsApp sync stopped: WhatsApp session logged out or authentication failed.",
            5: "WhatsApp sync stopped: browser closed unexpectedly.",
        }
        print(f"[SYNC STOPPED] {reason_map.get(return_code, f'Fetcher exited with code {return_code}.')}")

        pending = _count_inbox_files(cfg.inbox_dir, cfg.allowed_extensions)
        if pending > 0:
            print(f"[INFO] Found {pending} previously downloaded file(s) in WA_Inbox. Sorting them offline...")
            summary = process_inbox(cfg)
            _print_sort_notes(summary)
        else:
            print("[INFO] No pending files in WA_Inbox to sort.")
        return return_code

    if fetch_result:
        chats_update = fetch_result.get("chats")
        retries_update = fetch_result.get("retries")
        if isinstance(chats_update, dict) or isinstance(retries_update, dict):
            state, retries = _load_sync_state(cfg.state_file)
            if isinstance(chats_update, dict):
                for chat_id, ts in chats_update.items():
                    if isinstance(ts, (int, float)):
                        state[chat_id] = max(state.get(chat_id, 0), int(ts))
            if isinstance(retries_update, dict):
                retries = {
                    str(k): int(v)
                    for k, v in retries_update.items()
                    if isinstance(v, (int, float)) and int(v) > 0
                }
            _save_sync_state(cfg.state_file, state, retries)

    downloaded = fetch_result.get("downloaded", 0) if fetch_result else 0
    expired = fetch_result.get("expired", 0) if fetch_result else 0
    failed = fetch_result.get("failed", 0) if fetch_result else 0
    print(f"[SYNC] Fetch complete (downloaded={downloaded}, expired={expired}, failed={failed}). Starting sorter...")

    summary = process_inbox(cfg)
    _print_sort_notes(summary, downloaded=downloaded, expired=expired, failed=failed)
    return 0


if __name__ == "__main__":
    sys.exit(run_sync())
