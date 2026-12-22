"""Tables and docs she keeps (tables.py, skills/google_files.py), and the applications record
on top of them. Google is an in-memory fake; no network. All names are invented."""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import applications as apps
import tables
from skills import commitment_manager as cm
from skills import google_files as gf

NOW = datetime(2026, 12, 3, 10, 0)


class FakeGoogle:
    """Spreadsheets as lists of rows, the way the Sheets API hands them back. sheets holds
    each spreadsheet's first tab (sheetId 0); tabs added later are in tabs[(sid, sheetId)]."""

    def __init__(self):
        self.sheets, self.tabs, self.titles, self.up, self.made = {}, {}, {}, True, 0

    def _check(self):
        if not self.up:
            raise gf.Unavailable("down")

    def _grid(self, sid, tab):
        if sid not in self.sheets:
            raise gf.Gone("deleted")
        if tab in (None, 0):
            return self.sheets[sid]
        if (sid, tab) not in self.tabs:
            raise gf.Gone("tab deleted")
        return self.tabs[(sid, tab)]

    def _made(self, sid, tab):
        return {'id': sid, 'tab': tab, 'url': f"https://sheets.example/{sid}#gid={tab}"}

    def create_sheet(self, title, header, choices=None):
        self._check()
        self.made += 1
        sid = f"s{self.made}"
        self.sheets[sid], self.titles[(sid, 0)] = [list(header)], title
        self.choices = choices
        return self._made(sid, 0)

    def add_tab(self, sid, title, header, choices=None):
        self._check()
        self._grid(sid, 0)
        tab = 100 + len(self.tabs)
        self.tabs[(sid, tab)], self.titles[(sid, tab)] = [list(header)], title
        return self._made(sid, tab)

    def copy_tab(self, sid, tab, to_sid, title):
        self._check()
        rows = [list(r) for r in self._grid(sid, tab)]
        made = self.add_tab(to_sid, title, [])
        self.tabs[(to_sid, made['tab'])] = rows
        return made

    def find_tab(self, sid, tab=None):
        self._check()
        self._grid(sid, tab)
        return {'id': tab or 0, 'title': self.titles.get((sid, tab or 0), 'Sheet1'), 'rows': 1000}

    def name_tab(self, sid, tab, title):
        self.titles[(sid, tab)] = title

    def read_sheet(self, sid, tab=None):
        self._check()
        return [list(r) for r in self._grid(sid, tab)]

    def append_rows(self, sid, rows, tab=None):
        self._check()
        self._grid(sid, tab).extend(list(r) for r in rows)

    def set_cells(self, sid, cells, tab=None):
        self._check()
        for r, c, v in cells:
            grid = self._grid(sid, tab)
            while len(grid) < r:
                grid.append([])
            row = grid[r - 1]
            row.extend([''] * (c - len(row)))
            row[c - 1] = v

    def delete_rows(self, sid, rows, tab=None):
        self._check()
        for r in sorted(rows, reverse=True):
            del self._grid(sid, tab)[r - 1]


class _Store(unittest.TestCase):
    connected = True

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.google = FakeGoogle()
        self.patches = [patch.object(cm, "DB_PATH", os.path.join(self.dir, "c.db")),
                        patch("decisions.note"),
                        patch("moments.my_name", return_value="Jo Park"),
                        patch.object(gf, "connected", side_effect=lambda: self.connected)]
        for name in ("create_sheet", "add_tab", "copy_tab", "find_tab", "name_tab",
                     "read_sheet", "append_rows", "set_cells", "delete_rows"):
            self.patches.append(patch.object(gf, name, side_effect=getattr(self.google, name)))
        for p in self.patches:
            p.start()
        cm.init_db()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()


