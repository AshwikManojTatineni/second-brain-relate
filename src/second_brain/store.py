"""The profile's persistent Relate store.

One `.rl` file per profile. Relate connections are thread-affine and a store
admits one writer process, so a single worker thread owns the connection and
every read and write is submitted to it. That serializes writes for the CLI,
the file watcher and the web view alike.
"""

from __future__ import annotations

import atexit
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, TypeVar

import relate

T = TypeVar("T")

SCHEMA_VERSION = 1

# Every node label the app owns gets a uniqueness constraint on `id`.
# These constraints double as merge keys for `relate push` into Neo4j.
LABELS = [
    "Profile", "Activity", "Content", "Topic", "Cue", "InterestCluster", "GoalCard",
    "Question", "Claim", "Source", "ResearchRun", "Feedback", "Brief", "ReviewItem",
    "ImportBatch", "Transition", "ArchivedInterest", "InterestGroup", "TopicStrip", "GuidePlan", "ReadPassage", "ChatTurn", "TopicDirection", "ContextSet", "Inspiration", "AutoTask",
]


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"relate-{self.path.stem}")
        self._conn: relate.connection.Connection | None = None
        self._closed = False
        self._run(self._open)
        self._lock = threading.Lock()
        # Close on the owning worker thread before the executor's own exit hook stops it.
        register = getattr(threading, "_register_atexit", None)
        try:
            (register or atexit.register)(self.close)
        except RuntimeError:
            atexit.register(self.close)

    # -- worker plumbing -------------------------------------------------
    def _run(self, fn: Callable[[], T]) -> T:
        return self._worker.submit(fn).result()

    def _open(self) -> None:
        self._conn = relate.connect(str(self.path))
        self._conn.autocommit = True
        self._ensure_schema()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _ensure_schema(self) -> None:
        assert self._conn is not None
        for label in LABELS:
            self._conn.execute(
                f"CREATE CONSTRAINT {label.lower()}_id IF NOT EXISTS FOR (n:{label}) REQUIRE n.id IS UNIQUE"
            )
        for label, prop in [("Activity", "profile"), ("Question", "status"), ("Claim", "question_id")]:
            self._conn.execute(
                f"CREATE INDEX {label.lower()}_{prop} IF NOT EXISTS FOR (n:{label}) ON (n.{prop})"
            )
        self._conn.execute(
            "MERGE (m:Meta {id:'schema'}) ON CREATE SET m.version=$v, m.created_at=datetime() "
            "SET m.opened_at=datetime()",
            {"v": SCHEMA_VERSION},
        )
        version = self._conn.execute("MATCH (m:Meta {id:'schema'}) RETURN m.version AS v").single()["v"]
        if version != SCHEMA_VERSION:
            raise RuntimeError(f"store schema v{version} does not match app schema v{SCHEMA_VERSION}")

    # -- public API -------------------------------------------------------
    def query(self, cypher: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Run one parameterized statement and return plain-dict rows."""

        def go() -> list[dict[str, Any]]:
            assert self._conn is not None
            cur = self._conn.execute(cypher, params or {})
            return [dict(row) for row in cur] if cur.description else []

        return self._run(go)

    def one(self, cypher: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        rows = self.query(cypher, params)
        return rows[0] if rows else None

    def transaction(self, fn: Callable[["Tx"], T]) -> T:
        """Run `fn` inside one Relate transaction on the worker thread."""

        def go() -> T:
            assert self._conn is not None
            self._conn.autocommit = False
            try:
                result = fn(Tx(self._conn))
                self._conn.commit()
                return result
            except BaseException:
                self._conn.rollback()
                raise
            finally:
                self._conn.autocommit = True

        with self._lock:
            return self._run(go)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._worker._shutdown:  # interpreter teardown already stopped the worker
            return

        def go() -> None:
            if self._conn is not None and not self._conn.closed:
                self._conn.close()
            self._conn = None

        self._run(go)
        self._worker.shutdown(wait=True)

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class Tx:
    """Statement runner handed to transaction bodies (worker thread only)."""

    def __init__(self, conn: Any):
        self._conn = conn

    def query(self, cypher: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        cur = self._conn.execute(cypher, params or {})
        return [dict(row) for row in cur] if cur.description else []

    def one(self, cypher: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        rows = self.query(cypher, params)
        return rows[0] if rows else None
