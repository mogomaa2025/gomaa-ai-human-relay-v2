import os
import stat

import pytest


def test_write_keeps_existing_file_permissions(fm, project):
    script = project / "run.sh"
    script.write_text("echo hi\n", encoding="utf-8")
    os.chmod(script, 0o755)

    backups = []
    fm.write_with_backup("run.sh", "echo bye\n", backups)

    assert script.read_text(encoding="utf-8") == "echo bye\n"
    assert stat.S_IMODE(script.stat().st_mode) == 0o755


def test_new_file_gets_normal_permissions(fm, project):
    backups = []
    fm.write_with_backup("brand_new.txt", "hello\n", backups)

    assert (project / "brand_new.txt").read_text(encoding="utf-8") == "hello\n"
    assert stat.S_IMODE((project / "brand_new.txt").stat().st_mode) == 0o644


import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_json_prompt_is_a_json_document(pb):
    result = pb.build(
        "Add a helper",
        [{"path": "a.py", "mode": "full"}],
        include_tree=True,
        goal_step=3,
        answers=[{"question": "Which file?", "answer": "a.py"}],
        applied_log=["Step 2: updated b.py"],
        mode="gemini",
        prompt_format="json",
    )
    assert result["prompt_format"] == "json"
    doc = json.loads(result["full_prompt"])
    assert doc["format"] == "chatbridge-prompt"
    assert doc["mode"] == "gemini"
    assert doc["goal"] == {
        "step": 3,
        "task": "Add a helper",
        "previously_applied": ["Step 2: updated b.py"],
        "user_answers": [{"question": "Which file?", "answer": "a.py"}],
    }
    assert any("a.py" in entry for entry in doc["project_tree"]["entries"])
    file_entry = doc["files"][0]
    assert file_entry["path"] == "a.py"
    assert file_entry["view"] == "full"
    assert "def alpha():" in file_entry["content"]
    assert "OUTPUT FORMAT (REQUIRED" in doc["reply_rules"]
    assert "<<<EDIT" in doc["reply_rules"]


def test_json_prompt_reports_file_errors_inside_document(pb):
    result = pb.build("task", [{"path": "nope.py"}, None], include_tree=False, prompt_format="json")
    doc = json.loads(result["full_prompt"])
    assert "project_tree" not in doc
    assert doc["files"][0]["view"] == "error"
    assert "nope.py" in doc["files"][0]["error"]
    assert doc["files"][1] == {"kind": "invalid_spec"}


def test_json_prompt_range_and_outline_views(pb):
    result = pb.build(
        "task",
        [
            {"path": "big.py", "mode": "range", "start": 5, "end": 6},
            {"path": "a.py", "mode": "outline"},
        ],
        include_tree=False,
        prompt_format="json",
    )
    doc = json.loads(result["full_prompt"])
    assert doc["files"][0]["view"] == "range"
    assert doc["files"][0]["lines"] == "5-6 of 2000"
    assert doc["files"][0]["content"] == ["5: line_4 = 4", "6: line_5 = 5"]
    assert doc["files"][1]["view"] == "outline"
    assert doc["files"][1]["total_lines"] > 0


def test_default_prompt_format_is_text(pb):
    result = pb.build("task", [], include_tree=False)
    assert result["prompt_format"] == "text"
    assert not result["full_prompt"].startswith("{")
    assert result["full_prompt"].startswith("GOAL (Step 1):")


def test_unknown_prompt_format_falls_back_to_text(pb):
    result = pb.build("task", [], include_tree=False, prompt_format="yaml")
    assert result["prompt_format"] == "text"
    assert result["full_prompt"].startswith("GOAL (Step 1):")


def test_json_prompt_parts_rebuild_the_document(pb):
    result = pb.build("task " * 50, [{"path": "big.py", "mode": "full"}], include_tree=False,
                      chunk_size=1000, mode="copilot", prompt_format="json")
    assert len(result["parts"]) > 1
    bodies = []
    for part in result["parts"]:
        match = re.match(r"\[PART [^\n]*?\]\n\n", part)
        assert match, part[:80]
        bodies.append(part[match.end():])
    assert "".join(bodies) == result["full_prompt"]
    json.loads(result["full_prompt"])


def test_build_prompt_endpoint_accepts_json_format(client):
    res = client.post(
        "/api/build_prompt",
        json={"task": "Rename alpha", "files": [{"path": "a.py", "mode": "full"}], "include_tree": False,
              "mode": "chatgpt", "prompt_format": "json"},
    )
    assert res.status_code == 200
    body = res.get_json()
    assert body["prompt_format"] == "json"
    assert body["parts"] == [body["full_prompt"]]
    doc = json.loads(body["full_prompt"])
    assert doc["goal"]["task"] == "Rename alpha"


def test_build_prompt_endpoint_defaults_to_text(client):
    res = client.post("/api/build_prompt", json={"task": "hello", "include_tree": False})
    assert res.status_code == 200
    body = res.get_json()
    assert body["prompt_format"] == "text"
    assert body["full_prompt"].startswith("GOAL (Step 1):")


def test_frontend_element_ids_exist_in_template():
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r'getElementById\("([^"]+)"\)', js))
    missing = sorted(i for i in used if f'id="{i}"' not in html)
    assert missing == []


def test_settings_modal_has_prompt_format_control():
    html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    assert 'id="promptFormat"' in html
    assert "chatbridge.promptFormat" in js
