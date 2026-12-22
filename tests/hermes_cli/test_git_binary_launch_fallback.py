"""Tests for lazy WinError 5 / EACCES fallback when bundled git cannot launch (#171626)."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import boot_bootstrap, git_credentials, plugins_cmd
from hermes_platform.resolver import git as git_resolver


@pytest.fixture(autouse=True)
def _reset_blocked_git():
    boot_bootstrap._clear_blocked_git_binaries()
    try:
        yield
    finally:
        boot_bootstrap._clear_blocked_git_binaries()


def _stub_git(path: Path, content: bytes = b"stub") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755)
    return path


def _pm_git(monkeypatch, binary: Path | None) -> None:
    import pm

    installed = None if binary is None else SimpleNamespace(path=binary.parent.parent, version="pinned", binary=binary)
    monkeypatch.setattr(pm, "installed_package", lambda name, **_kw: installed if name == "git" else None)


def _winerror(code: int, path: str) -> OSError:
    exc: OSError = PermissionError(errno.EACCES, "Access is denied", path) if code == 5 else OSError(
        errno.EACCES, f"Windows launch error {code}", path
    )
    exc.winerror = code  # type: ignore[attr-defined]
    return exc


def test_iter_usable_git_candidates_walks_past_first_path_hit_and_skips_relative_and_script_entries(
    tmp_path, monkeypatch
):
    suffix = ".exe" if os.name == "nt" else ""
    first = _stub_git(tmp_path / "bundled" / f"git{suffix}")
    second = _stub_git(tmp_path / "system" / f"git{suffix}")
    known = _stub_git(tmp_path / "pf" / "Git" / "cmd" / f"git{suffix}")
    if os.name == "nt":
        # Non-binary script shims on PATH must not be collected as fallback candidates.
        _stub_git(tmp_path / "bundled" / "git.bat")
        _stub_git(tmp_path / "bundled" / "git.js")

    env = {
        "PATH": os.pathsep.join(["", ".", str(first.parent), str(first.parent), str(second.parent)]),
        "PATHEXT": " .EXE ; .BAT ; .JS ; .COM ",
        "ProgramFiles": str(tmp_path / "pf"),
        "ProgramFiles(x86)": str(tmp_path / "pf86"),
        "LOCALAPPDATA": str(tmp_path / "local"),
    }
    monkeypatch.setattr(git_resolver, "is_usable_git_executable", lambda *_a, **_k: True)

    path_only = list(git_resolver.iter_usable_git_candidates(env, include_known_paths=False))
    assert [Path(p) for p in path_only] == [first, second]

    if os.name == "nt":
        with_known = list(git_resolver.iter_usable_git_candidates(env, include_known_paths=True))
        assert [Path(p) for p in with_known] == [first, second, known]
        # Relative ProgramFiles / LOCALAPPDATA roots are ignored.
        rel_known = git_resolver._known_git_paths(
            {"ProgramFiles": "relative/pf", "ProgramFiles(x86)": "relative/pf86", "LOCALAPPDATA": "relative/local"}
        )
        assert rel_known == ()


def test_git_binary_is_lazy_and_does_not_scan_path_when_pm_pin_is_unblocked(tmp_path, monkeypatch):
    suffix = ".exe" if os.name == "nt" else ""
    pinned = _stub_git(tmp_path / "tools" / "git" / "cmd" / f"git{suffix}")
    _pm_git(monkeypatch, pinned)

    def _boom(*_a, **_k):
        raise AssertionError("PATH scan must not run when PM pin is unblocked")

    monkeypatch.setattr(git_resolver, "iter_usable_git_candidates", _boom)
    assert Path(boot_bootstrap._git_binary() or "") == pinned
    assert Path(plugins_cmd._resolve_git_executable() or "") == pinned


def test_run_plugin_git_falls_back_past_blocked_pin_and_avoids_respawning_in_multi_step_ops(tmp_path, monkeypatch):
    suffix = ".exe" if os.name == "nt" else ""
    bundled = _stub_git(tmp_path / "tools" / "git-2.56" / "cmd" / f"git{suffix}")
    system = _stub_git(tmp_path / "system-git" / "cmd" / f"git{suffix}")
    target = tmp_path / "repo"
    target.mkdir()

    _pm_git(monkeypatch, bundled)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bundled.parent), str(system.parent)]))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty-pf"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty-pf86"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local"))

    launched: list[str] = []

    def _fake_run(argv, _url, **_kw):
        launched.append(argv[0])
        if Path(argv[0]).resolve() == bundled.resolve():
            raise _winerror(5, argv[0])
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr(git_credentials, "run_git_with_credential_fallback", _fake_run)

    # First resolution still prefers the PM pin (no upfront spawn).
    initial = plugins_cmd._resolve_git_executable()
    assert initial is not None and Path(initial).resolve() == bundled.resolve()
    assert launched == []

    # Step 1 hits WinError 5 on bundled, skips duplicate PATH entry, and succeeds on system git.
    assert plugins_cmd._run_plugin_git(initial, target, "status").returncode == 0
    # Step 2 passing the retained `initial` skips the memoized blocked binary without re-spawning it.
    assert plugins_cmd._run_plugin_git(initial, target, "rev-parse", "HEAD").returncode == 0
    assert [Path(p).resolve() for p in launched] == [bundled.resolve(), system.resolve(), system.resolve()]

    # Next fresh resolution skips the memoized blocked binary.
    assert Path(plugins_cmd._resolve_git_executable() or "").resolve() == system.resolve()

    # Replacing the blocked binary (changing size/mtime, e.g. pm repair) clears the block automatically.
    bundled.write_bytes(b"repaired-git-binary-contents")
    assert Path(plugins_cmd._resolve_git_executable() or "").resolve() == bundled.resolve()


@pytest.mark.platforms("windows")
def test_run_plugin_git_falls_back_to_known_windows_install_dir(tmp_path, monkeypatch):
    bundled = _stub_git(tmp_path / "tools" / "git-2.56" / "cmd" / "git.exe")
    known = _stub_git(tmp_path / "ProgramFiles" / "Git" / "cmd" / "git.exe")
    target = tmp_path / "repo"
    target.mkdir()

    _pm_git(monkeypatch, bundled)
    monkeypatch.setenv("PATH", str(bundled.parent))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "ProgramFiles"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "ProgramFiles86"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))

    launched: list[str] = []

    def _fake_run(argv, _url, **_kw):
        launched.append(argv[0])
        if Path(argv[0]).resolve() == bundled.resolve():
            raise _winerror(5, argv[0])
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr(git_credentials, "run_git_with_credential_fallback", _fake_run)

    res = plugins_cmd._run_plugin_git(str(bundled), target, "status")
    assert res.returncode == 0
    assert [Path(p).resolve() for p in launched] == [bundled.resolve(), known.resolve()]


def test_run_plugin_git_all_blocked_error_pull_contract_and_resolve_commit(tmp_path, monkeypatch):
    suffix = ".exe" if os.name == "nt" else ""
    bundled = _stub_git(tmp_path / "tools" / "git-2.56" / "cmd" / f"git{suffix}")
    system = _stub_git(tmp_path / "system" / f"git{suffix}")
    target = tmp_path / "repo"
    target.mkdir()

    _pm_git(monkeypatch, bundled)
    monkeypatch.setenv("PATH", str(system.parent))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty-pf"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty-pf86"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local"))
    monkeypatch.setattr(git_resolver, "_known_git_paths", lambda _env=None: (), raising=False)

    def _always_blocked(argv, _url, **_kw):
        raise _winerror(5, argv[0])

    monkeypatch.setattr(git_credentials, "run_git_with_credential_fallback", _always_blocked)

    probe_tok = "probe-" + "cred-98765"
    auth_url = f"https://u:{probe_tok}@example.invalid/repo.git"
    with pytest.raises(plugins_cmd.PluginOperationError) as exc_info:
        plugins_cmd._run_plugin_git(str(bundled), target, "clone", auth_url, auth_url=auth_url)
    assert exc_info.value.failure_class == "git_missing"
    msg = str(exc_info.value)
    assert "access denied" in msg.lower()
    assert str(bundled) in msg and str(system) in msg
    assert probe_tok not in msg

    # _git_resolve_commit returns the original revision instead of leaking PluginOperationError.
    rev = "a" * 40
    assert plugins_cmd._git_resolve_commit(target, str(bundled), rev) == rev

    # _git_pull_plugin_dir obeys its tuple[bool, str] contract when all candidates are blocked.
    boot_bootstrap._clear_blocked_git_binaries()
    ok, err = plugins_cmd._git_pull_plugin_dir(target)
    assert ok is False and "access denied" in err.lower()


def test_private_repo_credential_fill_uses_fallback_git_executable(tmp_path, monkeypatch):
    suffix = ".exe" if os.name == "nt" else ""
    bundled = _stub_git(tmp_path / "tools" / "git-2.56" / "cmd" / f"git{suffix}")
    system = _stub_git(tmp_path / "system" / f"git{suffix}")
    target = tmp_path / "repo"
    target.mkdir()

    _pm_git(monkeypatch, bundled)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bundled.parent), str(system.parent)]))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty-pf"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty-pf86"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local"))

    calls: list[tuple[str, str]] = []

    def _fake_subprocess_run(argv, **kwargs):
        exe = argv[0]
        verb = "credential" if "credential" in argv else "clone"
        calls.append((exe, verb))
        if Path(exe).resolve() == bundled.resolve():
            raise _winerror(5, exe)
        if verb == "credential":
            return subprocess.CompletedProcess(argv, 0, "username=u\npassword=p\n", "")
        env = kwargs.get("env") or {}
        if any(k.startswith("GIT_CONFIG_VALUE_") and v.startswith("Authorization:") for k, v in env.items()):
            return subprocess.CompletedProcess(argv, 0, "cloned\n", "")
        return subprocess.CompletedProcess(argv, 128, "", "fatal: could not read Username for 'https://gitlab.example'")

    monkeypatch.setattr(git_credentials.subprocess, "run", _fake_subprocess_run)

    res = plugins_cmd._run_plugin_git(
        str(bundled), target, "clone", "https://gitlab.example/org/priv.git",
        auth_url="https://gitlab.example/org/priv.git",
    )
    assert res.returncode == 0 and res.stdout == "cloned\n"
    # Credential fill must invoke the working fallback system git, never re-picking the blocked bundled git.
    cred_exes = [Path(exe).resolve() for exe, verb in calls if verb == "credential"]
    assert cred_exes and all(exe == system.resolve() for exe in cred_exes)


def test_cwd_permission_error_and_non_block_errors_never_blacklist_git(tmp_path, monkeypatch):
    suffix = ".exe" if os.name == "nt" else ""
    bundled = _stub_git(tmp_path / "tools" / "git-2.56" / "cmd" / f"git{suffix}")
    system = _stub_git(tmp_path / "system" / f"git{suffix}")
    target = tmp_path / "repo"
    target.mkdir()

    _pm_git(monkeypatch, bundled)
    monkeypatch.setenv("PATH", str(system.parent))

    # POSIX chdir(cwd) EACCES sets exc.filename == str(target): must re-raise without blacklisting git.
    calls: list[str] = []

    def _chdir_eacces(argv, _url, **_kw):
        calls.append(argv[0])
        raise PermissionError(errno.EACCES, "Permission denied", str(target))

    monkeypatch.setattr(git_credentials, "run_git_with_credential_fallback", _chdir_eacces)
    with pytest.raises(PermissionError):
        plugins_cmd._run_plugin_git(str(bundled), target, "status")
    assert calls == [str(bundled)]
    assert not boot_bootstrap._is_git_binary_blocked(str(bundled))

    # Non-existent target dir: PermissionError must re-raise without blacklisting git.
    missing_dir = tmp_path / "does-not-exist"
    monkeypatch.setattr(
        git_credentials,
        "run_git_with_credential_fallback",
        lambda argv, _url, **_kw: (_ for _ in ()).throw(_winerror(5, argv[0])),
    )
    with pytest.raises(PermissionError):
        plugins_cmd._run_plugin_git(str(bundled), missing_dir, "status")
    assert not boot_bootstrap._is_git_binary_blocked(str(bundled))

    # Non-zero exit, TimeoutExpired, and FileNotFoundError never trigger fallback or block.
    for fn, expected in (
        (lambda argv, _url, **_kw: subprocess.CompletedProcess(argv, 128, "", "fatal"), None),
        (lambda argv, _url, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 5)), subprocess.TimeoutExpired),
        (lambda argv, _url, **_kw: (_ for _ in ()).throw(FileNotFoundError(errno.ENOENT, "missing", argv[0])), FileNotFoundError),
    ):
        seen: list[str] = []

        def _wrapped(argv, url, _fn=fn, _seen=seen, **kw):
            _seen.append(argv[0])
            return _fn(argv, url, **kw)

        monkeypatch.setattr(git_credentials, "run_git_with_credential_fallback", _wrapped)
        if expected is None:
            assert plugins_cmd._run_plugin_git(str(bundled), target, "status").returncode == 128
        else:
            with pytest.raises(expected):
                plugins_cmd._run_plugin_git(str(bundled), target, "status")
        assert seen == [str(bundled)]
        assert not boot_bootstrap._is_git_binary_blocked(str(bundled))


def test_is_git_launch_blocked_covers_windows_edr_codes_posix_enoexec_and_read_git_head(tmp_path, monkeypatch):
    for code in (5, 225, 1260, 1920, 4551):
        assert boot_bootstrap._is_git_launch_blocked(_winerror(code, "git.exe")) is True

    monkeypatch.setattr(boot_bootstrap.os, "name", "posix")
    assert boot_bootstrap._is_git_launch_blocked(OSError(errno.ENOEXEC, "Exec format error", "/bin/git")) is True
    assert boot_bootstrap._is_git_launch_blocked(FileNotFoundError(errno.ENOENT, "No such file", "/bin/git")) is False
    monkeypatch.undo()

    # read_git_head recovers through fallback on WinError 5.
    suffix = ".exe" if os.name == "nt" else ""
    bundled = _stub_git(tmp_path / "tools" / "git-2.56" / "cmd" / f"git{suffix}")
    system = _stub_git(tmp_path / "system" / f"git{suffix}")
    _pm_git(monkeypatch, bundled)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bundled.parent), str(system.parent)]))

    launched: list[str] = []

    def _fake_run(argv, **_kw):
        launched.append(argv[0])
        if Path(argv[0]).resolve() == bundled.resolve():
            raise _winerror(5, argv[0])
        return subprocess.CompletedProcess(argv, 0, "abcdef1234567890\n", "")

    monkeypatch.setattr(boot_bootstrap.subprocess, "run", _fake_run)
    assert boot_bootstrap.read_git_head(tmp_path) == "abcdef1234567890"
    assert [Path(p).resolve() for p in launched] == [bundled.resolve(), system.resolve()]

    # _git_binary degrades cleanly when hermes_platform is absent.
    boot_bootstrap._clear_blocked_git_binaries()
    _pm_git(monkeypatch, None)
    monkeypatch.setitem(sys.modules, "hermes_platform", None)
    monkeypatch.setitem(sys.modules, "hermes_platform.resolver", None)
    monkeypatch.setitem(sys.modules, "hermes_platform.resolver.git", None)
    assert boot_bootstrap._git_binary() is None
