import asyncio
import subprocess
import threading
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

from hermes_cli import web_git, web_server
from hermes_cli.web_routers import git as git_router
from tests.waiting import async_wait_until, wait_until

pytest.importorskip("starlette.testclient")
from starlette.testclient import TestClient


@pytest.fixture(autouse=True)
def _reset_status_state():
    git_router._reset_git_status_state()
    try:
        yield
    finally:
        wait_until(lambda: git_router._status_active_workers == 0, timeout=3.0)
        git_router._reset_git_status_state()


@pytest.fixture
def client():
    previous = getattr(web_server.app.state, "auth_required", None)
    web_server.app.state.auth_required = False
    test_client = TestClient(web_server.app)
    test_client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    try:
        yield test_client
    finally:
        if previous is None:
            try:
                delattr(web_server.app.state, "auth_required")
            except AttributeError:
                pass
        else:
            web_server.app.state.auth_required = previous


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    return root


def test_repo_status_shares_single_deadline_and_raises_timeout(tmp_path, monkeypatch):
    # Mutations keep the 30s default timeout; only status uses the shorter shared deadline.
    assert web_git._GIT_TIMEOUT == 30
    assert web_git._GIT_STATUS_TIMEOUT <= 10.0

    # Status path uses bounded_probe_run: None -> GitStatusTimeout, spawn OSError -> None.
    monkeypatch.setattr(web_git, "workspace_git", lambda _cwd: ("git", {}))
    monkeypatch.setattr(web_git, "bounded_probe_run", lambda *_a, **_k: None)
    with pytest.raises(web_git.GitStatusTimeout):
        web_git.repo_status(str(tmp_path), timeout=0.5)

    def _spawn_fail(*_a, **_k):
        raise FileNotFoundError("no git")

    monkeypatch.setattr(web_git, "bounded_probe_run", _spawn_fail)
    assert web_git.repo_status(str(tmp_path), timeout=0.5) is None

    # Non-status read path keeps returning None on subprocess.TimeoutExpired.
    def _boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout", 1))

    monkeypatch.setattr(web_git, "_git_argv0_unusable", lambda *_a, **_k: False)
    monkeypatch.setattr(web_git.subprocess, "run", _boom)
    assert web_git._run(["git", "status"], str(tmp_path), 1, {}) is None

    # Slow workspace_git discovery returning None after elapsed budget raises GitStatusTimeout instead of None.
    disc_clock = [50.0]
    monkeypatch.setattr(web_git.time, "monotonic", lambda: disc_clock[0])

    def _slow_discovery(_cwd):
        disc_clock[0] += 2.0
        return None

    monkeypatch.setattr(web_git, "workspace_git", _slow_discovery)
    with pytest.raises(web_git.GitStatusTimeout):
        web_git.repo_status(str(tmp_path), timeout=5.0)

    # Shrinking shared deadline propagates across status, diff (--numstat), and defaultBranch (rev-parse).
    clock_now = [100.0]
    monkeypatch.setattr(web_git.time, "monotonic", lambda: clock_now[0])
    monkeypatch.setattr(web_git, "workspace_git", lambda _cwd: ("git", {}))
    seen: list[tuple[str, float, bool]] = []

    def _recording_git_in(_c, args, timeout, *_a, raise_on_timeout=False, **_k):
        seen.append((args[0], round(timeout, 2), raise_on_timeout))
        clock_now[0] += 1.0
        if args[0] == "status":
            return 0, "# branch.head main\0", ""
        if args[0] == "rev-parse":
            return 0, "origin/main\n", ""
        return 0, "", ""

    monkeypatch.setattr(web_git, "_git_in", _recording_git_in)
    res = web_git.repo_status(str(tmp_path), timeout=5.0)
    assert res is not None and res["defaultBranch"] == "main"
    assert seen == [("status", 5.0, True), ("diff", 4.0, True), ("rev-parse", 3.0, True)]

    # Shared deadline also aborts slow untracked file scans before scanning all files.
    clock_now[0] = 200.0
    monkeypatch.setattr(
        web_git,
        "_git_in",
        lambda _c, args, *_a, **_k: (0, "# branch.head main\0? a.txt\0? b.txt\0", "")
        if args[0] == "status"
        else (0, "", ""),
    )
    scanned: list[str] = []

    def _slow_untracked(_cwd, rel):
        scanned.append(rel)
        clock_now[0] += 2.0
        return 1

    monkeypatch.setattr(web_git, "_untracked_insertions", _slow_untracked)
    with pytest.raises(web_git.GitStatusTimeout):
        web_git.repo_status(str(tmp_path), timeout=1.0)
    assert scanned == ["a.txt"]


