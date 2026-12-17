from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import ollama
from pydantic import BaseModel, Field

NON_SUBJECT_CATEGORIES = {
    "Circulars_Notices",
    "Hackathons_Events",
    "Exam_Schedules",
    "Needs_Review",
}


class LLMClassOutput(BaseModel):
    category: str
    doc_type: str
    clean_topic: str = Field(description="2-4 words in snake_case")
    summary: str = Field(description="One sentence summary of the document")
    confidence: float = Field(ge=0.0, le=1.0)


class ClassResult(BaseModel):
    category: str
    model_category: str = ""
    doc_type: str
    clean_topic: str
    summary: str
    confidence: float
    source: str = "llm"  # "rule", "hybrid", or "llm"
    reason: str = ""


def sanitize_topic(s: str) -> str:
    """Normalize a topic string to lowercase snake_case, capped at 40 chars."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", (s or "").lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    cleaned = cleaned[:40].rstrip("_")
    return cleaned or "untitled"


def unload_model(model: str) -> None:
    """Tell Ollama to immediately unload the model from RAM/VRAM."""
    try:
        ollama.chat(model=model, messages=[], keep_alive=0)
    except Exception:
        pass


def _find_ollama_executable() -> str | None:
    exe = shutil.which("ollama")
    if exe:
        return exe
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidate = Path(local_app) / "Programs" / "Ollama" / "ollama.exe"
            if candidate.exists():
                return str(candidate)
    return None


def _start_ollama_server(timeout_s: float = 10.0) -> bool:
    exe = _find_ollama_executable()
    if not exe:
        return False

    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )

    try:
        subprocess.Popen([exe, "serve"], **kwargs)
    except OSError:
        return False

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.5)
        try:
            ollama.list()
            return True
        except Exception:
            continue
    return False


def check_ollama_ready(model: str) -> tuple[bool, str]:
    """Verify Ollama is reachable (starting it if needed) and the configured model is installed."""
    try:
        listing = ollama.list()
    except Exception as first_exc:
        print("[INFO] Ollama is not running. Starting Ollama in the background...")
        if _start_ollama_server():
            try:
                listing = ollama.list()
            except Exception as exc:
                return False, f"Ollama is not reachable ({exc})."
        else:
            return False, f"Ollama is not reachable ({first_exc})."

    raw_models = getattr(listing, "models", None)
    if raw_models is None and isinstance(listing, dict):
        raw_models = listing.get("models", [])
    names: set[str] = set()
    for item in raw_models or []:
        name = getattr(item, "model", None) or (item.get("model") if isinstance(item, dict) else None) or (item.get("name") if isinstance(item, dict) else None)
        if name:
            names.add(str(name).strip().lower())

    target = model.strip().lower()
    if target in names or (":" not in target and f"{target}:latest" in names):
        return True, ""
    if any(n.split(":", 1)[0] == target for n in names if ":" not in target):
        return True, ""

    return False, f"Ollama model '{model}' is not installed locally."


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    """Compile a case-insensitive word-boundary pattern allowing spaces/hyphens/underscores."""
    tokens = [re.escape(tok) for tok in re.split(r"[\s_-]+", phrase.strip()) if tok]
    if not tokens:
        return re.compile(r"(?!)")
    body = r"[\s_-]+".join(tokens)
    return re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", re.IGNORECASE)


def _code_pattern(code: str) -> re.Pattern[str]:
    """Compile a case-insensitive course code pattern with alphanumeric boundaries."""
    return re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(code.strip())}(?![A-Za-z0-9])",
        re.IGNORECASE,
    )


def _match_courses(
    courses: dict[str, str],
    original_name: str,
    source_chat: str,
    text_250: str,
) -> tuple[str, str] | None:
    """Check course codes against filename, source chat, and first 250 chars; skip if 2+ subjects match."""
    targets = [
        ("filename", original_name),
        ("chat", source_chat),
        ("text", text_250),
    ]
    matches_by_cat: dict[str, str] = {}
    for target_label, target_text in targets:
        if not target_text:
            continue
        for code, category in courses.items():
            if _code_pattern(code).search(target_text):
                matches_by_cat.setdefault(category, f"course:{code} in {target_label}")

    if len(matches_by_cat) == 1:
        cat, reason = next(iter(matches_by_cat.items()))
        return cat, reason
    return None


def _score_name_and_title(
    cfg: Any,
    original_name: str,
    text_400: str,
) -> tuple[dict[str, float], dict[str, list[str]]]:
    """Score each category from filename_rules (on filename) and title_rules (on first 400 chars)."""
    scores: dict[str, float] = {}
    matched_hits: dict[str, list[str]] = {}

    for category, phrases in cfg.filename_rules.items():
        for phrase in phrases:
            if _phrase_pattern(phrase).search(original_name):
                scores[category] = min(1.0, scores.get(category, 0.0) + 0.65)
                matched_hits.setdefault(category, []).append(f"fn:{phrase}")

    for category, phrases in cfg.title_rules.items():
        for phrase in phrases:
            if _phrase_pattern(phrase).search(text_400):
                scores[category] = min(1.0, scores.get(category, 0.0) + 0.45)
                matched_hits.setdefault(category, []).append(f"title:{phrase}")

    return scores, matched_hits


def _has_subject_evidence(cfg: Any, category: str, original_name: str, text_1500: str) -> bool:
    """Verify at least one filename_rule or title_rule phrase for category appears in filename or first 1500 chars."""
    phrases = list(cfg.filename_rules.get(category, [])) + list(cfg.title_rules.get(category, []))
    for phrase in phrases:
        pat = _phrase_pattern(phrase)
        if pat.search(original_name) or pat.search(text_1500):
            return True
    return False


def _build_system_prompt(categories: list[str]) -> str:
    categories_str = ", ".join(categories)
    return f"""You are an academic and student document classifier.