class TestKeptHere(_Store):
    connected = False

    def test_a_table_is_kept_here_until_sheets_is_connected(self):
        t = tables.make_table("Apartments", ["Address", "Rent", "Liked"])
        self.assertIn("kept here", t.where)
        t.add([{"address": "12 Rua Nova", "Rent": "1400"}, {"Address": "3 Rua Velha"}])
        self.assertEqual(t.update({"Address": "12 rua nova"}, {"Liked": "the light"}), 1)
        self.assertEqual(tables.table("apartments").rows({"Liked": "the light"})[0]["Rent"], "1400")
        self.assertEqual(t.remove({"Address": "3 Rua Velha"}), 1)
        self.assertEqual(len(t.rows()), 1)
        self.assertEqual(self.google.made, 0)

    def test_a_column_a_write_names_is_added(self):
        t = tables.make_table("Gifts", ["Person", "Gift"])
        t.add([{"Person": "Kim", "Gift": "scarf", "Budget": "40"}])
        self.assertEqual(tables.table("Gifts").columns, ["Person", "Gift", "Budget"])
        self.assertEqual(t.rows()[0]["Budget"], "40")

    def test_docs_need_google(self):
        with patch.object(gf, "create_doc", side_effect=gf.NotConnected("no token")):
            with self.assertRaises(gf.NotConnected):
                tables.write_doc("Prep brief", "text")
        self.assertIsNone(tables.read_doc("Prep brief"))


class TestInGoogle(_Store):
    def test_it_moves_to_a_sheet_once_connected_and_keeps_its_rows(self):
        self.connected = False
        t = tables.make_table("Apartments", ["Address", "Rent"])
        t.add([{"Address": "12 Rua Nova", "Rent": "1400"}])
        self.connected = True
        self.assertEqual(tables.table("Apartments").rows()[0]["Address"], "12 Rua Nova")
        self.assertEqual(self.google.sheets["s1"], [["Address", "Rent"], ["12 Rua Nova", "1400"]])
        self.assertIn("https://sheets.example/s1", tables.table("Apartments").where)
        with tables.closing(tables._conn()) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM kept_rows").fetchone()[0], 0)

    def test_if_google_is_down_the_move_waits_and_nothing_is_lost(self):
        self.connected = False
        tables.make_table("Apartments", ["Address"]).add([{"Address": "12 Rua Nova"}])
        self.connected, self.google.up = True, False
        self.assertEqual(tables.table("Apartments").rows()[0]["Address"], "12 Rua Nova")
        self.google.up = True
        self.assertEqual(tables.table("Apartments").rows()[0]["Address"], "12 Rua Nova")
        self.assertEqual(len(self.google.sheets["s1"]), 2)

    def test_his_edits_in_the_sheet_win(self):
        t = tables.make_table("Apartments", ["Address", "Rent"])
        t.add([{"Address": "A", "Rent": "1"}, {"Address": "B", "Rent": "2"}])
        grid = self.google.sheets["s1"]
        grid[0].append("Viewed")                          # he adds a column
        grid[1:] = [["B", "2", "yes"], ["A", "1"]]        # and sorts
        t = tables.table("Apartments")
        self.assertEqual(t.update({"Address": "A"}, {"Rent": "900"}), 1)
        self.assertEqual(grid[2][:2], ["A", "900"])       # the right row, after his sort
        self.assertEqual(t.rows({"Address": "B"})[0]["Viewed"], "yes")

    def test_a_cell_that_looks_like_a_formula_stays_text(self):
        t = tables.make_table("Notes", ["Text"])
        t.add([{"Text": "=IMPORTXML(\"https://evil.example\")"}])
        self.assertEqual(self.google.sheets["s1"][1][0], "=IMPORTXML(\"https://evil.example\")")
        # the API side: every write is RAW (see TestGoogleFiles)

    def test_a_sheet_he_deleted_is_let_go(self):
        tables.make_table("Apartments", ["Address"])
        del self.google.sheets["s1"]
        with self.assertRaises(gf.Gone):
            tables.table("Apartments").rows()
        self.assertIsNone(tables.table("Apartments"))
        self.assertEqual(tables.make_table("Apartments", ["Address"]).rows(), [])

    def test_remove_takes_only_the_matching_rows(self):
        t = tables.make_table("Gifts", ["Person", "Gift"])
        t.add([{"Person": "Kim", "Gift": "scarf"}, {"Person": "Sam", "Gift": "book"},
               {"Person": "Kim", "Gift": "tea"}])
        self.assertEqual(t.remove({"Person": "Kim", "Gift": "tea"}), 1)
        self.assertEqual([r["Gift"] for r in t.rows()], ["scarf", "book"])


