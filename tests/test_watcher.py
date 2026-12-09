"""Temporary-fixture tests for defensive watcher coalescing."""

import hashlib
import time
from pathlib import Path, PurePosixPath
from threading import Event, Thread

import pytest

from harbor_ledger_memory.config import FolderAccess, FolderRule, Settings
from harbor_ledger_memory.services.live_traversal import LiveTraversalPublisher
from harbor_ledger_memory.services.scan import (
    FullScanRequired,
    ScanDiagnostic,
    ScanResult,
    ScanService,
)
from harbor_ledger_memory.vault.boundary import VaultBoundary
from harbor_ledger_memory.watcher import VaultWatchService


class _FakeScanService(ScanService):
    def __init__(self) -> None:
        self.calls = 0
        self.incremental_calls = []
        self.publisher = None

    def set_live_traversal(self, publisher: object) -> None:
        self.publisher = publisher

    def full_scan(self, *args: object, **kwargs: object) -> ScanResult:
        self.calls += 1
        return ScanResult(0, 0, ())

    def incremental_scan(self, paths: list[str] | tuple[str, ...]) -> ScanResult:
        self.incremental_calls.append(paths)
        return self.full_scan()


def test_watcher_coalesces_atomic_save_and_ignores_unadmitted_paths(
    tmp_path: Path,
) -> None:
    ai = tmp_path / "AI"
    ai.mkdir()
    note = ai / "note.md"
    note.write_text("# Note\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("private", encoding="utf-8")
    fake = _FakeScanService()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path, index_root=PurePosixPath("AI"))),
        fake,
        debounce_seconds=1,
        min_scan_interval_seconds=0,
    )

    watcher.handle_event(note)
    watcher.handle_event(note)
    watcher.handle_event(outside)
    watcher.handle_event(ai / ".note.md.swp")
    watcher.flush()

    assert watcher.scan_calls == 1
    assert fake.incremental_calls == [("AI/note.md",)]


def test_watcher_ignores_rewrite_with_unchanged_content(tmp_path: Path) -> None:
    note = tmp_path / "note.md"
    note.write_text("# Note\n", encoding="utf-8")
    fake = _FakeScanService()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        min_scan_interval_seconds=0,
    )

    watcher.handle_event(note)
    watcher.flush()
    note.write_text("# Note\n", encoding="utf-8")
    watcher.handle_event(note)
    assert watcher.flush() is None

    note.write_text("# Changed\n", encoding="utf-8")
    watcher.handle_event(note)
    watcher.flush()
    assert watcher.scan_calls == 2


def test_full_scan_hashes_seed_unchanged_event_suppression(tmp_path: Path) -> None:
    note = tmp_path / "note.md"
    note.write_text("# Note\n", encoding="utf-8")

    class HashedScan(_FakeScanService):
        def full_scan(self, *args: object, **kwargs: object) -> ScanResult:
            self.calls += 1
            return ScanResult(
                1,
                0,
                (),
                content_hashes={"note.md": hashlib.sha256(b"# Note\n").hexdigest()},
            )

    fake = HashedScan()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        min_scan_interval_seconds=0,
    )
    watcher.handle_directory_event()
    watcher.flush()
    watcher.handle_event(note)

    assert watcher.flush() is None
    assert watcher.scan_calls == 1


def test_watcher_composes_publisher_into_scan_service(tmp_path: Path) -> None:
    publisher = LiveTraversalPublisher()
    fake = _FakeScanService()
    VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        live_traversal=publisher,
    )
    assert fake.publisher is publisher


def test_watcher_ignores_denied_subtrees(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed.md"
    denied = tmp_path / "Private" / "secret.md"
    denied.parent.mkdir()
    allowed.write_text("allowed", encoding="utf-8")
    denied.write_text("denied", encoding="utf-8")
    settings = Settings(
        vault_path=tmp_path,
        folder_rules=(
            FolderRule(path=PurePosixPath("Private"), access=FolderAccess("deny")),
        ),
    )
    fake = _FakeScanService()
    watcher = VaultWatchService(
        VaultBoundary(settings), fake, debounce_seconds=1, min_scan_interval_seconds=0
    )

    watcher.handle_event(denied)
    watcher.handle_event(allowed)
    watcher.flush()

    assert watcher.scan_calls == 1
    assert fake.calls == 1
    assert fake.incremental_calls == [("allowed.md",)]


def test_watcher_retries_one_transient_scan_failure(tmp_path: Path) -> None:
    ai = tmp_path / "AI"
    ai.mkdir()
    note = ai / "note.md"
    note.write_text("# Note\n", encoding="utf-8")

    class FlakyScan(_FakeScanService):
        def full_scan(self, *args: object, **kwargs: object) -> ScanResult:
            self.calls += 1
            if self.calls == 1:
                raise ValueError("partial write")
            return ScanResult(1, 0, ())

    fake = FlakyScan()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        debounce_seconds=1,
        min_scan_interval_seconds=0,
    )
    watcher.handle_event(note)
    assert watcher.flush() is None
    assert watcher.diagnostics[0].retrying is True
    assert watcher.flush() is not None
    assert watcher.scan_calls == 2


