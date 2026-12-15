# AI Sorter

Automatically downloads `.pdf`, `.pptx`, and `.docx` documents from WhatsApp Web and sorts them into subject folders in `Desktop\Notes_Vault\` with an Excel log (`notes_log.xlsx`).

## Features
- **WhatsApp Web Sync**: Downloads `.pdf`, `.pptx`, and `.docx` attachments incrementally (last 3 days on first run, then only new messages).
- **Hybrid Classification**: Uses course codes, filename/title rules, and a local Ollama LLM (`qwen3.5:4b` or `qwen2.5:1.5b`) — or Rules-Only mode for low-RAM laptops.
- **Original Filenames & Deduplication**: Preserves original filenames, skips duplicates by SHA-256, and logs everything to `notes_log.xlsx`.
- **Zero-RAM Idle**: Unloads the Ollama model immediately after sorting finishes.

## Setup (Windows)

1. Install **Ollama** (from [ollama.com](https://ollama.com)) and pull a local model in a terminal (no Ollama account is needed — you can skip any sign-in prompt in the app):
   ```powershell
   ollama pull qwen3.5:4b    # Recommended for 16 GB+ RAM
   # or:
   ollama pull qwen2.5:1.5b  # Lightweight for 8 GB RAM / slower laptops
   ```
   *(Skip this step if you want **Rules-Only** mode with no AI.)*

2. Clone the repository:
   ```powershell
   git clone https://github.com/muni3427/Notes_Sorter.git
   cd Notes_Sorter
   ```

3. Run `setup.bat`:
   ```powershell
   .\setup.bat
   ```
   This will:
   - Install **Python** and **Node.js** (via `winget`) if missing.
   - Create `.venv` and install Python & Node.js dependencies.
   - Show your installed Ollama models, let you choose one (or Rules-Only), and update `backend/config.yaml`.
   - Create `sync_notes.bat` on your Desktop.

## Usage

Double-click `sync_notes.bat` on your Desktop, or run it from a Desktop terminal:
```powershell
.\sync_notes.bat
```
- **First run**: Scan the WhatsApp Web QR code once in the terminal.
- **Next runs**: No QR scan needed — it fetches new documents, sorts them into `Desktop\Notes_Vault\`, updates `notes_log.xlsx`, and stops the AI model.

## Changing Subjects Next Semester

Edit `backend/config.yaml` (`categories`, `courses`, `filename_rules`, and `title_rules`) — no code changes required.