def test_git_status_route_no_deadlock_when_future_completes_synchronously(repo, monkeypatch):
    payload = {"branch": "main", "defaultBranch": "main", "detached": False, "ahead": 0, "behind": 0,
               "staged": 0, "unstaged": 0, "untracked": 0, "conflicted": 0, "changed": 0, "added": 0,
               "removed": 0, "files": []}

    class _InstantExecutor:
        def submit(self, _fn, *_args):
            fut: Future = Future()
            fut.set_result(payload)
            return fut

    monkeypatch.setattr(git_router, "_get_status_executor", lambda: _InstantExecutor())
    result = asyncio.run(git_router.git_status_route(str(repo)))
    assert result == payload
    assert git_router._status_active_workers == 0
    assert not git_router._status_lock.locked()


def test_git_status_route_coalesces_concurrent_same_path_and_isolates_waiter_cancel(repo, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def _slow_status(_cwd):
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5)
        return {"branch": "main", "defaultBranch": "main", "detached": False, "ahead": 0, "behind": 0,
                "staged": 0, "unstaged": 0, "untracked": 0, "conflicted": 0, "changed": 0, "added": 0,
                "removed": 0, "files": []}

    monkeypatch.setattr(web_git, "repo_status", _slow_status)

    async def _run():
        tasks = [
            asyncio.create_task(git_router.git_status_route(str(repo) if i % 2 == 0 else f"{repo}/"))
            for i in range(6)
        ]
        await asyncio.sleep(0)
        await async_wait_until(started.is_set, timeout=5.0)
        # Cancel one waiter (simulating a client disconnect); sibling waiters and the worker stay healthy.
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert git_router._status_active_workers == 1
        release.set()
        return await asyncio.gather(*tasks[1:])

    try:
        results = asyncio.run(_run())
        assert len(results) == 5
        assert all(r is not None and r["branch"] == "main" for r in results)
        assert calls == 1
    finally:
        release.set()
        wait_until(lambda: git_router._status_active_workers == 0, timeout=3.0)