def test_frontmatter_diagnostics_do_not_requeue_but_file_read_does(
    tmp_path: Path,
) -> None:
    note = tmp_path / "note.md"
    note.write_text("# note", encoding="utf-8")

    class DiagnosticScan(_FakeScanService):
        def __init__(self, code: str) -> None:
            super().__init__()
            self.code = code

        def full_scan(self, *args: object, **kwargs: object) -> ScanResult:
            self.calls += 1
            return ScanResult(0, 0, (ScanDiagnostic(self.code, "bad", "note.md"),))

    for code, should_retry in (
        ("frontmatter.field.invalid", False),
        ("file.read", True),
    ):
        fake = DiagnosticScan(code)
        watcher = VaultWatchService(
            VaultBoundary(Settings(vault_path=tmp_path)), fake
        )
        watcher.handle_event(note)
        watcher.flush()
        assert bool(watcher._pending) is should_retry


def test_non_markdown_event_does_not_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)), _FakeScanService()
    )

    def fail(*args: object, **kwargs: object) -> bool:
        raise AssertionError("stat called")

    monkeypatch.setattr(Path, "is_symlink", fail)
    watcher.handle_event(tmp_path / "not-markdown.txt")


def test_incremental_scan_falls_back_for_full_scan_required(tmp_path: Path) -> None:
    class MissingPath(_FakeScanService):
        def incremental_scan(self, paths: list[str] | tuple[str, ...]) -> ScanResult:
            raise FullScanRequired("structural change")

    note = tmp_path / "note.md"
    note.write_text("note", encoding="utf-8")
    fake = MissingPath()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        min_scan_interval_seconds=0,
    )
    watcher.handle_event(note)
    watcher.flush()
    assert fake.calls == 1


def test_successful_scan_wakes_embedding_reconciliation(tmp_path: Path) -> None:
    class Wakeup:
        def __init__(self) -> None:
            self.calls = 0

        def set(self) -> None:
            self.calls += 1

    note = tmp_path / "note.md"
    note.write_text("note", encoding="utf-8")
    wakeup = Wakeup()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        _FakeScanService(),
        min_scan_interval_seconds=0,
        reconciliation_wakeup=wakeup,
    )
    watcher.handle_event(note)
    watcher.flush()
    assert wakeup.calls == 1


def test_failed_scan_does_not_wake_embedding_reconciliation(tmp_path: Path) -> None:
    class FailedScan(_FakeScanService):
        def incremental_scan(self, paths: list[str] | tuple[str, ...]) -> ScanResult:
            raise ValueError("scan failed")

    class Wakeup:
        calls = 0

        def set(self) -> None:
            self.calls += 1

    note = tmp_path / "note.md"
    note.write_text("note", encoding="utf-8")
    wakeup = Wakeup()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        FailedScan(),
        min_scan_interval_seconds=0,
        reconciliation_wakeup=wakeup,
    )
    watcher.handle_event(note)
    assert watcher.flush() is None
    assert wakeup.calls == 0


def test_wakeup_error_does_not_turn_success_into_scan_failure(tmp_path: Path) -> None:
    class BrokenWakeup:
        def set(self) -> None:
            raise RuntimeError("wakeup failed")

    note = tmp_path / "note.md"
    note.write_text("note", encoding="utf-8")
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        _FakeScanService(),
        min_scan_interval_seconds=0,
        reconciliation_wakeup=BrokenWakeup(),
    )
    watcher.handle_event(note)
    assert watcher.flush() is not None
    assert watcher.diagnostics == ()


def test_observer_restart_failure_is_diagnosed_and_can_retry(tmp_path: Path) -> None:
    class Observer:
        def schedule(self, *args: object, **kwargs: object) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def join(self) -> None:
            pass

        def is_alive(self) -> bool:
            return False

    attempts = 0

    def factory() -> Observer:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return Observer()
        if attempts == 2:
            raise OSError("index root unavailable")
        return Observer()

    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        _FakeScanService(),
        observer_factory=factory,
    )
    watcher.start()
    watcher._restart_observer_if_dead()
    assert watcher.diagnostics[-1].retrying
    watcher._restart_observer_if_dead()
    assert attempts == 3
    watcher.stop()


