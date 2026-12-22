"""Phase-1 multi-tenancy: tenant context, guest toolset, and per-user memory isolation.

The actual ChromaDB add/search needs embeddings (network), so those paths are mocked —
we assert the routing (which collection) rather than real vector recall. Offline.
Run: python3 -m unittest discover tests
"""
import unittest
from unittest.mock import patch, MagicMock, mock_open

import tenant
import memory
import agent_core


class _GuestCtx:
    """with _GuestCtx('alice'): … — sets/clears the tenant context safely."""
    def __init__(self, uid):
        self.uid = uid
    def __enter__(self):
        self.tok = tenant.set_current_user(self.uid)
    def __exit__(self, *a):
        tenant.reset_current_user(self.tok)


class TestTenantContext(unittest.TestCase):
    def test_default_is_owner(self):
        # The owner is a real principal ("owner"/owner role), not the absence of one.
        self.assertEqual(tenant.get_current_user(), tenant.OWNER_ID)
        self.assertTrue(tenant.is_owner())
        self.assertFalse(tenant.is_guest())

    def test_set_and_reset(self):
        with _GuestCtx("alice"):
            self.assertEqual(tenant.get_current_user(), "alice")
            self.assertTrue(tenant.is_guest())
            self.assertFalse(tenant.is_owner())
        self.assertTrue(tenant.is_owner())           # owner principal restored after the block
        self.assertFalse(tenant.is_guest())

    def test_safe_id(self):
        self.assertEqual(tenant.safe_id("alice@x.com"), "alice_x_com")
        self.assertEqual(tenant.safe_id(""), "anon")


class TestGuestToolset(unittest.TestCase):
    def test_guest_excludes_account_tools(self):
        names = {t.name for t in agent_core.build_tools(guest=True)}
        for keep in ("add_memory", "search_memory", "web_search", "fetch_webpage", "get_weather",
                     "add_commitment", "list_commitments", "complete_commitment", "drop_commitment",
                     "add_to_calendar"):
            self.assertIn(keep, names)   # isolated per-user tools + tap-to-add calendar links
        for forbidden in ("read_email_thread", "read_and_summarize_emails", "draft_email_reply",
                          "get_calendar_events", "create_calendar_event", "list_people",
                          "play_music", "control_light", "check_packages", "get_system_status",
                          "browse_and_report", "analyze_commitments", "create_note"):
            self.assertNotIn(forbidden, names)   # owner accounts / shared data

    def test_owner_toolset_is_full(self):
        names = {t.name for t in agent_core.build_tools(guest=False)}
        self.assertIn("read_email_thread", names)
        self.assertGreater(len(names), 30)


class TestGuestMemoryIsolation(unittest.TestCase):
    def _mocks(self, query_docs=None):
        client, col, emb = MagicMock(), MagicMock(), MagicMock()
        client.get_or_create_collection.return_value = col
        col.metadata = {"complete": True}
        emb.embed_query.return_value = [0.1, 0.2]
        col.query.return_value = {'documents': [query_docs or []]}
        return client, col, emb

    def test_guest_add_routes_to_own_collection(self):
        client, col, emb = self._mocks()
        with _GuestCtx("bob"), patch.object(memory, 'chroma_client', client), \
             patch.object(memory, 'embeddings', emb):
            out = memory.add_memory.invoke({'fact': 'bob likes tea'})
        client.get_or_create_collection.assert_called_once_with(name='mem_bob.nomic-v1.5')
        col.add.assert_called_once()
        self.assertIn('remember', out.lower())

    def test_owner_add_uses_scratchpad_not_chroma(self):
        client, _, emb = self._mocks()
        m = mock_open()
        with patch('builtins.open', m), patch.object(memory, 'chroma_client', client):
            out = memory.add_memory.invoke({'fact': 'owner fact'})
        client.get_or_create_collection.assert_not_called()   # owner never hits guest path
        m.assert_called()                                      # wrote the scratchpad
        self.assertIn('working memory', out.lower())

    def test_guest_search_queries_only_own_collection(self):
        client, col, emb = self._mocks(query_docs=['bob likes tea'])
        with _GuestCtx("bob"), patch.object(memory, 'chroma_client', client), \
             patch.object(memory, 'embeddings', emb):
            out = memory.search_memory.invoke({'query': 'drinks'})
        client.get_or_create_collection.assert_called_once_with(name='mem_bob.nomic-v1.5')
        self.assertIn('bob likes tea', out)

    def test_guest_profile_is_empty(self):
        with _GuestCtx("bob"):
            self.assertEqual(memory.load_profile(), {})


class TestGuestName(unittest.TestCase):
    def test_name_in_context_and_banner(self):
        tok = tenant.set_current_user("alice", "Alice")
        try:
            self.assertEqual(tenant.get_current_name(), "Alice")
            banner = agent_core.build_system_message().content[0]['text']
            self.assertIn("GUEST MODE", banner)
            self.assertIn("Alice", banner)
        finally:
            tenant.reset_current_user(tok)
        self.assertIsNone(tenant.get_current_name())   # cleared after