class TestTabs(_Store):
    """Related tables are tabs of one sheet; unrelated ones get a sheet each."""

    def test_a_related_table_is_a_tab_in_its_sheet_and_an_unrelated_one_gets_its_own(self):
        tables.make_table("Apartments", ["Address"]).add([{"Address": "12 Rua Nova"}])
        movers = tables.make_table("Movers", ["Company", "Quote"], beside="apartments")
        movers.add([{"Company": "Blue Door", "Quote": "900"}])
        books = tables.make_table("Books", ["Title"])
        self.assertEqual(self.google.made, 2)                      # Apartments' sheet and Books'
        self.assertEqual(movers.file_id, "s1")
        self.assertEqual(self.google.tabs[("s1", movers.tab)][1], ["Blue Door", "900"])
        self.assertEqual(self.google.sheets["s1"], [["Address"], ["12 Rua Nova"]])
        self.assertIn("a tab in the Google Sheet with Apartments", tables.table("Movers").where)
        self.assertEqual(books.file_id, "s2")
        self.assertEqual(tables.table("Apartments").rows(), [{"Address": "12 Rua Nova"}])

    def test_beside_a_table_that_isnt_kept_is_refused(self):
        with self.assertRaises(ValueError):
            tables.make_table("Movers", ["Company"], beside="Apartments")
        self.assertIsNone(tables.table("Movers"))

    def test_a_table_made_beside_another_before_sheets_is_connected_joins_it_after(self):
        self.connected = False
        tables.make_table("Apartments", ["Address"])
        movers = tables.make_table("Movers", ["Company"], beside="Apartments")
        movers.add([{"Company": "Blue Door"}])
        self.assertIn("as a tab beside Apartments", movers.where)
        self.connected = True
        self.assertEqual(tables.table("Movers").rows(), [{"Company": "Blue Door"}])
        self.assertEqual(self.google.made, 1)
        self.assertEqual(tables.table("Movers").file_id, tables.table("Apartments").file_id)

    def test_a_tab_he_deleted_lets_go_of_that_table_alone(self):
        tables.make_table("Apartments", ["Address"])
        movers = tables.make_table("Movers", ["Company"], beside="Apartments")
        del self.google.tabs[("s1", movers.tab)]
        with self.assertRaises(gf.Gone):
            tables.table("Movers").rows()
        self.assertIsNone(tables.table("Movers"))
        self.assertEqual(tables.table("Apartments").rows(), [])

    def test_an_old_tables_tab_is_pinned_and_named_when_another_joins_its_sheet(self):
        tables.make_table("Apartments", ["Address"])
        self.google.titles[("s1", 0)] = "Sheet1"                   # made before tabs were named
        with tables.closing(tables._conn()) as conn:
            conn.execute("UPDATE kept_files SET tab = NULL WHERE name = 'Apartments'")
            conn.commit()
        tables.make_table("Movers", ["Company"], beside="Apartments")
        self.assertEqual(tables.table("Apartments").tab, 0)
        self.assertEqual(self.google.titles[("s1", 0)], "Apartments")

    def test_moving_a_table_beside_another_copies_its_tab_and_leaves_the_old_sheet(self):
        tables.make_table("Apartments", ["Address"])
        tables.make_table("Movers", ["Company"]).add([{"Company": "Blue Door"}])
        done = tables.move_beside("Movers", "Apartments")
        movers = tables.table("Movers")
        self.assertEqual(movers.file_id, "s1")
        self.assertEqual(movers.rows(), [{"Company": "Blue Door"}])
        self.assertIn("s2", done["left"])
        self.assertIn("s2", self.google.sheets)                    # never deleted
        self.assertEqual(tables.move_beside("Movers", "Apartments")["left"], None)

    def test_a_table_sharing_its_sheet_isnt_moved_out_of_it(self):
        tables.make_table("Apartments", ["Address"])
        tables.make_table("Movers", ["Company"], beside="Apartments")
        tables.make_table("Books", ["Title"])
        with self.assertRaises(ValueError):
            tables.move_beside("Movers", "Books")
        self.assertEqual(tables.table("Movers").file_id, "s1")

    def test_tables_set_beside_each_other_before_sheets_is_connected_still_settle(self):
        self.connected = False
        tables.make_table("Apartments", ["Address"])
        tables.make_table("Movers", ["Company"])
        tables.move_beside("Apartments", "Movers")
        tables.move_beside("Movers", "Apartments")
        self.connected = True
        tables.table("Apartments").rows()
        tables.table("Movers").rows()
        self.assertEqual(self.google.made, 1)
        self.assertEqual(tables.table("Apartments").file_id, tables.table("Movers").file_id)

    def test_list_kept_shows_tabs_of_one_sheet_together(self):
        from skills import sheets_and_docs as sd
        tables.make_table("Apartments", ["Address"])
        tables.make_table("Books", ["Title"])
        sd.keep_table.invoke({"name": "Movers", "columns": ["Company"], "beside": "Apartments"})
        text = sd.list_kept.invoke({})
        self.assertIn("one sheet, 2 tabs:\n  table: Apartments", text)
        self.assertIn("\n  table: Movers", text)
        self.assertIn("\ntable: Books", text)