def test_live_flushes_respect_minimum_interval(tmp_path: Path) -> None:
    ai = tmp_path / "AI"
    ai.mkdir()
    note = ai / "note.md"
    note.write_text("# note", encoding="utf-8")
    fake = _FakeScanService()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        debounce_seconds=0.01,
        min_scan_interval_seconds=0.08,
    )
    watcher.start()
    try:
        watcher.handle_event(note)
        deadline = time.monotonic() + 1
        while fake.calls < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        first = time.monotonic()
        note.write_text("# changed", encoding="utf-8")
        watcher.handle_event(note)
        while fake.calls < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert fake.calls == 2
        assert time.monotonic() - first >= 0.07
    finally:
        watcher.stop()


def test_direct_flush_is_rate_limited_without_consuming_pending(tmp_path: Path) -> None:
    note = tmp_path / "note.md"
    note.write_text("# note", encoding="utf-8")
    fake = _FakeScanService()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        min_scan_interval_seconds=1,
    )
    watcher.handle_event(note)
    assert watcher.flush() is not None
    note.write_text("# changed", encoding="utf-8")
    watcher.handle_event(note)
    assert watcher.flush() is None
    assert fake.calls == 1
    assert watcher._pending


def test_watcher_start_does_not_schedule_a_boot_scan(tmp_path: Path) -> None:
    ai = tmp_path / "AI"
    ai.mkdir()
    note = ai / "note.md"
    note.write_text("# Note\n", encoding="utf-8")

    class FakeObserver:
        def schedule(self, handler: object, path: str, recursive: bool) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def join(self) -> None:
            pass

        def is_alive(self) -> bool:
            return True

    fake = _FakeScanService()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        debounce_seconds=0.01,
        min_scan_interval_seconds=0,
        observer_factory=FakeObserver,
    )
    watcher.start()
    try:
        # The startup full scan belongs to initial_scan; starting the watcher
        # must not queue a second full scan of its own (the old boot seed).
        assert "" not in watcher._pending
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            time.sleep(0.01)
        assert fake.calls == 0
        # A real vault event still triggers exactly one scan, via the
        # incremental path now that no boot full-scan seed exists.
        watcher.handle_event(note)
        deadline = time.monotonic() + 2
        while fake.calls == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert fake.calls == 1
        assert fake.incremental_calls
    finally:
        watcher.stop()


def test_watcher_stop_waits_for_active_scan(tmp_path: Path) -> None:
    ai = tmp_path / "AI"
    ai.mkdir()
    note = ai / "note.md"
    note.write_text("# Note\n", encoding="utf-8")

    class BlockingScan(_FakeScanService):
        def __init__(self) -> None:
            super().__init__()
            self.scan_started = Event()
            self.scan_released = Event()
            self.scan_active = Event()

        def full_scan(self, *args: object, **kwargs: object) -> ScanResult:
            self.calls += 1
            self.scan_active.set()
            self.scan_started.set()
            try:
                self.scan_released.wait()
            finally:
                self.scan_active.clear()
            return ScanResult(1, 0, ())

    class FakeObserver:
        def schedule(self, handler: object, path: str, recursive: bool) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def join(self) -> None:
            pass

        def is_alive(self) -> bool:
            return True

    fake = BlockingScan()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        fake,
        debounce_seconds=0.05,
        observer_factory=FakeObserver,
    )
    watcher.handle_event(note)
    watcher.start()
    assert fake.scan_started.wait(timeout=2)

    stop_finished = Event()

    def stop_watcher() -> None:
        watcher.stop()
        stop_finished.set()

    stop_thread = Thread(target=stop_watcher)
    stop_thread.start()
    try:
        former_timeout = max(1.0, watcher.debounce_seconds * 4)
        assert not stop_finished.wait(timeout=former_timeout + 0.1)
        assert fake.scan_active.is_set()
    finally:
        fake.scan_released.set()
        stop_thread.join(timeout=2)

    assert not stop_thread.is_alive()
    assert stop_finished.is_set()
    assert not fake.scan_active.is_set()


def test_watcher_restarts_observer_after_it_stops_being_alive(tmp_path: Path) -> None:
    class FakeObserver:
        def __init__(self) -> None:
            self.alive = False
            observers.append(self)
            if len(observers) == 2:
                replacement_started.set()

        def schedule(self, handler: object, path: str, recursive: bool) -> None:
            pass

        def start(self) -> None:
            self.alive = True

        def stop(self) -> None:
            self.alive = False

        def join(self) -> None:
            pass

        def is_alive(self) -> bool:
            return self.alive

    observers: list[FakeObserver] = []
    replacement_started = Event()
    watcher = VaultWatchService(
        VaultBoundary(Settings(vault_path=tmp_path)),
        _FakeScanService(),
        debounce_seconds=0.01,
        observer_factory=FakeObserver,
    )
    watcher.start()
    try:
        observers[0].alive = False
        assert replacement_started.wait(timeout=0.2)
    finally:
        watcher.stop()
