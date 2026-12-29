import unittest
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from settings import settings

try:
    from fastapi.testclient import TestClient
    import main
    import ui_security
except ModuleNotFoundError:
    TestClient = None
    main = None
    ui_security = None


_memory_patch = None


def setUpModule():
    # /health asks the memory service how it is; never the live one from a test.
    global _memory_patch
    if main is not None:
        _memory_patch = mock.patch("routes.system.memory_client.health",
                                   new=mock.AsyncMock(return_value={"enabled": True, "ok": True}))
        _memory_patch.start()


def tearDownModule():
    if _memory_patch is not None:
        _memory_patch.stop()


class _FakeConn:
    def execute(self, *_args, **_kwargs):
        class _Cursor:
            rowcount = 0
        return _Cursor()

    def commit(self):
        return None

    def close(self):
        return None


class _FakeMCPManager:
    def __init__(self, _config):
        self.tools = [{"function": {"name": "search"}}]

    async def connect_all(self):
        return None

    async def disconnect_all(self):
        return None

    def get_registered_tool_names(self):
        return {t["function"]["name"] for t in self.tools}

    def get_health(self):
        return {
            "configured_servers": 2,
            "connected_servers": 2,
            "ready": True,
            "degraded": False,
            "servers": {
                "alpha": {"connected": True, "tool_count": 1, "error": None, "transport": "http"},
                "beta": {"connected": True, "tool_count": 0, "error": None, "transport": "stdio"},
            },
        }


class _DegradedMCPManager(_FakeMCPManager):
    def get_health(self):
        return {
            "configured_servers": 2,
            "connected_servers": 1,
            "ready": True,
            "degraded": True,
            "servers": {
                "alpha": {"connected": True, "tool_count": 1, "error": None, "transport": "http"},
                "beta": {"connected": False, "tool_count": 0, "error": "connect_failed", "transport": "stdio"},
            },
        }


class _StartingMCPManager(_FakeMCPManager):
    def get_health(self):
        return {
            "configured_servers": 2,
            "connected_servers": 0,
            "ready": False,
            "degraded": True,
            "servers": {
                "alpha": {"connected": False, "tool_count": 0, "error": "connect_failed", "transport": "http"},
                "beta": {"connected": False, "tool_count": 0, "error": "connect_failed", "transport": "stdio"},
            },
        }


