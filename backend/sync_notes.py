from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

try:
    from .processor import ensure_vault_structure, load_config, process_inbox
except ImportError:
    from processor import ensure_vault_structure, load_config, process_inbox

FETCH_MARKER = "FETCH_RESULT_JSON:"


def _load_sync_state(state_file: Path) -> dict[str, int]:
    if not state_file.exists():
        return {}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            src = raw.get("chats") if isinstance(raw.get("chats"), dict) else raw
            return {
                str(k): int(v)
                for k, v in src.items()
                if isinstance(v, (int, float))
            }
    except Exception:
        pass
    return {}


def _save_sync_state(state_file: Path, merged_chats: dict[str, int]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"chats": merged_chats}, indent=2),
        encoding="utf-8",
    )


def run_sync() -> int:
    cfg_path = Path(__file__).resolve().parent / "config.yaml"
    cfg = load_config(cfg_path)
    ensure_vault_structure(cfg)

    project_root = Path(__file__).resolve().parent.parent
    fetcher_script = project_root / "wa_fetcher" / "fetcher.js"

    if not fetcher_script.exists():
        print(f"[ERROR] Fetcher script not found: {fetcher_script}")
        return 1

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
        print(f"[ERROR] Fetcher exited with code {return_code}")
        return return_code

    if fetch_result and isinstance(fetch_result.get("chats"), dict):
        state = _load_sync_state(cfg.state_file)
        for chat_id, ts in fetch_result["chats"].items():
            if isinstance(ts, (int, float)):
                state[chat_id] = max(state.get(chat_id, 0), int(ts))
        _save_sync_state(cfg.state_file, state)

    downloaded = fetch_result.get("downloaded", 0) if fetch_result else 0
    expired = fetch_result.get("expired", 0) if fetch_result else 0
    print(f"[SYNC] Fetch complete (downloaded={downloaded}, expired={expired}). Starting sorter...")

    summary = process_inbox(cfg)
    print(
        f"[SYNC DONE] downloaded={downloaded}, expired={expired}, "
        f"sorted={summary['sorted']}, duplicates={summary['duplicates']}, "
        f"needs_review={summary['needs_review']}, errors={summary['errors']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(run_sync())
