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
    """Spreadsheets as lists of rows, the way the Sheets API hands them back."""

    def __init__(self):
        self.sheets, self.up, self.made = {}, True, 0

    def _check(self):
        if not self.up:
            raise gf.Unavailable("down")

    def create_sheet(self, title, header, choices=None):
        self._check()
        self.made += 1
        sid = f"s{self.made}"
        self.sheets[sid] = [list(header)]
        self.choices = choices
        return {'id': sid, 'url': f"https://sheets.example/{sid}"}

    def read_sheet(self, sid):
        self._check()
        if sid not in self.sheets:
            raise gf.Gone("deleted")
        return [list(r) for r in self.sheets[sid]]

    def append_rows(self, sid, rows):
        self._check()
        self.sheets[sid].extend(list(r) for r in rows)

    def set_cells(self, sid, cells):
        self._check()
        for r, c, v in cells:
            grid = self.sheets[sid]
            while len(grid) < r:
                grid.append([])
            row = grid[r - 1]
            row.extend([''] * (c - len(row)))
            row[c - 1] = v

    def delete_rows(self, sid, rows):
        self._check()
        for r in sorted(rows, reverse=True):
            del self.sheets[sid][r - 1]


class _Store(unittest.TestCase):
    connected = True

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.google = FakeGoogle()
        self.patches = [patch.object(cm, "DB_PATH", os.path.join(self.dir, "c.db")),
                        patch("decisions.note"),
                        patch("moments.my_name", return_value="Jo Park"),
                        patch.object(gf, "connected", side_effect=lambda: self.connected)]
        for name in ("create_sheet", "read_sheet", "append_rows", "set_cells", "delete_rows"):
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

    def test_googles_failures_become_the_three_callers_handle(self):
        from googleapiclient.errors import HttpError
        for status, kind in ((404, gf.Gone), (403, gf.NotConnected), (503, gf.Unavailable)):
            req = MagicMock()
            req.execute.side_effect = HttpError(MagicMock(status=status), b"{}")
            with self.assertRaises(kind):
                gf._call(req)

    def test_every_write_is_raw(self):
        service = MagicMock()
        with patch.object(gf, "_service", return_value=service):
            gf.append_rows("s", [["=1+1"]])
            gf.set_cells("s", [(2, 1, "=2+2")])
        values = service.spreadsheets.return_value.values.return_value
        self.assertEqual(values.append.call_args.kwargs["valueInputOption"], "RAW")
        self.assertEqual(values.batchUpdate.call_args.kwargs["body"]["valueInputOption"], "RAW")

    def test_a_docs_text_is_read_with_its_tables(self):
        content = [{"paragraph": {"elements": [{"textRun": {"content": "Prep for Acme\n"}}]}},
                   {"table": {"tableRows": [{"tableCells": [
                       {"content": [{"paragraph": {"elements": [{"textRun": {"content": "Q\n"}}]}}]},
                       {"content": [{"paragraph": {"elements": [{"textRun": {"content": "A\n"}}]}}]}]}]}}]
        self.assertEqual(gf._text_of(content), "Prep for Acme\nQ | A\n")


if __name__ == "__main__":
    unittest.main()