def _init_inbox_delete_db(db_path: Path):
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE saved_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT
        );
        CREATE TABLE reader_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_path TEXT,
            saved_item_id INTEGER REFERENCES saved_items(id),
            speech_file TEXT,
            original_md_file TEXT,
            chunk_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ready',
            error TEXT,
            last_chunk INTEGER NOT NULL DEFAULT 0,
            last_sentence INTEGER NOT NULL DEFAULT 0,
            total_sentences INTEGER,
            progress_sentences INTEGER,
            temporary INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT 'now',
            updated_at TEXT
        );
        """
    )
    conn.commit()
    return conn


@contextmanager
def _isolated_app(factory):
    """Point the module-global app at a throwaway DB for the duration.

    db_path matters as much as db_init here: the lifespan hands db_path on to
    other startup work, so leaving it at DEFAULT_DB_PATH would let a unit test
    touch the real octavius_history.db.

    verify_search is stubbed out for the same reason. In production it is
    history_store.assert_history_serveable, which deliberately refuses to start
    when the opened database is not the one sites.toml names and keeps indexed —
    a throwaway temp DB is exactly that case, and that refusal is the point.
    """
    state = main.app.state
    originals = (state.mcp_manager_factory, state.db_init, state.db_path,
                 state.verify_search)
    with tempfile.TemporaryDirectory() as tmpdir:
        state.mcp_manager_factory = factory
        state.db_init = lambda: _FakeConn()
        state.db_path = Path(tmpdir) / "history.db"
        state.verify_search = lambda conn, db_path: None
        try:
            yield
        finally:
            (state.mcp_manager_factory, state.db_init, state.db_path,
             state.verify_search) = originals


@unittest.skipIf(TestClient is None or main is None, "fastapi dependency not installed")
class MainTests(unittest.TestCase):
    def test_health_reports_runtime_state(self):
        with _isolated_app(_FakeMCPManager):
            with TestClient(main.app) as client:
                response = client.get("/health")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["alive"])
        self.assertTrue(body["ready"])
        self.assertFalse(body["degraded"])
        self.assertTrue(body["database_ready"])
        self.assertTrue(body["mcp_connected"])
        self.assertEqual(body["mcp_tool_count"], 1)
        self.assertIn("mcp", body)
        self.assertEqual(body["mcp"]["connected_servers"], 2)
        self.assertIn("llm_chain", body)
        self.assertEqual(body["llm_chain"]["configured_endpoints"], len(settings.llm_chain))
        # Embedding chain is reported so a tripped embedder is visible without
        # grepping journalctl. It deliberately does NOT feed `degraded`: search
        # falls back to keyword matching, so Octavius still answers.
        self.assertIn("embedding_chain", body)
        embedding = body["embedding_chain"]
        self.assertEqual(embedding["configured_endpoints"], 2)
        self.assertFalse(embedding["all_tripped"])
        self.assertEqual(
            [e["url"] for e in embedding["endpoints"]],
            ["http://lilripper:8088/v1/embeddings", "http://lilbuddy:8020/v1/embeddings"],
        )
        self.assertFalse(embedding["endpoints"][0]["tripped"])

    def test_ui_pages_and_assets_always_revalidate(self):
        with _isolated_app(_FakeMCPManager):
            with TestClient(main.app) as client:
                page = client.get("/reader")
                asset = client.get("/static/reader-app.js")
                again = client.get("/static/reader-app.js", headers={"If-None-Match": asset.headers["etag"]})
                health = client.get("/health")
        self.assertEqual(page.headers["cache-control"], "no-cache")
        self.assertEqual(asset.headers["cache-control"], "no-cache")
        self.assertEqual(again.status_code, 304)
        self.assertNotIn("cache-control", health.headers)

    def test_voices_name_the_agent_by_voice(self):
        with _isolated_app(_FakeMCPManager):
            with TestClient(main.app) as client:
                data = client.get("/api/voices").json()
        self.assertNotIn("voices_by_engine", data)
        self.assertEqual(data["agent_default"], "Delia")
        self.assertEqual(data["agent_names"]["Delia"], "Octavja")
        self.assertEqual(data["agent_names"]["Hugh"], "Octavius")
        self.assertEqual(set(data["agent_names"]), set(data["voices"]))

    def test_chat_models_menu_starts_with_auto(self):
        with _isolated_app(_FakeMCPManager):
            with TestClient(main.app) as client:
                data = client.get("/api/chat-models").json()
        self.assertEqual(data["default"], "auto")
        self.assertEqual(data["models"][0], {"id": "auto", "label": "Auto"})
        self.assertIn("inkling", [m["id"] for m in data["models"]])
        self.assertIsInstance(data["enabled"], bool)

    def test_ui_pages_carry_content_security_policy(self):
        with _isolated_app(_FakeMCPManager):
            with TestClient(main.app) as client:
                pages = {path: client.get(path) for path in (
                    "/", "/inbox", "/reader",
                    # The same files served directly must not escape the policy.
                    "/static/index.html", "/static/inbox.html", "/static/reader.html")}
                health = client.get("/health")
                asset = client.get("/static/app-common.js")
        for path, page in pages.items():
            with self.subTest(path=path):
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.headers["content-security-policy"], ui_security.UI_CSP)
                self.assertEqual(page.headers["x-content-type-options"], "nosniff")
                self.assertEqual(page.headers["referrer-policy"], "same-origin")
        # JSON and assets are not documents: no policy needed there.
        self.assertNotIn("content-security-policy", health.headers)
        self.assertNotIn("content-security-policy", asset.headers)

        csp = ui_security.UI_CSP
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)
        directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
        self.assertEqual(directives["object-src"], "'none'")
        self.assertEqual(directives["frame-ancestors"], "'none'")

        # Every external script/stylesheet a page loads must be allowed by the
        # policy (or the page breaks silently), and cross-origin scripts must
        # be pinned with SRI.
        import re
        for name in ("index.html", "inbox.html", "reader.html"):
            html = (Path(__file__).resolve().parent.parent / "static" / name).read_text()
            self.assertNotRegex(html, r"<script(?![^>]*\bsrc=)", f"{name}: inline <script>")
            self.assertNotRegex(html, r"\sstyle=", f"{name}: style attribute")
            self.assertNotRegex(html, r"\son[a-z]+=", f"{name}: inline event handler")
            for tag in re.findall(r"<script\b[^>]*\bsrc=\"https://[^\"]+\"[^>]*>", html):
                origin = re.search(r"src=\"(https://[^/\"]+)", tag).group(1)
                with self.subTest(page=name, script=origin):
                    self.assertIn(origin, directives["script-src"])
                    self.assertRegex(tag, r'integrity="sha(256|384|512)-')
                    self.assertIn('crossorigin="anonymous"', tag)
            for tag in re.findall(r"<link\b[^>]*rel=\"stylesheet\"[^>]*>", html):
                m = re.search(r"href=\"(https://[^/\"]+)", tag)
                if m:
                    with self.subTest(page=name, stylesheet=m.group(1)):
                        self.assertIn(m.group(1), directives["style-src"])

    def test_health_reports_degraded_when_memory_cannot_learn(self):
        sick = {"enabled": True, "ok": False, "llm": {"ok": False, "last_error": "HTTP 400"}}
        with mock.patch("routes.system.memory_client.health", new=mock.AsyncMock(return_value=sick)):
            with _isolated_app(_FakeMCPManager):
                with TestClient(main.app) as client:
                    body = client.get("/health").json()
        self.assertEqual(body["status"], "degraded")
        self.assertTrue(body["ready"])
        self.assertEqual(body["memory"]["llm"]["last_error"], "HTTP 400")

    def test_health_reports_degraded_when_only_partial_runtime_is_ready(self):
        with _isolated_app(_DegradedMCPManager):
            with TestClient(main.app) as client:
                response = client.get("/health")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "degraded")
        self.assertTrue(body["alive"])
        self.assertTrue(body["ready"])
        self.assertTrue(body["degraded"])
        self.assertEqual(body["mcp"]["connected_servers"], 1)

    def test_health_reports_starting_when_runtime_not_ready(self):
        with _isolated_app(_StartingMCPManager):
            with TestClient(main.app) as client:
                response = client.get("/health")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "starting")
        self.assertTrue(body["alive"])
        self.assertFalse(body["ready"])
        self.assertTrue(body["degraded"])
        self.assertEqual(body["mcp"]["connected_servers"], 0)

    def test_inbox_delete_returns_conflict_when_reader_document_references_item(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "history.db"
            app = main.create_app(
                mcp_manager_factory=_FakeMCPManager,
                db_init=lambda: _init_inbox_delete_db(db_path),
                db_path=db_path,
                verify_search=lambda conn, path: None,
            )

            with TestClient(app) as client:
                with sqlite3.connect(str(db_path)) as conn:
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute("INSERT INTO saved_items (id) VALUES (1)")
                    conn.execute(
                        """
                        INSERT INTO reader_documents (title, source_type, saved_item_id)
                        VALUES ('Paper', 'inbox_item', 1)
                        """
                    )
                    conn.commit()

                response = client.delete("/api/inbox/1")

            self.assertEqual(response.status_code, 409)
            self.assertEqual(
                response.json(),
                {"error": "item is referenced by a reader document; delete the reader document first"},
            )


if __name__ == "__main__":
    unittest.main()