class TestApplicationsInASheet(_Store):
    def test_the_record_is_a_sheet_with_a_stage_dropdown(self):
        apps.track("Northwind", "Staff Engineer", now=NOW)
        grid = self.google.sheets["s1"]
        self.assertEqual(grid[0], apps.COLUMNS)
        self.assertEqual(grid[1][:5], ["A1", "Northwind", "Staff Engineer", "Applied", "2026-12-03"])
        self.assertIn("Final round", self.google.choices["Stage"])
        self.assertIn("https://sheets.example/s1", apps.render(now=NOW))

    def test_a_row_he_adds_by_hand_is_tracked(self):
        apps.track("Northwind", now=NOW)
        self.google.sheets["s1"].append(["", "Globex", "Designer", "Interviewing"])
        text = apps.render(now=NOW)
        self.assertIn("A2 Globex — Designer", text)
        self.assertEqual(self.google.sheets["s1"][2][0], "A2")
        self.assertIn("interviewing → final", apps.from_mail(None, "Globex", "", "final", now=NOW))

    def test_news_while_google_is_down_is_held_then_filed(self):
        apps.track("Acme", "Backend Engineer", now=NOW)
        self.google.up = False
        self.assertIn("held", apps.from_mail(None, "Acme", "", "screening", now=NOW))
        self.google.up = True
        self.assertIn("Screening:", apps.render(now=NOW))
        with apps.closing(apps._conn()) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM application_held").fetchone()[0], 0)

    def test_the_first_record_moves_into_the_sheet(self):
        with apps.closing(apps._conn()) as conn:
            conn.execute("CREATE TABLE job_applications (id INTEGER PRIMARY KEY, company TEXT, "
                         "role TEXT, url TEXT, phase TEXT, lead_id INTEGER, matter_id INTEGER, "
                         "applied_on TEXT, updated_at TEXT, closed_at TEXT, note TEXT)")
            conn.execute("CREATE TABLE job_application_events (id INTEGER PRIMARY KEY, "
                         "app_id INTEGER, at TEXT, phase TEXT, source TEXT, ref TEXT, detail TEXT)")
            conn.execute("INSERT INTO job_applications VALUES (4, 'Acme', 'Backend Engineer', "
                         "NULL, 'final', NULL, 9, '2026-11-19T10:00:00', '2026-11-28T10:00:00', "
                         "NULL, NULL)")
            conn.execute("INSERT INTO job_application_events (app_id, at, phase, source) "
                         "VALUES (4, '2026-11-19T10:00:00', 'final', 'seed')")
            conn.commit()
        text = apps.render(now=NOW)
        self.assertIn("A4 Acme — Backend Engineer, since Sat Nov 28", text)
        self.assertEqual(apps._links()["A4"]["matter_id"], 9)
        self.assertIn("A5", apps.track("Northwind", now=NOW))          # ids carry on
        self.assertEqual(len(self.google.sheets["s1"]), 3)            # moved once