Pick EXACTLY ONE category from this list: {categories_str}.

Important guidelines:
- The original filename and source chat name are strong hints.
- Lab manuals belong to their subject category (e.g. a DBMS lab manual goes to DBMS, a DSA lab manual goes to Data_Structures).
- If you are unsure or the document does not clearly belong to one category, answer Needs_Review.

Respond in JSON matching the required schema:
- category: exact string from the valid categories list
- doc_type: short document type label (e.g. Lecture_Notes, Lab_Manual, Event_Brochure, Exam_Circular, Assignment)
- clean_topic: 2-4 descriptive words in snake_case
- summary: concise one-sentence summary of the document
- confidence: float between 0.0 and 1.0

Few-shot examples:

Example 1 (Lecture Note):
Original filename: Unit3_Trees_and_Graphs.pdf
Source chat: CS-2026 Batch
Snippet: Binary Search Trees AVL Rotations Time Complexity O(log n) BFS DFS traversal algorithms...
Output:
{{"category": "Data_Structures", "doc_type": "Lecture_Notes", "clean_topic": "trees_and_graphs", "summary": "Lecture notes covering binary search trees, AVL rotations, and graph traversal algorithms.", "confidence": 0.95}}

Example 2 (Hackathon Brochure):
Original filename: HackVerse_2026_Brochure.pdf
Source chat: Coding Club
Snippet: 24-Hour National Level Hackathon HackVerse 2026 Prize Pool 1,00,000 INR Register before 15th December...
Output:
{{"category": "Hackathons_Events", "doc_type": "Event_Brochure", "clean_topic": "hackverse_2026_brochure", "summary": "Brochure with registration details and prize pool for the HackVerse 2026 24-hour hackathon.", "confidence": 0.94}}

