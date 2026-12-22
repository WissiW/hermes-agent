"""Tests for surfacing the current run's latest non-empty heartbeat note on Kanban cards."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


def _load_plugin_router():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_hb_test", plugin_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def client(kanban_home):
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return TestClient(app)


def _board_task(client: TestClient, task_id: str) -> dict:
    resp = client.get("/api/plugins/kanban/board")
    assert resp.status_code == 200
    for col in resp.json()["columns"]:
        for task in col["tasks"]:
            if task["id"] == task_id:
                return task
    raise AssertionError(f"task {task_id} not found on board")


def _insert_hb(conn, task_id: str, run_id: int, payload: str | None, ts: int) -> None:
    conn.execute(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
        "VALUES (?, ?, 'heartbeat', ?, ?)",
        (task_id, run_id, payload, ts),
    )
    conn.commit()


def test_latest_heartbeat_note_survives_bare_and_malformed_pulses(client, kanban_home):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="Build release", assignee="default")
        claimed = kb.claim_task(conn, tid, claimer="w1")
        assert claimed is not None and claimed.id == tid
        run_id = claimed.current_run_id
        assert run_id is not None

        _insert_hb(conn, tid, run_id, json.dumps({"note": "10/35 · Parser"}), 1000)
        _insert_hb(conn, tid, run_id, json.dumps({"note": "  24/35\n\tRunning   tests  "}), 1050)
        # Subsequent bare/empty/malformed liveness pulses must keep the milestone note.
        _insert_hb(conn, tid, run_id, None, 1100)
        _insert_hb(conn, tid, run_id, json.dumps({"note": "   "}), 1120)
        _insert_hb(conn, tid, run_id, "{not valid json", 1140)
        _insert_hb(conn, tid, run_id, json.dumps({"other": 1}), 1160)
    finally:
        conn.close()

    card = _board_task(client, tid)
    assert card["current_run_heartbeat_note"] == "24/35 Running tests"
    assert card["current_run_heartbeat_note_at"] == 1050

    detail = client.get(f"/api/plugins/kanban/tasks/{tid}").json()["task"]
    assert detail["current_run_heartbeat_note"] == "24/35 Running tests"
    assert detail["current_run_heartbeat_note_at"] == 1050


def test_retry_run_discards_previous_run_heartbeat_note(client, kanban_home):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="Retry check", assignee="default")
        first = kb.claim_task(conn, tid, claimer="w1")
        assert first is not None and first.current_run_id is not None
        _insert_hb(conn, tid, first.current_run_id, json.dumps({"note": "Old run step"}), 2000)

        kb.block_task(conn, tid, reason="transient")
        kb.unblock_task(conn, tid)
        second = kb.claim_task(conn, tid, claimer="w2")
        assert second is not None and second.current_run_id is not None
        assert second.current_run_id != first.current_run_id
    finally:
        conn.close()

    card = _board_task(client, tid)
    assert card["current_run_heartbeat_note"] is None
    assert card["current_run_heartbeat_note_at"] is None


def test_completed_task_clears_heartbeat_note_and_board_truncates_long_notes(client, kanban_home):
    long_note = "x" * 240
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="Long note", assignee="default")
        claimed = kb.claim_task(conn, tid, claimer="w1")
        assert claimed is not None and claimed.current_run_id is not None
        _insert_hb(conn, tid, claimed.current_run_id, json.dumps({"note": long_note}), 3000)
    finally:
        conn.close()

    card = _board_task(client, tid)
    assert card["current_run_heartbeat_note"] == long_note[:160]
    detail = client.get(f"/api/plugins/kanban/tasks/{tid}").json()["task"]
    assert detail["current_run_heartbeat_note"] == long_note

    conn = kbc.connect()
    try:
        kb.complete_task(conn, tid, summary="done")
    finally:
        conn.close()

    done_card = _board_task(client, tid)
    assert done_card["current_run_heartbeat_note"] is None
    assert done_card["current_run_heartbeat_note_at"] is None