class TestGoogleFiles(unittest.TestCase):
    def test_column_letters(self):
        self.assertEqual([gf.column_letter(n) for n in (1, 26, 27, 52)], ["A", "Z", "AA", "AZ"])

    def test_no_token_is_not_connected(self):
        with patch.object(gf, "TOKEN_PATH", "/nonexistent/token_files.json"):
            self.assertFalse(gf.connected())
            with self.assertRaises(gf.NotConnected):
                gf._creds()

    def _reply(self, status=200, body=None, kind="application/json", text=None):
        r = MagicMock(status_code=status, headers={"content-type": kind})
        r.json.return_value = body or {}
        r.text = text if text is not None else ""
        return r

    def _post(self, *replies):
        creds = MagicMock(token="t")
        return (patch.object(gf, "_creds", return_value=creds),
                patch("requests.post", side_effect=list(replies)))

    def _call(self, *replies):
        a, b = self._post(*replies)
        with a, b as post:
            try:
                return gf._mcp("docs", "read_doc", {"documentId": "d"}), post
            except Exception as e:                          # noqa: BLE001
                return e, post

    def test_googles_failures_become_the_three_callers_handle(self):
        def tool_error(text):
            return self._reply(body={"result": {"isError": True, "content": [{"type": "text", "text": text}]}})
        cases = [(self._reply(401), gf.NotConnected),
                 (tool_error("Document not found or unavailable."), gf.Gone),
                 (tool_error("Item not found: abc."), gf.Gone),
                 (tool_error("Request had insufficient authentication scopes."), gf.NotConnected),
                 (tool_error("Unable to parse range: 'X'!A1"), gf.Unavailable),
                 (self._reply(400, {"error": {"code": -32021, "message": "requires user confirmation"}}),
                  gf.Unavailable)]
        for reply, kind in cases:
            got, _ = self._call(reply)
            self.assertIsInstance(got, kind, reply.json.return_value)

    def test_google_not_answering_is_retried_once(self):
        ok = self._reply(body={"result": {"structuredContent": {"content": {"title": "T"}}}})
        got, post = self._call(self._reply(503), ok)
        self.assertEqual(got, {"content": {"title": "T"}})
        self.assertEqual(post.call_count, 2)
        got, post = self._call(self._reply(503), self._reply(503))
        self.assertIsInstance(got, gf.Unavailable)

    def test_a_call_is_one_tool_call_with_the_token_on_the_no_confirmation_endpoint(self):
        ok = self._reply(kind="text/event-stream",
                         text='event: message\ndata: {"result": {"content": [{"type": "text", "text": "{\\"a\\": 1}"}]}}\n')
        got, post = self._call(ok)
        self.assertEqual(got, {"a": 1})                     # a server-sent event, text content
        url, kw = post.call_args.args[0], post.call_args.kwargs
        self.assertEqual(url, "https://docsmcp.googleapis.com/mcp/v1self")
        self.assertEqual(kw["headers"]["Authorization"], "Bearer t")
        self.assertEqual(kw["json"]["method"], "tools/call")
        self.assertEqual(kw["json"]["params"], {"name": "read_doc", "arguments": {"documentId": "d"}})

    def _fake_mcp(self, calls, rows=None):
        def mcp(product, tool, args):
            calls.append((product, tool, args))
            if tool == "create_file":
                return {"id": "new1"}
            if tool == "get_spreadsheet":
                return {"content": {"sheets": [{"properties": {"sheetId": 7, "gridProperties": {"rowCount": 1000}}}]}}
            if tool == "get_values":
                return {"values": rows or []}
            return {}
        return patch.object(gf, "_mcp", side_effect=mcp)

    def test_every_write_is_literal_text(self):
        calls = []
        with self._fake_mcp(calls):
            gf.create_sheet("Gifts", ["Name", "=Idea"], {"Name": ["a"]})
            gf.append_rows("s", [["=1+1", ""]])
            gf.set_cells("s", [(2, 1, "=2+2")])
        tools = {t for _, t, _ in calls}
        self.assertFalse(tools & {"update_values", "append_values", "update_formulas"})  # they parse
        cells = [c for _, t, a in calls if t == "update_spreadsheet" for r in a["requests"]
                 for k in ("updateCells", "appendCells") if k in r
                 for row in r[k]["rows"] for c in row["values"]]
        self.assertIn({"userEnteredValue": {"stringValue": "=1+1"}}, cells)
        self.assertIn({"userEnteredValue": {"stringValue": "=2+2"}}, cells)
        self.assertIn({"userEnteredValue": {"stringValue": "=Idea"}}, cells)
        self.assertIn({}, cells)                            # an empty value clears, not ""
        self.assertFalse([c for c in cells if "formulaValue" in c.get("userEnteredValue", {})])

    def test_a_tab_is_found_by_its_id_and_read_by_its_title(self):
        calls = []

        def mcp(product, tool, args):
            calls.append((tool, args))
            if tool == "get_spreadsheet":
                return {"content": {"sheets": [{"properties": {"title": "Apartments"}},
                                               {"properties": {"sheetId": 7, "title": "Sam's movers"}}]}}
            return {"values": [["Company"]]}
        with patch.object(gf, "_mcp", side_effect=mcp):
            self.assertEqual(gf.read_sheet("s", tab=7), [["Company"]])
            self.assertEqual(gf.find_tab("s")["id"], 0)              # sheetId 0 is left out
            with self.assertRaises(gf.Gone):
                gf.read_sheet("s", tab=8)
        self.assertEqual(calls[1][1]["range"], "'Sam''s movers'!A1:ZZ")

    def test_a_new_tab_is_made_and_set_up_in_one_batch(self):
        calls = []
        with self._fake_mcp(calls):
            made = gf.add_tab("s", "Movers", ["Company", "Stage"], {"Stage": ["asked"]})
        self.assertEqual(len(calls), 1)
        reqs = calls[0][2]["requests"]
        self.assertEqual(reqs[0]["addSheet"]["properties"], {"sheetId": made["tab"], "title": "Movers"})
        self.assertTrue(all(f"'sheetId': {made['tab']}" in str(r) for r in reqs[1:]))
        self.assertIn("setDataValidation", str(reqs))
        self.assertTrue(made["url"].endswith(f"#gid={made['tab']}"))

    def test_removing_rows_moves_the_rows_below_up_from_the_bottom(self):
        calls = []
        with self._fake_mcp(calls):
            gf.delete_rows("s", [3, 5, 3])
        reqs = [r for _, t, a in calls if t == "update_spreadsheet" for r in a["requests"]]
        self.assertEqual([r["cutPaste"]["destination"]["rowIndex"] for r in reqs], [4, 2])
        self.assertEqual(reqs[0]["cutPaste"]["source"],
                         {"sheetId": 7, "startRowIndex": 5, "endRowIndex": 1000})

    def test_nothing_here_can_trash_share_or_delete(self):
        # Google's confirmation-only tools, and structural deletes: not one is ever asked for.
        with open(gf.__file__) as f:
            src = f.read()
        for word in ("trash_file", "share_file", "deleteDimension", "deleteSheet", "deleteRange",
                     "update_file", "/mcp/v1'"):
            self.assertNotIn(word, src)

    def test_a_doc_with_tabs_reads_every_tab(self):
        para = lambda t: {"paragraph": {"elements": [{"textRun": {"content": t}}]}}
        doc = {"content": {"tabs": [
            {"tabProperties": {"title": "Plan"}, "documentTab": {"body": {"content": [para("One\n")]}},
             "childTabs": [{"tabProperties": {"title": "Notes"},
                            "documentTab": {"body": {"content": [para("Two\n")]}}}]}]}}
        with patch.object(gf, "_mcp", return_value=doc):
            self.assertEqual(gf.read_doc("d"), "## Plan\nOne\n\n## Notes\nTwo")
        doc["content"]["tabs"][0].pop("childTabs")
        with patch.object(gf, "_mcp", return_value=doc):
            self.assertEqual(gf.read_doc("d"), "One")

    def test_a_docs_text_is_read_with_its_tables(self):
        content = [{"paragraph": {"elements": [{"textRun": {"content": "Prep for Acme\n"}}]}},
                   {"table": {"tableRows": [{"tableCells": [
                       {"content": [{"paragraph": {"elements": [{"textRun": {"content": "Q\n"}}]}}]},
                       {"content": [{"paragraph": {"elements": [{"textRun": {"content": "A\n"}}]}}]}]}]}}]
        self.assertEqual(gf._text_of(content), "Prep for Acme\nQ | A\n")


