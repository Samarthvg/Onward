"""The Apply kit and what the extension reads from the app (kit.py, /api/kit),
and the master resume's PDF the extension attaches.

Run:  python -m unittest tests.test_kit
"""

import http.client
import urllib.parse
import json
import shutil
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import ai
import config
import kit
import resume_tex as rt
import server

MASTER = (Path(__file__).parent / "fixtures" / "history_master.tex").read_text(encoding="utf-8")
EXT = {"Origin": "moz-extension://1234-abcd", "X-Onward-Client": "autofill", "X-Onward-Version": "0.3.0"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jr-kit-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = config.Store(self.tmp / "settings.json", self.tmp)
        config.use(self.store)
        self.addCleanup(config.use, None)


class StoreTests(Base):
    def test_the_newer_copy_wins(self):
        kit.save("answers", {"workAuth": "yes"}, 2000)
        self.assertEqual(kit.save("answers", {"workAuth": "no"}, 1000)["value"], {"workAuth": "yes"})
        self.assertEqual(kit.value("answers"), {"workAuth": "yes"})
        with self.assertRaises(ValueError):
            kit.save("memory", {"mem:x": "not an object"} | {f"mem:{i}": {} for i in range(kit.MAX_MEMORY + 1)}, 1)

    def test_old_answers_in_words_move_out_of_the_profile(self):
        kit.path().parent.mkdir(parents=True, exist_ok=True)
        kit.path().write_text(json.dumps({
            "profile": {"value": {"firstName": "Testy", "workAuth": "F-1 OPT (TEST)", "sponsorship": "Will need H-1B (TEST)"}, "at": 5},
            "answers": {"value": {"sponsorshipText": "Already set (TEST)"}, "at": 3}}), encoding="utf-8")
        st = kit.state()
        self.assertEqual(st["profile"]["value"], {"firstName": "Testy"})
        self.assertEqual(st["answers"]["value"], {"workAuthText": "F-1 OPT (TEST)", "sponsorshipText": "Already set (TEST)"})
        # Written back, so it happens once.
        self.assertNotIn("workAuth", json.loads(kit.path().read_text(encoding="utf-8"))["profile"]["value"])

    def test_city_and_state_split_out_of_the_old_location(self):
        kit.path().parent.mkdir(parents=True, exist_ok=True)
        kit.path().write_text(json.dumps({"profile": {"value": {"firstName": "Testy", "location": "Boston, MA"}, "at": 5}}),
                              encoding="utf-8")
        st = kit.state()["profile"]
        self.assertEqual(st["value"], {"firstName": "Testy", "city": "Boston", "state": "MA"})
        self.assertGreater(st["at"], 5, "newer than the copies the dashboard and extension hold")
        # An older dashboard or extension saving the old field: already split fields win.
        got = kit.save("profile", {"firstName": "Testy", "city": "Cambridge", "state": "MA", "location": "Austin, TX"}, 10)
        self.assertEqual((got["value"]["city"], got["value"].get("location")), ("Cambridge", None))
        self.assertEqual(kit.location(got["value"]), "Cambridge, MA")

    def test_memory_keeps_only_saved_answers(self):
        got = kit.save("memory", {"mem:when can you start": {"q": "When can you start?", "a": "June"},
                                  "use:when can you start": [{"company": "Mock Co"}], "settings": {"autoRun": True}}, 1)
        self.assertEqual(set(got["value"]), {"mem:when can you start", "use:when can you start"})


class ServerBase(Base):
    """The helper on a free port, with its data in a temporary folder."""

    def setUp(self):
        super().setUp()
        (self.tmp / "master.tex").write_text(MASTER, encoding="utf-8")
        self.out = self.tmp / "tailored"
        for name, value in (("STORE", self.store), ("DB_PATH", self.tmp / "jobs.db"), ("MASTER", self.tmp / "master.tex"),
                            ("OUT_DIR", self.out), ("LOG_PATH", self.tmp / "server.log"),
                            # No TeX in these tests.
                            ("warm_master_pdf", lambda path=None: None)):
            p = mock.patch.object(server, name, value)
            p.start()
            self.addCleanup(p.stop)
        server.EXTENSION_SEEN.clear()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        h = {"Host": f"{server.HOST}:{server.PORT}", "Content-Type": "application/json", **(headers or {})}
        conn.request(method, path, json.dumps(body) if body is not None else None, h)
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        return r.status, raw


class EndpointTests(ServerBase):
    def test_only_the_extension_reads_the_kit(self):
        kit.save("profile", {"firstName": "Testy", "lastName": "McTestface", "city": "Boston", "state": "MA"}, 1)
        for headers in ({}, {"Origin": "https://evil.example"}, {"Origin": "moz-extension://1234-abcd"}):
            status, raw = self.request("GET", "/api/kit", headers=headers)
            self.assertEqual(status, 403, headers)
            self.assertNotIn(b"Testy", raw)
        status, raw = self.request("GET", "/api/kit", headers=EXT)
        self.assertEqual(status, 200, raw)
        got = json.loads(raw)
        self.assertEqual(got["profile"]["value"]["firstName"], "Testy")
        self.assertEqual(got["profile"]["value"]["location"], "Boston, MA", "for extensions before 0.3.1")
        self.assertNotIn("location", kit.value("profile"), "served, not stored")
        self.assertEqual(got["draft_backend"], "chatgpt")
        self.assertEqual(got["history"]["work"][0]["company"], rt.history(rt.parse(MASTER))["work"][0]["company"])
        self.assertIsNone(got["resume"], "not compiled yet")

    def test_the_extension_is_seen_and_may_back_up_its_answers(self):
        self.assertIsNone(server.app_payload()["extension"]["seen"])
        self.request("GET", "/api/kit", headers=EXT)
        ext = server.app_payload()["extension"]
        self.assertTrue(ext["seen"])
        self.assertEqual(ext["seen_version"], "0.3.0")
        status, _ = self.request("POST", "/api/state", {"key": "memory", "value": {"mem:x": {"q": "X?", "a": "y"}}, "at": 5}, EXT)
        self.assertEqual(status, 200)
        self.assertEqual(kit.value("memory"), {"mem:x": {"q": "X?", "a": "y"}})
        status, _ = self.request("POST", "/api/state", {"key": "memory", "value": {}, "at": 9},
                                 {"Origin": "https://evil.example", "X-Onward-Client": "autofill"})
        self.assertEqual(status, 403)

    def test_master_pdf_is_cached_by_its_contents(self):
        calls = []

        def compile_pdf(tex, out, **kw):
            calls.append(tex)
            Path(out).write_bytes(b"%PDF-1.4 master (TEST)")
            return 1
        with mock.patch.object(rt, "compile_pdf", compile_pdf):
            first = server.master_pdf(server.MASTER)
            self.assertEqual(server.master_pdf(server.MASTER), first)
            self.assertEqual(len(calls), 1)
            server.MASTER.write_text(MASTER.replace("Example", "Sample"), encoding="utf-8")
            second = server.master_pdf(server.MASTER)
        self.assertNotEqual(first, second)
        self.assertFalse(first.exists(), "the old version's PDF is dropped")
        kit.save("profile", {"firstName": "Testy", "lastName": "McTestface"}, 1)
        status, raw = self.request("GET", "/api/kit", headers=EXT)
        self.assertEqual(json.loads(raw)["resume"]["name"], "Testy_McTestface_Resume.pdf")

    def test_drafts_use_the_apps_model_and_kit(self):
        self.store.update({"tailoring": {"draft_backend": "claude-code"}})
        kit.save("profile", {"firstName": "Testy", "school": "Example State University"}, 1)
        sent = {}
        with mock.patch.object(server, "submit_draft", lambda params: sent.update(params) or "abc123"):
            status, raw = self.request("POST", "/api/answers", {"questions": [{"id": "0", "question": "Why us?"}],
                                                                "profile": {"firstName": "Someone else"}}, EXT)
        self.assertEqual(status, 202, raw)
        self.assertEqual(sent["backend"], "claude-code")
        self.assertEqual(sent["profile"]["firstName"], "Testy", "the app's Apply kit, not what the page sent")


class FirefoxTests(ServerBase):
    """Install in Firefox: the app opens Firefox on the signed add-on it ships with."""

    def setUp(self):
        super().setUp()
        ext = self.tmp / "extension"
        (ext / "web-ext-artifacts").mkdir(parents=True)
        (ext / "web-ext-artifacts" / "onward-autofill-0.3.0.xpi").write_bytes(b"PK signed (TEST)")
        p = mock.patch.object(server, "extension_dir", lambda: ext)
        p.start()
        self.addCleanup(p.stop)
        self.launched = []

    def test_firefox_opens_the_xpi(self):
        with mock.patch.object(server.sys, "platform", "win32"), \
                mock.patch.object(server, "firefox_exe", lambda: r"C:\Firefox\firefox.exe"):
            server.install_in_firefox(self.launched.append)
        exe, target = self.launched[0]
        self.assertEqual(exe, r"C:\Firefox\firefox.exe")
        self.assertTrue(target.startswith("file:") and target.endswith("onward-autofill-0.3.0.xpi"), target)

    def test_no_firefox_or_no_xpi(self):
        with mock.patch.object(server.sys, "platform", "win32"), mock.patch.object(server, "firefox_exe", lambda: None):
            with self.assertRaisesRegex(LookupError, "isn't installed"):
                server.install_in_firefox(self.launched.append)
            # Fails before launching anything.
            status, raw = self.request("POST", "/api/extension/install", {}, {"Origin": f"http://{server.HOST}:{server.PORT}"})
            self.assertEqual(status, 404)
            self.assertIn(b"Firefox isn't installed", raw)
        for f in (self.tmp / "extension" / "web-ext-artifacts").iterdir():
            f.unlink()
        with self.assertRaisesRegex(LookupError, "no signed extension"):
            server.install_in_firefox(self.launched.append)
        self.assertEqual(self.launched, [])

    def test_only_the_dashboard_may_open_firefox(self):
        for headers in ({}, {"Origin": "https://evil.example"}, EXT):
            status, _ = self.request("POST", "/api/extension/install", {}, headers)
            self.assertEqual(status, 403, headers)


class AccountTests(ServerBase):
    """The job sites' account password: saved from the Apply kit into the
    keychain, and given to the extension only for Workday's own sites."""

    DASH = {"Origin": f"http://{server.HOST}:{server.PORT}"}
    PW = "Correct-Horse-9"
    WORKDAY = "https://mockco.wd5.myworkdayjobs.com/en-US/External/login"

    def setUp(self):
        super().setUp()
        from tests.test_ai import FakeKeyring
        self.keyring = FakeKeyring()
        ai.use_keyring(self.keyring)
        self.addCleanup(ai.use_keyring, ai._KEYRING)
        kit.save("profile", {"firstName": "Testy", "email": "testy@example.com"}, 1)

    def account(self, url, headers=EXT):
        return self.request("GET", "/api/account?url=" + urllib.parse.quote(url), headers=headers)

    def test_saved_from_the_dashboard_into_the_keychain(self):
        status, raw = self.request("POST", "/api/account", {"password": "short"}, self.DASH)
        self.assertEqual(status, 400)
        self.assertIn(b"at least 8 characters", raw)
        status, _ = self.request("POST", "/api/account", {"password": self.PW}, EXT)
        self.assertEqual(status, 403, "the extension can't set it")
        status, raw = self.request("POST", "/api/account", {"password": self.PW}, self.DASH)
        self.assertEqual((status, json.loads(raw)), (200, {"saved": True, "where": "keychain"}))
        self.assertIn(self.PW, self.keyring.data.values())
        self.assertNotIn(self.PW, json.dumps(server.app_payload()), "the page only learns that one is saved")
        self.assertNotIn(self.PW, kit.path().read_text(encoding="utf-8"))
        status, raw = self.request("POST", "/api/account", {"password": ""}, self.DASH)
        self.assertEqual(json.loads(raw)["saved"], False)
        self.assertEqual(self.keyring.data, {})

    def test_given_only_to_the_extension_and_only_for_workday(self):
        self.assertEqual(self.account(self.WORKDAY)[0], 404, "nothing saved yet")
        self.request("POST", "/api/account", {"password": self.PW}, self.DASH)
        status, raw = self.account(self.WORKDAY)
        self.assertEqual((status, json.loads(raw)), (200, {"email": "testy@example.com", "password": self.PW}))
        self.assertEqual(self.account("https://mockco.wd1.myworkdaysite.com/recruiting/mockco/login")[0], 200)
        for url in ("https://evil.example/login", "https://myworkdayjobs.com.evil.example/x", "http://mockco.wd5.myworkdayjobs.com/x",
                    "https://job-boards.greenhouse.io/mockco/jobs/1", ""):
            status, raw = self.account(url)
            self.assertEqual(status, 404, url)
            self.assertNotIn(self.PW.encode(), raw)
        for headers in ({}, {"Origin": "https://evil.example"}, self.DASH):
            status, raw = self.account(self.WORKDAY, headers)
            self.assertEqual(status, 403, headers)
            self.assertNotIn(self.PW.encode(), raw)

    def test_workday_password_rules(self):
        self.assertIsNone(server.account_password_problem(self.PW))
        self.assertEqual(server.account_password_problem("alllowercase1!"), "Workday sites ask for a capital letter.")
        self.assertIn("a symbol", server.account_password_problem("NoSymbol123"))


if __name__ == "__main__":
    unittest.main()


class FilledInTests(unittest.TestCase):
    def test_country_from_a_us_state(self):
        import kit
        self.assertEqual(kit.with_country({"city": "Boston", "state": "MA"})["country"], "United States")
        self.assertEqual(kit.with_country({"state": "Massachusetts", "country": ""})["country"], "United States")
        self.assertEqual(kit.with_country({"state": "MA", "country": "Canada"})["country"], "Canada")
        self.assertNotIn("country", kit.with_country({"state": "Ontario"}))

    def test_standard_answers_as_lines(self):
        import tailor
        lines = tailor.standard_answers({"workAuth": "yes", "sponsorFuture": "Yes", "citizen": "no", "relocate": "maybe",
                                         "workAuthText": "F-1 OPT, eligible for STEM extension", "eeoGender": "Male"})
        self.assertEqual(lines, "Legally authorized to work in the US: yes\nWill need visa sponsorship in the future: yes\n"
                                "Work authorization, in their words: F-1 OPT, eligible for STEM extension\nUS citizen: no")
        _, material = tailor.answers_prompt("", {"title": "SWE", "company": "Acme"}, {"city": "Boston"},
                                            [{"id": "0", "kind": "text", "question": "On-site in Reston?"}], "", standard=lines)
        self.assertIn("STANDARD ANSWERS (the applicant's own)\nLegally authorized", material)
        self.assertNotIn("Male", material)


class SalaryTests(unittest.TestCase):
    def test_from_the_postings_range(self):
        import kit
        self.assertEqual(kit.desired_salary(120000, 160000, {"salaryPoint": "low"}), "120000")
        self.assertEqual(kit.desired_salary(120000, 161000, {"salaryPoint": "mid"}), "140000")
        self.assertEqual(kit.desired_salary(120000, 160000, {"salaryPoint": "high"}), "160000")
        self.assertEqual(kit.desired_salary(130000, None, {"salaryPoint": "high"}), "130000", "one end is the range")

    def test_without_a_range(self):
        import kit
        self.assertEqual(kit.desired_salary(None, None, {"salaryPoint": "mid", "salaryFallback": "$110,000"}), "110000")
        self.assertEqual(kit.desired_salary(None, None, {"salaryFallback": "115k"}), "115000")
        self.assertEqual(kit.desired_salary(120000, 160000, {"salaryFallback": "115000"}), "115000", "no point picked: the kit's figure")
        self.assertEqual(kit.desired_salary(None, None, {"salaryPoint": "mid"}), "", "nothing to go on: left for the user")
