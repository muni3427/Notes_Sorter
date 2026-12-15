from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Font

LOG_COLUMNS = [
    "Sync Date",
    "Message Time",
    "Source Chat",
    "Category",
    "Doc Type",
    "Confidence",
    "Source",
]


class NotesLogger:
    """Manages Excel-only logging (notes_log.xlsx), hash deduplication, and formatting."""

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = Path(vault_dir)
        self.xlsx_path = self.vault_dir / "notes_log.xlsx"
        self.hash_index_path = self.vault_dir / ".notes_hashes.json"

    def _load_index_hashes(self) -> set[str]:
        if not self.hash_index_path.exists():
            return set()
        try:
            data = json.loads(self.hash_index_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return {str(h).strip() for h in data if str(h).strip()}
        except Exception:
            pass
        return set()

    def _save_index_hashes(self, hashes: set[str]) -> None:
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.hash_index_path.write_text(
            json.dumps(sorted(h for h in hashes if h), indent=2),
            encoding="utf-8",
        )

    def is_writable(self) -> bool:
        """Return False if notes_log.xlsx exists and is currently locked (e.g., open in Excel)."""
        if not self.xlsx_path.exists():
            return True
        try:
            with self.xlsx_path.open("r+b"):
                return True
        except PermissionError:
            return False
        except OSError:
            return True

    def _style_and_save(self, wb: openpyxl.Workbook, ws: Any) -> bool:
        """Apply bold header, frozen top row, auto-fit column widths (max 60), and save."""
        for col_idx in range(1, len(LOG_COLUMNS) + 1):
            ws.cell(row=1, column=col_idx).font = Font(bold=True)

        ws.freeze_panes = "A2"

        for col_cells in ws.columns:
            col_letter = col_cells[0].column_letter
            max_len = 0
            for cell in col_cells:
                val = str(cell.value or "")
                if len(val) > max_len:
                    max_len = len(val)
            ws.column_dimensions[col_letter].width = min(max_len + 2, 60)

        try:
            self.vault_dir.mkdir(parents=True, exist_ok=True)
            wb.save(str(self.xlsx_path))
            return True
        except PermissionError:
            print("[WARN] notes_log.xlsx is open in Excel, skipped saving. Close Excel and retry.")
            return False

    def _load_or_create_workbook(self) -> tuple[openpyxl.Workbook, Any]:
        """Load existing notes_log.xlsx (migrating columns if needed) or create a new one."""
        if self.xlsx_path.exists():
            wb = openpyxl.load_workbook(str(self.xlsx_path))
            ws = wb.active
            existing_headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
            if existing_headers != LOG_COLUMNS:
                # Migrate rows to current LOG_COLUMNS
                old_rows: list[dict[str, Any]] = []
                for r in range(2, ws.max_row + 1):
                    row_dict = {
                        str(existing_headers[c - 1]): ws.cell(row=r, column=c).value
                        for c in range(1, len(existing_headers) + 1)
                        if existing_headers[c - 1]
                    }
                    old_rows.append(row_dict)
                # Preserve any SHA-256 hashes from older log format before migrating columns
                migrated_hashes = {
                    str(r.get("SHA-256") or "").strip()
                    for r in old_rows
                    if str(r.get("SHA-256") or "").strip()
                }
                if migrated_hashes:
                    existing_hashes = self._load_index_hashes()
                    self._save_index_hashes(existing_hashes | migrated_hashes)
                wb = openpyxl.Workbook()
                ws = wb.active
                ws.title = "Notes Log"
                ws.append(LOG_COLUMNS)
                for row_dict in old_rows:
                    ws.append([row_dict.get(col, "") or "" for col in LOG_COLUMNS])
            return wb, ws

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Notes Log"
        ws.append(LOG_COLUMNS)
        return wb, ws

    def read_all_rows(self) -> list[dict[str, str]]:
        """Read all rows from notes_log.xlsx."""
        if not self.xlsx_path.exists():
            return []

        wb = openpyxl.load_workbook(str(self.xlsx_path), data_only=True)
        ws = wb.active
        headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
        rows: list[dict[str, str]] = []
        for r in range(2, ws.max_row + 1):
            raw_row = {
                str(headers[c - 1]): ws.cell(row=r, column=c).value
                for c in range(1, len(headers) + 1)
                if headers[c - 1]
            }
            if any(v is not None and str(v).strip() != "" for v in raw_row.values()):
                rows.append({col: str(raw_row.get(col) or "") for col in LOG_COLUMNS})
        return rows

    def rewrite_all_rows(self, rows: list[dict[str, Any]]) -> None:
        """Overwrite notes_log.xlsx with the given rows."""
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Notes Log"
        ws.append(LOG_COLUMNS)
        for row in rows:
            ws.append([row.get(col, "") for col in LOG_COLUMNS])
        self._style_and_save(wb, ws)

    def load_hashes(self) -> set[str]:
        """Return the set of SHA-256 values already logged."""
        hashes = self._load_index_hashes()
        for row in self.read_all_rows():
            sha = row.get("SHA-256", "").strip()
            if sha:
                hashes.add(sha)
        return hashes

    def append_row(self, row_dict: dict[str, Any]) -> bool:
        """Append one row to notes_log.xlsx, then record SHA-256 internally only if save succeeded."""
        wb, ws = self._load_or_create_workbook()
        ws.append([row_dict.get(col, "") for col in LOG_COLUMNS])
        if not self._style_and_save(wb, ws):
            return False
        sha = str(row_dict.get("SHA-256") or "").strip()
        if sha:
            hashes = self._load_index_hashes()
            if sha not in hashes:
                hashes.add(sha)
                self._save_index_hashes(hashes)
        return True

    def update_row_by_hash(self, sha256: str, updates: dict[str, Any]) -> bool:
        """Update an existing row matching sha256 in place. Never adds rows."""
        rows = self.read_all_rows()
        updated = False
        for row in rows:
            if row.get("SHA-256", "").strip() == sha256:
                for key, val in updates.items():
                    if key in LOG_COLUMNS:
                        row[key] = val
                updated = True
                break
        if updated:
            self.rewrite_all_rows(rows)
        return updated

    def rebuild_xlsx(self) -> None:
        """Ensure notes_log.xlsx exists and is properly formatted."""
        wb, ws = self._load_or_create_workbook()
        self._style_and_save(wb, ws)