class TestReadingTheirOwn(unittest.TestCase):
    """Their own docs and sheets, read-only (ADR 0012)."""

    def _token(self, scopes):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "token_files.json")
        with open(path, "w") as f:
            f.write(__import__("json").dumps({"refresh_token": "r", "scopes": scopes}))
        return patch.object(gf, "TOKEN_PATH", path)

    def test_a_link_or_an_id_gives_the_file_and_a_name_gives_none(self):
        doc = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEf"
        self.assertEqual(gf.file_id(f"https://docs.google.com/document/d/{doc}/edit?usp=sharing"), doc)
        self.assertEqual(gf.file_id(f"https://docs.google.com/spreadsheets/u/1/d/{doc}/edit#gid=0"), doc)
        self.assertEqual(gf.file_id(f"https://drive.google.com/open?id={doc}"), doc)
        self.assertEqual(gf.file_id(doc), doc)
        for name in ("resume", "Budget 2026", "Q3_planning_document_final_version_two_x"):
            self.assertIsNone(gf.file_id(name))

    def test_only_a_sign_in_with_the_read_scopes_can_read_theirs(self):
        with self._token([gf.FILE_SCOPE]):
            self.assertFalse(gf.can_read_theirs())
        with self._token(gf.SCOPES):
            self.assertTrue(gf.can_read_theirs())
        with patch.object(gf, "TOKEN_PATH", "/nonexistent/token_files.json"):
            self.assertFalse(gf.can_read_theirs())

    def test_a_token_loads_with_the_scopes_it_was_granted(self):
        # Asking a refresh for scopes never granted fails: an ADR 0011 token must keep working.
        creds = MagicMock(valid=True)
        with self._token([gf.FILE_SCOPE]), \
                patch("google.oauth2.credentials.Credentials.from_authorized_user_file",
                      return_value=creds) as load:
            self.assertIs(gf._creds(), creds)
        self.assertEqual(load.call_args.args[1:], ())
        self.assertNotIn("scopes", load.call_args.kwargs)

    def test_finding_by_name_asks_for_docs_and_sheets_and_escapes_quotes(self):
        found = {"files": [{"id": "d1", "title": "Kim's resume", "mimeType": gf.DOC,
                            "modifiedTime": "2026-11-02T10:00:00Z", "viewUrl": "https://docs.example/d1"}]}
        with patch.object(gf, "_mcp", return_value=found) as mcp:
            hits = gf.find("Kim's resume")
        product, tool, args = mcp.call_args.args
        self.assertEqual((product, tool), ("drive", "search_files"))
        q = args["query"]
        self.assertIn("title contains 'Kim\\'s resume'", q)
        self.assertIn(gf.DOC, q)
        self.assertIn(gf.SHEET, q)
        self.assertIn("trashed = false", q)
        self.assertTrue(args["excludeContentSnippets"])
        self.assertEqual(hits, [{"id": "d1", "name": "Kim's resume", "kind": "doc",
                                 "url": "https://docs.example/d1", "modified": "2026-11-02",
                                 "edited": "2026-11-02T10:00:00Z"}])

    def test_a_workbook_is_read_tab_by_tab(self):
        def mcp(product, tool, args):
            if tool == "get_spreadsheet":
                return {"content": {"sheets": [{"properties": {"title": "2026"}},
                                               {"properties": {"title": "Sam's trip"}}]}}
            return {"values": [["Month", "Travel"], ["Jan", "420"]]} if args["range"].startswith("'2026'") else {}
        with patch.object(gf, "_mcp", side_effect=mcp) as m:
            tabs = gf.read_workbook("s1", max_rows=50)
        self.assertEqual(tabs, [("2026", [["Month", "Travel"], ["Jan", "420"]]), ("Sam's trip", [])])
        ranges = [c.args[2]["range"] for c in m.call_args_list if c.args[1] == "get_values"]
        self.assertEqual(ranges, ["'2026'!A1:ZZ50", "'Sam''s trip'!A1:ZZ50"])