class TestGuestCommitmentIsolation(unittest.TestCase):
    def setUp(self):
        import tempfile
        from skills import commitment_manager as cm
        self.cm = cm
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False); self.tmp.close()
        self._p = patch.object(cm, "DB_PATH", self.tmp.name); self._p.start()
        cm.init_db()

    def tearDown(self):
        import os
        self._p.stop(); os.unlink(self.tmp.name)

    def test_each_user_sees_only_their_own(self):
        cm = self.cm
        cm.add("owner task", due_date="2026-07-01")              # owner (no context)
        with _GuestCtx("alice"):
            cm.add("alice task", due_date="2026-07-01")
            self.assertEqual([c["description"] for c in cm.get_open_commitments()], ["alice task"])
        with _GuestCtx("bob"):
            self.assertEqual(cm.get_open_commitments(), [])      # bob sees nothing of alice's
        self.assertEqual([c["description"] for c in cm.get_open_commitments()], ["owner task"])

    def test_guest_cannot_complete_owner_commitment(self):
        cm = self.cm
        cid = cm.add("owner only", due_date="2026-07-01")        # owner row
        with _GuestCtx("alice"):
            self.assertIsNone(cm.complete(cid))                  # can't touch owner's
        self.assertEqual(len(cm.get_open_commitments()), 1)      # still open for owner


class TestGuestCalendarLink(unittest.TestCase):
    """Path A: guests get a tap-to-add Google Calendar link — no OAuth, no Google call,
    Aria never touches their calendar credentials."""

    def test_timed_event_link_has_correct_dates_and_title(self):
        from skills.google_calendar import add_to_calendar
        out = add_to_calendar.invoke({"title": "Dinner with Lena", "date_iso": "2026-07-04",
                                      "start_time": "19:00", "end_time": "20:30"})
        self.assertIn("calendar.google.com/calendar/render", out)
        self.assertIn("action=TEMPLATE", out)
        self.assertIn("20260704T190000%2F20260704T203000", out)  # start/end, url-encoded
        self.assertIn("Dinner+with+Lena", out)

    def test_all_day_event_uses_exclusive_end_date(self):
        from skills.google_calendar import add_to_calendar
        out = add_to_calendar.invoke({"title": "Trip", "date_iso": "2026-07-04"})
        self.assertIn("20260704%2F20260705", out)  # all-day end is next day (exclusive)

    def test_bad_date_is_rejected_without_building_a_link(self):
        from skills.google_calendar import add_to_calendar
        out = add_to_calendar.invoke({"title": "x", "date_iso": "07/04/2026"})
        self.assertIn("Error", out)
        self.assertNotIn("http", out)


class TestConfigScopeFailClosed(unittest.TestCase):
    """The run config — not the contextvar — is the reliable tenant carrier across thread
    boundaries. Tools read it via scope_from_config and FAIL CLOSED: a guest call we can't
    attribute refuses rather than falling back to owner data."""

    def _cfg(self, **configurable):
        return {"configurable": configurable}

    def test_guest_without_tenant_refuses(self):
        # guest=True but no tenant id → we can't attribute it → refuse, never serve owner data
        tok, refusal = tenant.scope_from_config(self._cfg(guest=True))
        self.assertIsNone(tok)
        self.assertIsNotNone(refusal)

    def test_owner_call_has_no_tenant_and_no_refusal(self):
        tok, refusal = tenant.scope_from_config(self._cfg())   # owner: no guest, no tenant
        self.assertIsNone(tok)
        self.assertIsNone(refusal)

    def test_guest_with_tenant_scopes_to_that_user(self):
        tok, refusal = tenant.scope_from_config(self._cfg(guest=True, tenant="alice"))
        self.assertIsNone(refusal)
        self.assertEqual(tenant.get_current_user(), "alice")
        tenant.reset_current_user(tok)
        self.assertFalse(tenant.is_guest())

    def test_commitment_tool_refuses_on_unattributed_guest(self):
        from skills import commitment_manager as cm
        # list_commitments via .invoke threads config into the tool; no tenant → refusal,
        # and crucially it never reaches the DB / owner rows.
        with patch.object(cm, "get_open_commitments") as owner_query:
            out = cm.list_commitments.invoke(
                {"include_upcoming_only": False}, config=self._cfg(guest=True))
        self.assertIn("session", out.lower())
        owner_query.assert_not_called()

    def test_memory_tool_refuses_on_unattributed_guest(self):
        out = memory.add_memory.invoke({"fact": "x"}, config={"configurable": {"guest": True}})
        self.assertIn("session", out.lower())


if __name__ == '__main__':
    unittest.main()
