"""The trial beside the background judges: written down, never acted on, never in the way.

Run: python3 -m unittest discover tests
"""
import json
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import engine
import tenant
import trial

ON = {"ARIA_TRIAL_MODEL": "tinfoil/some-model",
      "ARIA_TRIAL_UNTIL": (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")}


class TrialCase(unittest.TestCase):
    def setUp(self):
        trial._asked.clear()
        if os.path.exists(trial.LOG_PATH):
            os.unlink(trial.LOG_PATH)

    def ask(self, env=None, answer="[]", judge="email-proof"):
        """One judge question through engine.ask, with a model on trial beside it."""
        hers, theirs = MagicMock(), MagicMock()
        hers.invoke.return_value = MagicMock(content='[{"commitment_id": 4}]')
        if isinstance(answer, Exception):
            theirs.invoke.side_effect = answer
        else:
            theirs.invoke.return_value = MagicMock(content=answer)
        with patch.dict(os.environ, ON if env is None else env), \
                patch("llm_router.get_llm", return_value=theirs) as get:
            said = engine.ask(judge, llm=hers, commitments="#4 Send the deck", emails="[]")
            trial._queue.join()
        return said, get, trial.read()


class TestTrial(TrialCase):
    def test_the_same_question_is_answered_and_only_written_down(self):
        said, get, rows = self.ask()
        self.assertEqual(said, '[{"commitment_id": 4}]')            # what she acts on is her own
        self.assertEqual(get.call_args.kwargs["model"], "tinfoil/some-model")
        self.assertEqual((rows[0]["reply"], rows[0]["acted_on"]), ("[]", said))
        self.assertIn("Send the deck", rows[0]["fields"]["commitments"])
        self.assertEqual(os.stat(trial.LOG_PATH).st_mode & 0o777, 0o600)

    def test_a_model_that_fails_changes_nothing(self):
        said, _, rows = self.ask(answer=RuntimeError("down"))
        self.assertEqual(said, '[{"commitment_id": 4}]')
        self.assertIn("down", rows[0]["error"])

    def test_it_is_off_unless_sealed_and_in_date(self):
        for env in ({"ARIA_TRIAL_MODEL": "", "ARIA_TRIAL_UNTIL": ""},
                    dict(ON, ARIA_TRIAL_UNTIL=""),
                    dict(ON, ARIA_TRIAL_UNTIL="2026-01-01"),
                    dict(ON, ARIA_TRIAL_MODEL="qwen/some-model")):
            _, get, rows = self.ask(env)
            self.assertEqual(rows, [], env)
            get.assert_not_called()

    def test_what_a_chat_asked_for_and_a_guests_are_left_out(self):
        with patch.dict(os.environ, ON), patch.object(trial, "_queue") as q:
            trial.put("application-answers", "p", {}, "{}")
            with patch.object(tenant, "is_guest", return_value=True):
                trial.put("email-proof", "p", {}, "[]")
            q.put_nowait.assert_not_called()

    def test_a_day_has_a_limit(self):
        with patch.dict(os.environ, ON), patch.object(trial, "_queue") as q, \
                patch.object(trial, "DAY_LIMIT", 2), patch.object(trial, "_worker", MagicMock()):
            for _ in range(5):
                trial.put("email-proof", "p", {}, "[]")
        self.assertEqual(q.put_nowait.call_count, 2)

    def test_a_full_queue_skips_and_never_raises(self):
        import queue
        full = MagicMock()
        full.put_nowait.side_effect = queue.Full
        with patch.dict(os.environ, ON), patch.object(trial, "_queue", full), \
                patch.object(trial, "_worker", MagicMock()):
            trial.put("email-proof", "p", {}, "[]")


class TestCompare(unittest.TestCase):
    def test_decisions_are_compared_and_not_wording(self):
        def row(judge, hers, theirs):
            return {"at": "2026-12-23T09:00:00", "judge": judge, "acted_on": json.dumps(hers),
                    "reply": theirs if isinstance(theirs, str) else json.dumps(theirs), "seconds": 1}
        table = trial.compare([
            row("reconcile", [{"commitment_id": 4, "evidence": "a"}], [{"commitment_id": "#4", "evidence": "b"}]),
            row("reconcile", [], [{"commitment_id": 4}]),
            row("reconcile", [], "I think none"),
            {"at": "x", "judge": "reconcile", "acted_on": "[]", "error": "down", "seconds": 1},
            row("role-fit", {"fit": 5}, {"fit": 4}),
            row("chase", {"send": False}, {"send": False, "commitment_ids": [1]}),
        ])
        t = table["reconcile"]
        self.assertEqual((t["asked"], t["same"], len(t["differ"]), t["unreadable"], t["failed"]), (4, 1, 1, 1, 1))
        self.assertEqual((table["role-fit"]["same"], table["chase"]["same"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