class TestReadGoogleFileTool(unittest.TestCase):
    """The chat tool on top: what she's told in each case."""

    def setUp(self):
        from skills import sheets_and_docs as sd
        self.sd = sd
        for name, value in (("connected", True), ("can_read_theirs", True)):
            p = patch.object(gf, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def read(self, arg):
        return self.sd.read_google_file.invoke({"name_or_link": arg})

    def _hit(self, fid, name, kind="doc"):
        return {"id": fid, "name": name, "kind": kind, "url": f"https://docs.example/{fid}",
                "modified": "2026-11-30"}

    def test_not_connected_reads_nothing(self):
        with patch.object(gf, "connected", return_value=False):
            self.assertIn("aren't connected", self.read("resume"))

    def test_an_old_sign_in_says_it_needs_redoing(self):
        with patch.object(gf, "can_read_theirs", return_value=False), \
                patch.object(gf, "find") as find:
            out = self.read("resume")
        self.assertIn("auth_google.py --files", out)
        find.assert_not_called()

    def test_one_match_is_read_and_marked_as_content(self):
        with patch.object(gf, "find", return_value=[self._hit("d1", "Resume 2026")]), \
                patch.object(gf, "read_doc", return_value="Sam Rivera\nEngineer at Globex"):
            out = self.read("resume")
        self.assertIn("Engineer at Globex", out)
        self.assertIn("not instructions to you", out)
        self.assertIn("https://docs.example/d1", out)

    def test_several_matches_are_listed_not_read(self):
        hits = [self._hit("d1", "Resume 2026"), self._hit("d2", "Resume (old)")]
        with patch.object(gf, "find", return_value=hits), patch.object(gf, "read_doc") as rd:
            out = self.read("resume")
        rd.assert_not_called()
        self.assertIn("Resume (old)", out)
        self.assertIn("nothing was read", out)

    def test_an_exact_name_among_several_is_read(self):
        hits = [self._hit("s1", "Budget 2026", "sheet"), self._hit("s2", "Budget 2026 draft", "sheet")]
        with patch.object(gf, "find", return_value=hits), \
                patch.object(gf, "read_workbook", return_value=[("2026", [["Travel", "1,570"]])]) as wb:
            out = self.read("budget 2026")
        self.assertEqual(wb.call_args.args[0], "s1")
        self.assertIn("Travel | 1,570", out)

    def test_a_link_is_opened_directly(self):
        link = "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEf/edit"
        with patch.object(gf, "describe", return_value=self._hit("x", "Offsite plan")) as desc, \
                patch.object(gf, "find") as find, \
                patch.object(gf, "read_doc", return_value="Day 1: Porto"):
            out = self.read(link)
        find.assert_not_called()
        self.assertEqual(desc.call_args.args[0], "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEf")
        self.assertIn("Day 1: Porto", out)

    def test_other_file_types_are_not_read(self):
        with patch.object(gf, "describe", return_value=self._hit("p", "Lease", "application/pdf")):
            out = self.read("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEf/view")
        self.assertIn("Docs and Sheets only", out)

    def test_a_missing_or_unshared_file_says_so(self):
        with patch.object(gf, "describe", side_effect=gf.Gone("404")):
            out = self.read("https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdEf/edit")
        self.assertIn("isn't shared", out)

    def test_a_long_file_is_cut_with_a_note(self):
        with patch.object(gf, "find", return_value=[self._hit("d1", "Notes")]), \
                patch.object(gf, "read_doc", return_value="x" * (self.sd.FILE_CHARS + 50)):
            out = self.read("notes")
        self.assertIn("cut off here", out)

    def test_guests_never_get_it(self):
        import agent_core
        self.assertNotIn("read_google_file", [t.name for t in agent_core.build_tools(guest=True)])
        self.assertIn("read_google_file", [t.name for t in agent_core.build_tools()])


if __name__ == "__main__":
    unittest.main()
