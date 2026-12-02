import ast
import json
import re
from core.file_manager import FileManager
from core.modes import DEFAULT_MODE, MODES, get_mode


class PromptBuilder:
    """Builds token-efficient, goal-driven prompts with outline/range extraction and chunking."""

    FORMAT_RULES = (
        "OUTPUT FORMAT (REQUIRED — wrap entire reply in ONE ```text block):\n"
        "1) To request more files/line ranges before editing:\n"
        "<<<NEED_FILES>>>\n"
        "relative/path.py:full\n"
        "big_file.py:100-220\n"
        "<<<END>>>\n\n"
        "2) Optional: include a concise implementation plan with sub-tasks:\n"
        "<<<PLAN>>>\n"
        "- [ ] Main task 1\n"
        "  - [ ] Sub-task 1a\n"
        "- [ ] Main task 2\n"
        "<<<END>>>\n\n"
        "3) To ask the user a clarifying question with clickable options:\n"
        "<<<ASK>>>\n"
        "Your question here?\n"
        "- Option A\n"
        "- Option B\n"
        "<<<END>>>\n\n"
        "4) To edit or write files (exact, case-sensitive matches):\n"
        '<<<EDIT path="relative/path.ext">>>\n'
        "<<<OLD>>>\n"
        "exact lines to replace\n"
        "<<<NEW>>>\n"
        "replacement lines\n"
        "<<<END>>>\n\n"
        '<<<WRITE path="relative/path.ext">>>\n'
        "full file content\n"
        "<<<END>>>\n\n"
        "5) Always end your reply with ONE status tag:\n"
        "<<<STATUS: NEED_MORE>>>   (if you asked questions or requested files)\n"
        "<<<STATUS: APPLIED_NEXT>>> (if edits were provided and more steps remain)\n"
        "<<<STATUS: DONE>>>        (if the goal is completely finished)"
    )

    MODE_NOTE_JSON = (
        "\n\nMODE NOTE (Copilot): This prompt is delivered as ordered JSON parts. "
        "Process the parts in order and wait for the final part before replying."
    )

    SIG_RE = re.compile(
        r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|interface|type|const\s+\w+\s*=\s*(?:async\s*)?\()"
    )

    def __init__(self, file_manager: FileManager) -> None:
        self._fm = file_manager

    def _extract_outline(self, rel_path: str, content: str) -> str:
        """Extracts structural outline (imports, classes, functions) to save 70-90% tokens."""
        if rel_path.endswith(".py"):
            try:
                tree = ast.parse(content)
                lines = self._fm._split_lines(content)
                collected = []
                for node in ast.walk(tree):
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        collected.append((node.lineno, f"L{node.lineno}: {lines[node.lineno - 1]}"))
                    elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        collected.append((node.lineno, f"L{node.lineno}: {lines[node.lineno - 1]}"))
                collected.sort(key=lambda x: x[0])
                out = [text for _, text in collected]
                if out:
                    return "\n".join(dict.fromkeys(out))
            except SyntaxError:
                pass

        out = [
            f"L{i}: {line.rstrip()}"
            for i, line in enumerate(self._fm._split_lines(content), 1)
            if self.SIG_RE.match(line)
        ]
        if out:
            return "\n".join(out)
        head = self._fm._split_lines(content)[:40]
        return "\n".join(f"L{i}: {l}" for i, l in enumerate(head, 1)) + "\n... (outline truncated)"

    @staticmethod
    def _split_on_lines(text: str, chunk_size: int) -> list[str]:
        """Split text on line boundaries, keeping section headers intact.

        A part never ends in the middle of a line. A ``=== FILE:`` / ``=== OUTLINE:``
        header is never left orphaned at the end of a part. As a last-resort guard a
        single line longer than ``chunk_size`` is hard-split.
        """
        chunk_size = max(1, chunk_size)
        chunks: list[str] = []
        current = ""
        pending_header = ""
        if text == "":
            line_items = []
        else:
            _raw = text.split("\n")
            line_items = [seg + "\n" for seg in _raw[:-1]]
            if _raw[-1] != "":
                line_items.append(_raw[-1])
        for line in line_items:
            # Move an orphaned header from the end of the previous chunk forward.
            if pending_header:
                line = pending_header + line
                pending_header = ""

            if current and len(current) + len(line) > chunk_size:
                if line.startswith(("=== FILE:", "=== OUTLINE:")):
                    pending_header = line
                    chunks.append(current)
                    current = ""
                    continue
                chunks.append(current)
                current = ""

            if not current and len(line) > chunk_size:
                # Single overlong line: hard-split so we always make progress.
                for i in range(0, len(line), chunk_size):
                    chunks.append(line[i:i + chunk_size])
                continue

            current += line

        if pending_header:
            current += pending_header
        if current:
            chunks.append(current)
        return chunks or [""]

    PROMPT_FORMATS = ("text", "json")

    @classmethod
    def normalize_prompt_format(cls, value) -> str:
        """Return a supported prompt format; anything unknown falls back to text."""
        if isinstance(value, str) and value.strip().lower() in cls.PROMPT_FORMATS:
            return value.strip().lower()
        return "text"

    def _read_spec(self, spec) -> dict:
        """Read one file spec. Read errors are kept in the result, not raised."""
        if not isinstance(spec, dict):
            return {"kind": "invalid_spec"}
        rel = spec.get("path")
        if not isinstance(rel, str) or not rel.strip():
            return {"kind": "missing_path"}
        spec_mode = spec.get("mode", "full")
        if not isinstance(spec_mode, str):
            spec_mode = "full"
        start = self._to_int(spec.get("start"))
        end = self._to_int(spec.get("end"))
        try:
            if spec_mode == "range" and (start or end):
                text, total = self._fm.read_text(rel, start, end)
                return {
                    "kind": "range", "path": rel, "text": text, "total": total,
                    "start": start or 1, "end": end or total,
                }
            if spec_mode == "outline":
                raw, total = self._fm.read_text(rel)
                return {"kind": "outline", "path": rel, "total": total, "text": self._extract_outline(rel, raw)}
            raw, _ = self._fm.read_text(rel)
            return {"kind": "full", "path": rel, "text": raw}
        except Exception as e:
            return {"kind": "error", "path": rel, "error": str(e)}

    @staticmethod
    def _to_int(value):
        if value in (None, ""):
            return None
        if isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _render_text_file(entry: dict) -> str:
        kind = entry["kind"]
        if kind == "invalid_spec":
            return "=== FILE: (invalid spec) ==="
        if kind == "missing_path":
            return "=== FILE: (missing path) ==="
        rel = entry["path"]
        if kind == "range":
            return f"=== FILE: {rel} (lines {entry['start']}-{entry['end']} of {entry['total']}) ===\n{entry['text']}"
        if kind == "outline":
            return f"=== OUTLINE: {rel} ({entry['total']} lines) ===\n{entry['text']}"
        if kind == "error":
            return f"=== FILE: {rel} (error: {entry['error']}) ==="
        return f"=== FILE: {rel} ===\n{entry['text']}"

    @staticmethod
    def _render_json_file(entry: dict) -> dict:
        kind = entry["kind"]
        if kind in ("invalid_spec", "missing_path"):
            return {"kind": kind}
        out = {"path": entry["path"]}
        if kind == "error":
            out["view"] = "error"
            out["error"] = entry["error"]
        elif kind == "range":
            out["view"] = "range"
            out["lines"] = f"{entry['start']}-{entry['end']} of {entry['total']}"
            out["content"] = entry["text"].splitlines()
        elif kind == "outline":
            out["view"] = "outline"
            out["total_lines"] = entry["total"]
            out["content"] = entry["text"].splitlines()
        else:
            out["view"] = "full"
            out["content"] = entry["text"].splitlines()
        return out

    def _tree_entries(self) -> tuple[list[str], int, bool]:
        tree_limit = getattr(self._fm, "TREE_LIMIT", 250)
        scanned_items = self._fm.scan_files(limit=tree_limit)
        entries = [f"{item['path']} ({item.get('lines', 0)} lines)" for item in scanned_items]
        return entries, tree_limit, len(scanned_items) >= tree_limit

    def build(
        self,
        task: str,
        file_specs: list[dict],
        include_tree: bool = True,
        chunk_size: int | None = None,
        goal_step: int = 1,
        answers: list[dict] | None = None,
        applied_log: list[str] | None = None,
        mode: str = DEFAULT_MODE,
        prompt_format: str = "text",
    ) -> dict:
        mode_key = (mode or "").strip().lower() if isinstance(mode, str) else ""
        if mode_key not in MODES:
            mode_key = DEFAULT_MODE
        cfg = get_mode(mode_key)
        prompt_format = self.normalize_prompt_format(prompt_format)

        if not isinstance(task, str):
            task = "" if task is None else str(task)
        if not isinstance(file_specs, list):
            file_specs = []
        if not isinstance(answers, list):
            answers = []
        else:
            answers = [a for a in answers if isinstance(a, dict)]
        if not isinstance(applied_log, list):
            applied_log = []
        else:
            applied_log = [str(item)[:200] for item in applied_log]
            if len(applied_log) > 20:
                applied_log = applied_log[-20:]

        if chunk_size is None:
            effective_chunk = cfg["chunk_chars"]
        else:
            effective_chunk = min(int(chunk_size), cfg["chunk_chars"], cfg["max_input_chars"])
        effective_chunk = max(1000, effective_chunk)

        goal_header = f"GOAL (Step {goal_step}):\n{task.strip()}"
        if applied_log:
            goal_header += "\n\nPREVIOUSLY APPLIED:\n" + "\n".join(f"- {item}" for item in applied_log)
        kept_answers = [a for a in answers if a.get("answer")]
        if kept_answers:
            ans_lines = [f"Q: {a.get('question', '')}\nA: {a.get('answer')}" for a in kept_answers]
            goal_header += "\n\nUSER ANSWERS:\n" + "\n".join(ans_lines)

        format_rules = self.FORMAT_RULES
        if cfg["output_format"] == "json_parts":
            format_rules += self.MODE_NOTE_JSON

        file_entries = [self._read_spec(spec) for spec in file_specs]
        tree_entries, tree_limit, tree_truncated = self._tree_entries() if include_tree else ([], 0, False)

        if prompt_format == "json":
            full_prompt = self._build_json_document(
                mode_key, goal_step, task, applied_log, kept_answers,
                include_tree, tree_entries, tree_limit, tree_truncated,
                file_entries, format_rules,
            )
        else:
            full_prompt = self._build_text_document(
                goal_header, format_rules, include_tree, tree_entries, tree_limit,
                tree_truncated, file_entries,
            )

        chunks = self._split_on_lines(full_prompt, effective_chunk)
        if len(chunks) > 1:
            # Reserve room so the prepended "[PART i/n ...]" header still fits
            # within the mode's chunk budget.
            chunks = self._split_on_lines(full_prompt, max(1, effective_chunk - 128))
        if len(chunks) == 1:
            parts = chunks
        else:
            total_parts = len(chunks)
            parts = [
                f"[PART {idx + 1}/{total_parts} — Wait for remaining parts before replying]\n\n{chunk}"
                if idx < total_parts - 1
                else f"[PART {idx + 1}/{total_parts} — All parts sent. Reply now]\n\n{chunk}"
                for idx, chunk in enumerate(chunks)
            ]

        json_parts = [
            {"mode": mode_key, "part": idx + 1, "total_parts": len(parts), "prompt": part}
            for idx, part in enumerate(parts)
        ]

        return {
            "full_prompt": full_prompt,
            "parts": parts,
            "json_parts": json_parts,
            "chars": len(full_prompt),
            "est_tokens": max(1, len(full_prompt) // 4),
            "mode": mode_key,
            "prompt_format": prompt_format,
            "max_input_chars": cfg["max_input_chars"],
            "output_format": cfg["output_format"],
            "over_limit": len(full_prompt) > cfg["max_input_chars"],
        }

    def _build_text_document(
        self, goal_header, format_rules, include_tree, tree_entries, tree_limit, tree_truncated, file_entries,
    ) -> str:
        sections: list[str] = []
        if include_tree:
            truncation_note = ""
            if tree_truncated:
                truncation_note = f"\n... (tree truncated to first {tree_limit} files; use scan with include_ignored if needed)"
            sections.append(
                "TREE (with exact line counts):\n" +
                "\n".join(tree_entries) +
                truncation_note +
                "\n\nINSTRUCTION NOTICE: Be token-efficient. Do NOT request full files unless absolutely necessary. Inspect the line counts above and request specific line ranges (e.g., core/prompt_builder.py:50-150) using <<<NEED_FILES>>> when examining or editing large files."
            )
        for entry in file_entries:
            sections.append(self._render_text_file(entry))
        sections.append(f"{goal_header}\n\n{format_rules}")
        return "\n\n".join(sections)

    def _build_json_document(
        self, mode_key, goal_step, task, applied_log, answers, include_tree,
        tree_entries, tree_limit, tree_truncated, file_entries, format_rules,
    ) -> str:
        doc: dict = {
            "format": "chatbridge-prompt",
            "version": 1,
            "mode": mode_key,
            "goal": {
                "step": goal_step,
                "task": task.strip(),
                "previously_applied": list(applied_log),
                "user_answers": [
                    {"question": a.get("question", ""), "answer": a.get("answer")} for a in answers
                ],
            },
        }
        if include_tree:
            truncated_note = ""
            if tree_truncated:
                truncated_note = f" Tree truncated to first {tree_limit} files."
            doc["project_tree"] = {
                "entries": tree_entries,
                "note": (
                    "Be token-efficient. Do NOT request full files unless absolutely necessary. "
                    "Inspect the line counts above and request specific line ranges using NEED_FILES."
                    + truncated_note
                ),
            }
        doc["files"] = [self._render_json_file(entry) for entry in file_entries]
        doc["reply_rules"] = format_rules
        return json.dumps(doc, ensure_ascii=False, indent=2)