def test_git_status_route_exponential_cooldown_bounds_and_recovery(client, repo, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(git_router, "_status_now", lambda: now[0])
    calls = 0
    mode = ["timeout"]
    status_row = {"branch": "main", "defaultBranch": "main", "detached": False, "ahead": 0, "behind": 0,
                  "staged": 0, "unstaged": 0, "untracked": 0, "conflicted": 0, "changed": 0, "added": 0,
                  "removed": 0, "files": []}

    def _fake_status(_cwd):
        nonlocal calls
        calls += 1
        if mode[0] == "timeout":
            raise web_git.GitStatusTimeout("hung sshfs")
        return dict(status_row)

    monkeypatch.setattr(web_git, "repo_status", _fake_status)

    # Invalid paths fail fast with HTTP 400.
    for bad in ("", "   ", "bad\0path"):
        assert client.get("/api/git/status", params={"path": bad}).status_code == 400

    # First timeout returns HTTP 200 null and starts 15s cooldown (no silent stale data).
    r1 = client.get("/api/git/status", params={"path": str(repo)})
    assert r1.status_code == 200 and r1.json() is None
    assert calls == 1

    # Poll inside cooldown returns null immediately without invoking git again.
    now[0] += 5.0
    assert client.get("/api/git/status", params={"path": str(repo)}).json() is None
    assert calls == 1

    # After 15s, a second timeout doubles cooldown to 30s; high streak saturates at 120s without OverflowError.
    now[0] += 11.0
    assert client.get("/api/git/status", params={"path": str(repo)}).json() is None
    assert calls == 2
    now[0] += 20.0
    assert client.get("/api/git/status", params={"path": str(repo)}).json() is None
    assert calls == 2

    key = git_router._status_key(str(repo))
    git_router._status_cooldown[key] = (now[0] - 1.0, 2000)
    assert client.get("/api/git/status", params={"path": str(repo)}).json() is None
    assert calls == 3
    assert git_router._status_cooldown[key][0] == pytest.approx(now[0] + git_router.GIT_STATUS_COOLDOWN_MAX_S)

    # Once cooldown expires and the repo recovers, status returns fresh data and clears cooldown.
    now[0] += git_router.GIT_STATUS_COOLDOWN_MAX_S + 1.0
    mode[0] = "ok"
    ok = client.get("/api/git/status", params={"path": str(repo)})
    assert ok.status_code == 200 and ok.json()["branch"] == "main"
    assert calls == 4
    assert key not in git_router._status_cooldown

    # Cooldown LRU map stays bounded at GIT_STATUS_COOLDOWN_MAX_ENTRIES.
    for i in range(git_router.GIT_STATUS_COOLDOWN_MAX_ENTRIES + 20):
        fl = git_router._StatusFlight(key=f"/fake/repo-{i}", future=object(), deadline=0.0)
        git_router._record_timeout_locked(fl, now[0])
    assert len(git_router._status_cooldown) == git_router.GIT_STATUS_COOLDOWN_MAX_ENTRIES


def test_git_status_dedicated_executor_caps_workers_and_never_starves_other_routes(client, tmp_path, monkeypatch):
    monkeypatch.setattr(git_router, "GIT_STATUS_ROUTE_TIMEOUT_S", 0.2)
    release = threading.Event()
    entered = threading.Barrier(git_router.GIT_STATUS_MAX_CONCURRENT + 1, timeout=5)
    active_paths: list[str] = []
    lock = threading.Lock()

    def _wedged_status(cwd):
        with lock:
            active_paths.append(cwd)
        try:
            entered.wait()
        except threading.BrokenBarrierError:
            pass
        release.wait(timeout=5)

    dirs = []
    for i in range(git_router.GIT_STATUS_MAX_CONCURRENT + 2):
        d = tmp_path / f"slow-{i}"
        d.mkdir()
        dirs.append(d)

    monkeypatch.setattr(web_git, "repo_status", _wedged_status)
    monkeypatch.setattr(web_git, "worktree_list", lambda _cwd: [])
    try:
        with ThreadPoolExecutor(max_workers=git_router.GIT_STATUS_MAX_CONCURRENT) as pool:
            futs = [
                pool.submit(client.get, "/api/git/status", params={"path": str(dirs[i])})
                for i in range(git_router.GIT_STATUS_MAX_CONCURRENT)
            ]
            # Wait deterministically until all MAX_CONCURRENT workers are inside _wedged_status.
            entered.wait()
            for f in futs:
                assert f.result(timeout=5).status_code == 200

        # Workers are still blocked in the dedicated executor, so a 5th distinct path fails fast without queuing,
        # and an unrelated default-executor route (/api/git/worktrees) still responds immediately.
        assert len(active_paths) == git_router.GIT_STATUS_MAX_CONCURRENT
        extra = client.get("/api/git/status", params={"path": str(dirs[-1])})
        assert extra.status_code == 200 and extra.json() is None
        assert len(active_paths) == git_router.GIT_STATUS_MAX_CONCURRENT

        other = client.get("/api/git/worktrees", params={"path": str(dirs[0])})
        assert other.status_code == 200 and other.json() == {"worktrees": []}
    finally:
        release.set()
        wait_until(lambda: git_router._status_active_workers == 0, timeout=3.0)