Example 3 (Exam Circular):
Original filename: CIE2_TimeTable_Dec2026.pdf
Source chat: Official Notices
Snippet: Office of the Controller of Examinations Circular Internal Assessment II Schedule 18-12-2026 to 22-12-2026...
Output:
{{"category": "Exam_Schedules", "doc_type": "Exam_Circular", "clean_topic": "cie2_exam_timetable", "summary": "Official examination circular detailing the schedule for Internal Assessment II.", "confidence": 0.93}}
"""


def classify_document(
    cfg: Any,
    original_name: str,
    source_chat: str,
    snippet: str,
) -> ClassResult:
    """Classify using exact course codes first, then combined Name/Title + AI scoring."""
    stem_topic = sanitize_topic(Path(original_name).stem)
    text_1500 = (snippet or "")[:1500]
    text_250 = text_1500[:250]
    text_400 = text_1500[:400]

    # 1. Fast path: exact course code match (skip AI; skip if 2+ subjects appear, e.g. timetables)
    course_match = _match_courses(cfg.courses, original_name, source_chat, text_250)
    if course_match:
        cat, reason = course_match
        if cat not in cfg.categories:
            cat = "Needs_Review"
        return ClassResult(
            category=cat,
            model_category="",
            doc_type="Course_Matched",
            clean_topic=stem_topic,
            summary=snippet[:180].strip() or f"Matched by {reason}.",
            confidence=1.0,
            source="rule",
            reason=reason,
        )

    # 2. Score filename + title rules
    rule_scores, rule_hits = _score_name_and_title(cfg, original_name, text_400)
    best_rule_cat = ""
    best_rule_score = 0.0
    if rule_scores:
        best_rule_cat, best_rule_score = max(rule_scores.items(), key=lambda kv: kv[1])

    # 3. Short snippet check before calling LLM
    if len((snippet or "").strip()) < cfg.min_text_chars:
        if best_rule_cat and best_rule_score >= 0.65 and best_rule_cat in cfg.categories:
            hits = ",".join(rule_hits.get(best_rule_cat, []))
            return ClassResult(
                category=best_rule_cat,
                model_category="",
                doc_type="Scanned_Document",
                clean_topic=stem_topic,
                summary=f"Scanned document matched by filename ({hits}).",
                confidence=best_rule_score,
                source="rule",
                reason=f"scanned_with_rule:{hits}",
            )
        return ClassResult(
            category="Needs_Review",
            model_category="",
            doc_type="Scanned_Document",
            clean_topic=stem_topic,
            summary="Insufficient extractable text; likely a scanned or image-based document.",
            confidence=0.0,
            source="rule",
            reason="scanned_document",
        )

    # 4. Rules-only mode (use_ai: false)
    if not getattr(cfg, "use_ai", True):
        if best_rule_cat and best_rule_score >= 0.65 and best_rule_cat in cfg.categories:
            hits = ",".join(rule_hits.get(best_rule_cat, []))
            return ClassResult(
                category=best_rule_cat,
                model_category="",
                doc_type="Rule_Matched",
                clean_topic=stem_topic,
                summary=snippet[:180].strip() or f"Matched by rule ({hits}).",
                confidence=best_rule_score,
                source="rule",
                reason=f"rules_only:{hits}",
            )
        return ClassResult(
            category="Needs_Review",
            model_category="",
            doc_type="Unmatched_Rule",
            clean_topic=stem_topic,
            summary=snippet[:180].strip() or "No matching course code or filename/title rule (AI disabled).",
            confidence=0.0,
            source="rule",
            reason="rules_only:no_match->Needs_Review",
        )

    # 5. Call AI model
    system_prompt = _build_system_prompt(cfg.categories)
    user_prompt = (
        f"Original filename: {original_name}\n"
        f"Source chat: {source_chat}\n"
        f"Snippet:\n{snippet}"
    )

    try:
        response = ollama.chat(
            model=cfg.model,
            think=False,
            options={"temperature": 0},
            format=LLMClassOutput.model_json_schema(),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        content = response["message"]["content"]
        llm_res = LLMClassOutput.model_validate_json(content)
    except Exception:
        return ClassResult(
            category="Needs_Review",
            model_category="",
            doc_type="Classification_Error",
            clean_topic=stem_topic,
            summary="Automatic classification failed due to a model or parsing error.",
            confidence=0.0,
            source="llm",
            reason="classification_error",
        )

    model_cat = llm_res.category
    ai_conf = llm_res.confidence

    if model_cat not in cfg.categories:
        return ClassResult(
            category="Needs_Review",
            model_category=model_cat,
            doc_type=llm_res.doc_type,
            clean_topic=sanitize_topic(llm_res.clean_topic),
            summary=llm_res.summary,
            confidence=ai_conf,
            source="llm",
            reason=f"invalid_model_cat:{model_cat}->Needs_Review",
        )

    # 5. Combined scoring between Name/Title rules and AI
    rule_score_for_ai = rule_scores.get(model_cat, 0.0)
    conflicting_cat = next(
        (
            cat
            for cat, score in sorted(rule_scores.items(), key=lambda kv: kv[1], reverse=True)
            if cat != model_cat and score >= 0.65
        ),
        None,
    )
    if conflicting_cat and ai_conf >= 0.6 and (rule_scores[conflicting_cat] >= rule_score_for_ai):
        combined_conf = min(ai_conf, 0.5)
        source = "hybrid"
        hits = ",".join(rule_hits.get(conflicting_cat, []))
        reason = f"disagreement(rule:{conflicting_cat}[{hits}] vs llm:{model_cat})->Needs_Review"
        final_cat = "Needs_Review"
    elif rule_score_for_ai > 0:
        combined_conf = min(1.0, round(0.4 * rule_score_for_ai + 0.6 * ai_conf + 0.15, 2))
        source = "hybrid"
        hits = ",".join(rule_hits.get(model_cat, []))
        reason = f"combined({hits}+llm:{ai_conf:.2f})={combined_conf:.2f}"
        final_cat = model_cat
    else:
        combined_conf = ai_conf
        source = "llm"
        final_cat = model_cat
        reason = f"llm:{model_cat}({ai_conf:.2f})"

    # Evidence check for subject categories when no rule agreed
    if (
        final_cat not in NON_SUBJECT_CATEGORIES
        and rule_score_for_ai == 0.0
        and not _has_subject_evidence(cfg, final_cat, original_name, text_1500)
    ):
        final_cat = "Needs_Review"
        reason = f"no_subject_evidence:{model_cat}->Needs_Review"
    elif combined_conf < cfg.confidence_threshold and final_cat != "Needs_Review":
        final_cat = "Needs_Review"
        reason = f"low_conf({combined_conf:.2f})->Needs_Review"

    return ClassResult(
        category=final_cat,
        model_category=model_cat,
        doc_type=llm_res.doc_type,
        clean_topic=sanitize_topic(llm_res.clean_topic),
        summary=llm_res.summary,
        confidence=combined_conf,
        source=source,
        reason=reason,
    )
