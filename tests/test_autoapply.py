"""Auto-apply's decisions (autoapply.py): which job the extension opens, what
it does with each page it fills, and how runs end. No model and no browser:
the queue and the model are fakes.

Run:  python -m unittest tests.test_autoapply
"""

import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import answer_check as ac
import autoapply
import config
import entitlements
import prep
import resume_tex as rt

RECORD = "Software Engineer Intern at Example Labs: built billing APIs in Python and FastAPI on AWS. Skills: Python, Go, SQL."
GOOD = ("I built billing APIs in Python at Example Labs and liked making failures easy to trace. Payments at Plaid "
        "are the same problem at a bigger scale, which is why I applied.")
NOON = datetime(2026, 12, 8, 12, 0).timestamp()


class FakePrep:
    def __init__(self, items):
        self.ready = items

    def items(self, states=("ready",)):
        return list(self.ready)


def item(key, company, score=80, url=None):
    return {"key": key, "company": company, "title": "Software Engineer", "location": "New York, NY", "score": score,
            "apply_url": url or f"https://job-boards.greenhouse.io/{company.lower()}/jobs/{key}"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jr-auto-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = config.Store(self.tmp / "settings.json", self.tmp)
        self.store.update({"autoapply": {"enabled": True}, "queue": {"quiet_start": "23:00", "quiet_end": "06:00"}})
        self.db = self.tmp / "jobs.db"
        conn = self.connect()
        conn.executescript("CREATE TABLE IF NOT EXISTS jobs (key TEXT PRIMARY KEY, company TEXT);")
        conn.close()
        self.prep = FakePrep([item("a", "Plaid"), item("b", "Stripe", 70), item("c", "Lever Co", 90,
                                                                               "https://acme.example/careers/1")])
        self.asked = []
        self.answers = {"fit": {"verdict": "apply", "reasons": ["entry level, Python"]}, "review": {"reviews": []},
                        "rewrite": {"answers": []}}
        self.auto = autoapply.AutoApply(self.connect, self.store, self.prep, self.context, self.ask, lambda: "chatgpt",
                                        log=lambda m: None, has_password=lambda: True)

    def connect(self):
        conn = sqlite3.connect(self.db)
        conn.executescript(prep.SCHEMA + autoapply.SCHEMA)
        return conn

    def context(self, key, job):
        return ac.Context(company=job.get("company") or "Plaid", jd="Plaid hires engineers.", record=RECORD,
                          skills=rt.find_skills(RECORD), others=["Stripe", "Plaid"])

    def ask(self, backend, rules, material, schema, purpose, **kw):
        self.asked.append(purpose)
        return self.answers[purpose], "m", None


class ChoosingTests(Base):
    def test_off_until_turned_on(self):
        self.store.update({"autoapply": {"enabled": False}})
        self.assertEqual(self.auto.next_run(NOON), {"enabled": False})

    def test_a_plan_without_it_is_off(self):
        with mock.patch.object(entitlements, "FREE_FOR_ALL", False):
            self.assertEqual(self.auto.next_run(NOON), {"enabled": False})

    def test_the_best_read_job_on_a_site_the_extension_fills(self):
        self.assertEqual(self.auto.fit_check(), 2, "the unsupported site isn't read at all")
        run = self.auto.next_run(NOON)
        self.assertEqual((run["key"], run["mode"], run["attest"]), ("a", "dry", False))
        self.assertEqual(self.auto.next_run(NOON)["wait"], "another application is open", "one at a time")

    def test_a_job_not_read_yet_waits(self):
        self.assertEqual(self.auto.next_run(NOON)["wait"], "nothing ready to apply to")

    def test_the_fit_check_knows_where_they_live(self):
        seen = []
        self.ask = lambda backend, rules, material, schema, purpose, **kw: (seen.append(material), (self.answers[purpose], "m", None))[1]
        self.auto = autoapply.AutoApply(self.connect, self.store, self.prep, self.context, self.ask, lambda: "chatgpt",
                                        log=lambda m: None, applicant=lambda: "Lives in: Boston, MA, United States\nUS citizen: no")
        self.auto.fit_check(limit=1)
        self.assertIn("ABOUT THE APPLICANT\nLives in: Boston, MA, United States\nUS citizen: no", seen[0])

    def test_workday_runs_open_the_form_itself(self):
        wd = "https://nike.wd1.myworkdayjobs.com/en-US/nke/job/Beaverton/Software-Engineer-I_R-1/apply"
        self.assertEqual(autoapply.form_url(wd), wd + "/applyManually")
        self.assertEqual(autoapply.form_url(wd + "/?source=x"), wd + "/applyManually?source=x")
        posting = "https://amat.wd1.myworkdayjobs.com/External/job/Santa-ClaraCA/Software-Engineer_R2635328-1"
        self.assertEqual(autoapply.form_url(posting), posting + "/apply/applyManually")
        self.assertEqual(autoapply.form_url(posting + "/?q=1"), posting + "/apply/applyManually?q=1")
        for same in (wd + "/applyManually", "https://job-boards.greenhouse.io/acme/jobs/1/apply",
                     "https://acme.wd5.myworkdayjobs.com/External", wd + "/useMyLastApplication",
                     "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/job/Boston/Engineer_R2"):
            self.assertEqual(autoapply.form_url(same), same)

    def test_skipped_and_unsure_postings(self):
        self.answers["fit"] = {"verdict": "skip", "reasons": ["needs 5 years"]}
        self.auto.fit_check()
        self.assertEqual(self.auto.next_run(NOON)["wait"], "nothing ready to apply to")
        self.assertEqual(self.auto.activity(now=NOON)["runs"], [], "skipped postings aren't listed")
        conn = self.auto.connect()
        try:
            state, reasons = conn.execute("SELECT state, reasons FROM autoapply_runs").fetchone()
        finally:
            conn.close()
        self.assertEqual(state, "skipped", "but they're kept, so they aren't tried again")
        self.assertIn("needs 5 years", reasons)

    def test_quiet_hours_and_the_daily_cap(self):
        self.auto.fit_check()
        night = datetime(2026, 12, 8, 23, 30).timestamp()
        self.assertEqual(self.auto.next_run(night)["wait"], "quiet hours")
        self.store.update({"autoapply": {"daily_cap": 1}})
        run = self.auto.next_run(NOON)
        self.auto.result(run["run_id"], "stopped")
        self.assertEqual(self.auto.next_run(NOON)["wait"], "today's limit reached")

    def test_one_application_per_company_in_the_gap(self):
        conn = self.connect()
        with conn:
            conn.execute("INSERT INTO jobs VALUES ('old', 'Plaid Inc.')")
            conn.execute("INSERT INTO prep (job_key, state, created, updated, applied) VALUES ('old', 'applied', ?, ?, ?)",
                         (NOON, NOON, NOON - 5 * 86400))
        conn.close()
        self.auto.fit_check()
        self.assertEqual(self.auto.next_run(NOON)["key"], "b", "Plaid was applied to 5 days ago")

    def test_a_run_that_stops_reporting_times_out(self):
        self.auto.fit_check()
        run = self.auto.next_run(NOON)
        later = NOON + autoapply.STALE + 60         # outside quiet hours whatever the real clock says
        again = self.auto.next_run(later)
        self.assertEqual(again["key"], "a", "a job whose run stopped gets one more try")
        states = {r["run_id"]: r["state"] for r in self.auto.activity(now=later)["runs"]}
        self.assertEqual(states[run["run_id"]], "timeout")
        self.assertEqual(self.auto.next_run(later + autoapply.STALE + 60)["key"], "b", "then it's left to you")


class ReportTests(Base):
    def open_run(self):
        self.auto.fit_check()
        return self.auto.next_run(NOON)["run_id"]

    def field(self, label, value, source="ai", kind="textarea"):
        return {"label": label, "value": value, "source": source, "kind": kind, "required": True}

    def test_a_clean_page_goes_on_and_the_last_one_stops_in_a_dry_run(self):
        rid = self.open_run()
        self.assertEqual(self.auto.report(rid, {"step": 1, "fields": [self.field("First name", "Sam", "kit", "text")]})["action"], "next")
        got = self.auto.report(rid, {"step": 2, "final": True, "fields": [self.field("Why Plaid?", GOOD)]})
        self.assertEqual(got["action"], "stop")
        self.assertEqual(self.asked.count("review"), 1)

    def test_live_mode_submits_the_last_page(self):
        self.store.update({"autoapply": {"live": True}})
        rid = self.open_run()
        self.assertEqual(self.auto.report(rid, {"step": 1, "final": True, "fields": []})["action"], "submit")

    def test_captcha_errors_and_questions_only_the_user_can_answer_hold(self):
        for data, says in (({"captcha": True}, "CAPTCHA"), ({"errors": ["Phone is required"]}, "errors"),
                           ({"needs": [{"label": "Signature", "required": True}]}, "only you can answer"),
                           ({"account": "verify"}, "confirm your email")):
            self.setUp()
            rid = self.open_run()
            got = self.auto.report(rid, {"step": 1, **data})
            self.assertEqual(got["action"], "hold", data)
            self.assertTrue(any(says in r for r in got["reasons"]), got)

    def test_an_answer_naming_another_company_is_rewritten_then_put_in(self):
        rid = self.open_run()
        bad = GOOD.replace("Payments at Plaid", "Payments at Stripe")
        self.answers["rewrite"] = {"answers": [{"id": "0", "answer": GOOD}]}
        got = self.auto.report(rid, {"step": 1, "final": True, "fields": [self.field("Why Plaid?", bad)]})
        self.assertEqual(got, {"action": "revise", "answers": [{"label": "Why Plaid?", "value": GOOD}], "reasons": []})
        # The extension puts it in and reports again: it passed, so it isn't checked a second time.
        self.asked.clear()
        got = self.auto.report(rid, {"step": 1, "final": True, "fields": [self.field("Why Plaid?", GOOD)]})
        self.assertEqual((got["action"], self.asked), ("stop", []))

    def test_an_answer_that_still_fails_holds(self):
        rid = self.open_run()
        bad = GOOD.replace("Payments at Plaid", "Payments at Stripe")
        self.answers["rewrite"] = {"answers": [{"id": "0", "answer": bad}]}
        got = self.auto.report(rid, {"step": 1, "final": True, "fields": [self.field("Why Plaid?", bad)]})
        self.assertEqual(got["action"], "hold")
        self.assertIn("Stripe", got["reasons"][0])
        run = self.auto.activity(now=NOON)["runs"][0]
        self.assertEqual((run["state"], run["answers"][0]["label"]), ("held", "Why Plaid?"))

    def test_steps_are_named_as_the_extension_names_them(self):
        # The extension names a step by its page ("Application", "My Experience"), and fields' limits can be odd.
        rid = self.open_run()
        got = self.auto.report(rid, {"step": "My Experience", "fields": [{**self.field("Why Plaid?", GOOD), "max_chars": "lots"}]})
        self.assertEqual(got["action"], "next")
        run = self.auto.activity(now=NOON)["runs"][0]
        self.assertEqual((run["step"], run["pages"][0]["step"]), (1, "My Experience"))

    def test_kit_values_arent_sent_to_the_checks(self):
        rid = self.open_run()
        self.auto.report(rid, {"step": 1, "fields": [self.field("Email", "sam@example.com", "kit", "email")]})
        self.assertNotIn("review", self.asked)

    def test_account_pages(self):
        rid = self.open_run()
        self.assertEqual(self.auto.report(rid, {"step": 1, "account": "create"})["action"], "next")
        self.store.update({"autoapply": {"accounts": False}})
        rid2 = self.auto.report(rid, {"step": 2, "account": "signin"})
        self.assertEqual(rid2["action"], "hold")

    def test_a_held_run_keeps_one_reason(self):
        rid = self.open_run()
        got = self.auto.report(rid, {"step": "Application", "captcha": True})
        self.auto.result(rid, "held", got["reasons"][0])
        self.assertEqual(self.auto.activity(now=NOON)["runs"][0]["reasons"], got["reasons"])

    def test_try_again(self):
        rid = self.open_run()
        key = self.auto.activity(now=NOON)["runs"][0]["job_key"]
        self.auto.result(rid, "held", "a CAPTCHA")
        self.assertNotEqual(self.auto.next_run(NOON).get("key"), key, "a held job isn't picked again on its own")
        self.assertEqual(self.auto.retry("nope"), 0)
        self.assertEqual(self.auto.retry(rid), 1)
        self.assertEqual(self.auto.retry(rid), 0, "only once")
        self.assertNotIn(rid, [r["run_id"] for r in self.auto.activity(now=NOON)["runs"]])

    def test_try_again_reads_an_unsure_posting_again(self):
        self.answers["fit"] = {"verdict": "unsure", "reasons": ["residence unclear"]}
        self.auto.fit_check()
        self.auto.next_run(NOON)
        held = [r for r in self.auto.activity(now=NOON)["runs"] if r["state"] == "held"]
        self.assertTrue(held)
        self.assertEqual(self.auto.retry(), len(held), "with no run, every held one")
        self.answers["fit"] = {"verdict": "apply", "reasons": ["relocates"]}
        self.asked.clear()
        self.auto.fit_check()
        self.assertIn("fit", self.asked, "the posting is read again")
        self.assertIn(self.auto.next_run(NOON)["key"], {r["job_key"] for r in held})

    def test_results(self):
        rid = self.open_run()
        self.assertTrue(self.auto.result(rid, "unconfirmed"))
        run = self.auto.activity(now=NOON)["runs"][0]
        self.assertEqual(run["state"], "unconfirmed")
        self.assertIn("no confirmation", run["reasons"][-1])
        self.assertFalse(self.auto.result("nope", "confirmed"))
        self.assertEqual(self.auto.report(rid, {"step": 3})["action"], "hold", "a finished run takes no more pages")


class SettingsTests(unittest.TestCase):
    def test_needs_the_claim_checks(self):
        s = config.defaults()
        s["tailoring"]["check_claims"] = False
        self.assertIn("claim checks", autoapply.can_enable(s))
        s["tailoring"]["check_claims"] = True
        self.assertIsNone(autoapply.can_enable(s))
        with mock.patch.object(entitlements, "FREE_FOR_ALL", False):
            self.assertIn("plan", autoapply.can_enable(s))

    def test_defaults(self):
        d = config.defaults()["autoapply"]
        self.assertEqual((d["enabled"], d["live"], d["daily_cap"], d["attest"]), (False, False, 15, False))
        self.assertEqual(entitlements.payload()["auto_apply"], {"allowed": True, "plan": "pro", "free_for_now": True})

    def test_supported_sites(self):
        self.assertTrue(autoapply.supported("https://acme.wd5.myworkdayjobs.com/en-US/External/job/x"))
        self.assertTrue(autoapply.supported("https://jobs.ashbyhq.com/acme/1"))
        self.assertFalse(autoapply.supported("https://apply.workable.com/acme/j/ABC"))


if __name__ == "__main__":
    unittest.main()
