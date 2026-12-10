"""Runs the extension in real Firefox (temporary add-on via Selenium) against
the mocks, served from a local web server. Firefox can't reroute the ATS host
names the way Playwright does, so a temporary copy of the extension also
matches the local server; the extension recognizes each form by its markup.

Run:  python extension/test/firefox_mocks.py          mocks (after node build-mocks.mjs)
      python extension/test/firefox_mocks.py --live   read-only on live forms
"""
import base64
import functools
import http.server
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.support.ui import WebDriverWait

HERE = Path(__file__).resolve().parent
EXT = HERE.parent
DIST = HERE / "mocks" / "dist"
PORT = 8781
ADDON_ID = "onward-autofill@samarthvg.github.io"
UUID = "4f1d3a52-6c1e-4d7b-9a0e-1b2c3d4e5f60"
FIREFOX = r"C:\Program Files\Mozilla Firefox\firefox.exe"

PROFILE = json.loads((HERE / "fixtures" / "fake-profile.json").read_text(encoding="utf-8"))
RESUME = (HERE / "fixtures" / "fake-resume.pdf").read_bytes()
RESUME_STATE = f"fake-resume.pdf:{len(RESUME)}"

# Read-only live checks: an open posting picked today from the boards in fixtures/live-boards.json
# (live-boards.mjs does the same for the Chromium run), so a closed posting never breaks them.
ENGINEERING = re.compile(r"engineer|developer", re.I)
BOARD_APIS = {
    "greenhouse": (lambda b: f"https://boards-api.greenhouse.io/v1/boards/{b}/jobs",
                   lambda d: [(str(j["id"]), j.get("title") or "") for j in d.get("jobs", [])],
                   lambda b, i: f"https://job-boards.greenhouse.io/{b}/jobs/{i}"),
    "greenhouse-embed": (lambda b: f"https://boards-api.greenhouse.io/v1/boards/{b}/jobs",
                         lambda d: [(str(j["id"]), j.get("title") or "") for j in d.get("jobs", [])],
                         lambda b, i: f"https://job-boards.greenhouse.io/embed/job_app?for={b}&token={i}"),
    "lever": (lambda b: f"https://api.lever.co/v0/postings/{b}?mode=json",
              lambda d: [(j["id"], j.get("text") or "") for j in (d if isinstance(d, list) else [])],
              lambda b, i: f"https://jobs.lever.co/{b}/{i}/apply"),
    "ashby": (lambda b: f"https://api.ashbyhq.com/posting-api/job-board/{b}",
              lambda d: [(j["id"], j.get("title") or "") for j in d.get("jobs", []) if j.get("isListed", True) is not False],
              lambda b, i: f"https://jobs.ashbyhq.com/{b}/{i}/application"),
}


def open_posting(entry):
    """The first open posting on the entry's boards, an engineering one when there is one."""
    api, jobs_of, url_of = BOARD_APIS[entry["ats"]]
    tried = []
    for board in entry["boards"]:
        try:
            req = urllib.request.Request(api(board), headers={"Accept": "application/json", "User-Agent": "onward-autofill-tests"})
            with urllib.request.urlopen(req, timeout=30) as res:
                jobs = [j for j in jobs_of(json.load(res)) if j[0]]
        except Exception as e:  # a board that moved or is down: try the next one
            tried.append(f"{board}: {e}")
            continue
        if not jobs:
            tried.append(f"{board}: no open postings")
            continue
        job = next((j for j in jobs if ENGINEERING.search(j[1])), jobs[0])
        return url_of(board, job[0])
    raise RuntimeError(f"No open posting for {entry['name']} ({'; '.join(tried)})")


def live_pages():
    pages = json.loads((HERE / "fixtures" / "live-boards.json").read_text(encoding="utf-8"))["pages"]
    return [p for p in pages if p.get("firefox", True)]

failures = 0


def check(name, cond, detail=""):
    global failures
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  {detail}"))
    failures += not cond


def expect_state(name, state, want):
    for k, v in want.items():
        check(f"{name}: {k}", state.get(k) == v, f"got {state.get(k)!r}, want {v!r}")


def serve():
    (DIST / "embed-local.html").write_text(
        f'<!doctype html><html><head><meta charset="utf-8"><title>Careers at Mock Co</title></head><body><h1>Careers</h1>'
        f'<iframe id="grnhse_iframe" src="http://localhost:{PORT}/greenhouse.html" width="100%" height="2600" style="border:0"></iframe></body></html>',
        encoding="utf-8")
    (DIST / "seed.html").write_text("<!doctype html><title>seed</title>", encoding="utf-8")
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    handler = functools.partial(Quiet, directory=str(DIST))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def fake_helper():
    """Stands in for the Onward app on its port, so the extension never reaches
    the real one: work history from the fixture resume, nothing else."""
    sys.path.insert(0, str(EXT.parent))
    import resume_tex as rt
    master = (EXT.parent / "tests" / "fixtures" / "history_master.tex").read_text(encoding="utf-8")
    history = json.dumps(rt.history(rt.parse(master))).encode()

    class Helper(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def answer(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/api/resume/entries"):
                return self.answer(200, history)
            self.answer(404, b'{"error":"not in this test"}')

        do_POST = do_GET

    class Exclusive(http.server.ThreadingHTTPServer):
        allow_reuse_address = False     # on Windows, reuse would let two servers share the port

    try:
        httpd = Exclusive(("127.0.0.1", HELPER_PORT), Helper)
    except OSError:
        sys.exit(f"Something is using port {HELPER_PORT}. Free it, then run this again.")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


HELPER_PORT = 8796      # the stand-in app's port; the real one (8765) is never used


def test_copy() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="jr-ff-"))
    dst = tmp / "ext"
    shutil.copytree(EXT, dst, ignore=shutil.ignore_patterns("test", "web-ext-artifacts"))
    m = json.loads((dst / "manifest.json").read_text(encoding="utf-8"))
    local = ["http://127.0.0.1/*", "http://localhost/*"]   # Firefox match patterns take no port
    m["host_permissions"] += local
    m["content_scripts"][0]["matches"] += local
    # Test copy only: lets the test seed extension storage from a local page,
    # since Marionette can't script extension pages.
    m["content_scripts"].append({"matches": local, "js": ["test-seed.js"], "run_at": "document_start"})
    (dst / "test-seed.js").write_text("""
      window.addEventListener("message", (e) => {
        if (e.source !== window || !e.data || !e.data.__jrSeed) return;
        browser.storage.local.clear().then(() => browser.storage.local.set(e.data.__jrSeed))
          .then(() => document.documentElement.setAttribute("data-jr-seeded", "ok"),
                (err) => document.documentElement.setAttribute("data-jr-seeded", String(err)));
      });
    """, encoding="utf-8")
    (dst / "manifest.json").write_text(json.dumps(m, indent=1), encoding="utf-8")
    # The copy talks to the stand-in app on its own port, so a running Onward is never reached.
    bg = dst / "src" / "background.js"
    src = bg.read_text(encoding="utf-8")
    real = 'const HELPER = "http://127.0.0.1:8765";'
    assert real in src, "background.js no longer names the app's address as the test expects"
    bg.write_text(src.replace(real, f'const HELPER = "http://127.0.0.1:{HELPER_PORT}";'), encoding="utf-8")
    return dst


def main():
    httpd = serve()
    helper = fake_helper()
    ext = test_copy()
    opts = Options()
    opts.binary_location = FIREFOX
    if "--headed" not in sys.argv:
        opts.add_argument("-headless")
    opts.set_preference("extensions.webextensions.uuids", json.dumps({ADDON_ID: UUID}))
    driver = webdriver.Firefox(options=opts)
    driver.set_window_size(1280, 1000)
    try:
        driver.install_addon(str(ext), temporary=True)
        print("Firefox", driver.capabilities.get("browserVersion"), "- extension installed temporarily")
        time.sleep(1)
        # The extension opens its options page on install, reusing the blank tab.
        handles = driver.window_handles
        driver.switch_to.new_window("tab")
        for h in handles:
            driver.switch_to.window(h)
            driver.close()
        driver.switch_to.window(driver.window_handles[0])

        def seed(extra=None):
            # The extension's stored copy of what the app sends, from the fake profile.
            extra = dict(extra or {})
            resume = extra.pop("resume", True)
            kit = {"profile": {"value": PROFILE["profile"], "at": 1}, "answers": {"value": PROFILE["answers"], "at": 1},
                   "resume": {"name": "fake-resume.pdf", "data": base64.b64encode(RESUME).decode()} if resume else None,
                   "history": None, "draft_backend": "chatgpt", "memory": None, "fetched": time.time() * 1000 + 3600_000}
            data = {"settings": PROFILE["settings"], "kit": kit, "memorySynced": True, **extra}
            driver.get(f"http://127.0.0.1:{PORT}/seed.html")
            WebDriverWait(driver, 10).until(lambda d: d.execute_script("return document.readyState") == "complete")
            driver.execute_script("window.postMessage({__jrSeed: arguments[0]}, '*')", data)
            ok = WebDriverWait(driver, 10).until(lambda d: d.execute_script("return document.documentElement.getAttribute('data-jr-seeded')"))
            check("storage seeded", ok == "ok", ok)

        def fill(frame=None):
            host = WebDriverWait(driver, 15).until(lambda d: d.find_element(By.CSS_SELECTOR, "#onward-autofill"))
            root = host.shadow_root
            WebDriverWait(driver, 10).until(lambda d: root.find_elements(By.CSS_SELECTOR, "button.launch, header button.primary"))
            root.find_elements(By.CSS_SELECTOR, "button.launch, header button.primary")[0].click()
            # The panel re-renders while filling, so read it fresh each time.
            read = "const h = document.querySelector('#onward-autofill'); const n = h && h.shadowRoot.querySelector(arguments[0]); return n ? n.innerText : '';"
            WebDriverWait(driver, 40).until(lambda d: d.execute_script(read, ".status").startswith("Filled "))
            return driver.execute_script(read, ".panel")

        state = lambda: driver.execute_script("return window.__mockState()")

        if "--live" in sys.argv:
            # Read-only on real forms: fake details, no resume, never submitted.
            for entry in live_pages():
                name, want = entry["name"], entry["want"]
                try:
                    url = open_posting(entry)
                except RuntimeError as e:
                    check(name, False, str(e))
                    continue
                print("- live", name, url)
                seed({"resume": None})
                driver.get(url)
                text = fill()
                for sel, v in want.items():
                    got = driver.execute_script("const e = document.querySelector(arguments[0]); return e ? e.value : null", sel)
                    check(f"{name} {sel}", got == v, f"got {got!r}")
                print("    " + next((l for l in text.splitlines() if l.startswith("Filled ")), ""))
            return finish()

        print("- greenhouse")
        seed()
        driver.get(f"http://127.0.0.1:{PORT}/greenhouse.html")
        text = fill()
        expect_state("greenhouse", state(), {
            "first_name": "Testy", "last_name": "McTestface", "email": "testy.mctestface@example.com", "country": "United States",
            "phone": "555-0100", "location": "Boston, Massachusetts, United States", "resume": RESUME_STATE, "cover_letter": "",
            "question_1": "https://www.linkedin.com/in/testy-mctestface-example", "question_3": "LinkedIn", "question_4": "Yes",
            "question_5": "Yes", "question_6": None, "school--0": "Example State University", "degree--0": "Master's Degree",
            "4024620002": "Decline To Self Identify", "4024625002": ["Decline To Self Identify"], "4024621002": None, "consent": False})
        check("greenhouse: nothing submitted", driver.execute_script("return window.__submitted") == 0)
        check("greenhouse: hybrid question left for the user", "Do you acknowledge" in text)

        print("- greenhouse memory")
        driver.find_element(By.ID, "question_8").send_keys("Two weeks after an offer")
        time.sleep(1.6)
        driver.refresh()
        fill()
        expect_state("memory", state(), {"question_8": "Two weeks after an offer"})

        print("- greenhouse in a cross-origin iframe")
        seed()
        driver.get(f"http://127.0.0.1:{PORT}/embed-local.html")
        driver.switch_to.frame(driver.find_element(By.ID, "grnhse_iframe"))
        fill()
        expect_state("embed", state(), {"first_name": "Testy", "resume": RESUME_STATE, "question_5": "Yes"})
        driver.switch_to.default_content()

        print("- lever")
        driver.get(f"http://127.0.0.1:{PORT}/lever.html")
        fill()
        expect_state("lever", state(), {
            "resume": RESUME_STATE, "name": "Testy McTestface", "email": "testy.mctestface@example.com", "org": "Example Test Corp",
            "urls[LinkedIn]": "https://www.linkedin.com/in/testy-mctestface-example", "cards[a][field0]": "No", "cards[a][field1]": "Yes",
            "eeo[gender]": "Decline to self-identify", "eeo[veteran]": "Decline to self-identify"})
        check("lever: nothing submitted", driver.execute_script("return window.__submitted") == 0)

        print("- ashby")
        driver.get(f"http://127.0.0.1:{PORT}/ashby.html")
        fill()
        expect_state("ashby", state(), {
            "_systemfield_name": "Testy McTestface", "_systemfield_resume": RESUME_STATE, "cadd1ed8": "555-0100",
            "_systemfield_location": "Boston, Massachusetts, United States", "086af02e": "yes", "56f07ce0": None,
            "eeo_gender": "Decline to self-identify"})
        check("ashby: autofill pane untouched", state().get("autofillPane") is None)

        print("- workday")
        driver.get(f"http://127.0.0.1:{PORT}/workday.html")
        fill()
        expect_state("workday 1", state(), {
            "source--source": ["LinkedIn"], "country--country": "United States of America", "name--legalName--firstName": "Testy",
            "name--legalName--lastName": "McTestface", "address--city": "Boston", "phoneNumber--phoneNumber": "555-0100",
            "address--addressLine1": "1 Test Street", "address--countryRegion": "Massachusetts",
            "phoneNumber--phoneType": "Mobile", "phoneNumber--countryPhoneCode": ["United States of America (+1)"]})
        check("workday: no search list left open",
              not driver.execute_script("return document.querySelector(\"[data-automation-id='activeListContainer']\")"))
        check("workday: no navigation by the extension", driver.execute_script("return window.__navClicks") == 0)
        driver.find_element(By.CSS_SELECTOR, "[data-automation-id='bottom-navigation-next-button']").click()
        time.sleep(1.2)
        fill()
        expect_state("workday 2", state(), {"resume": RESUME_STATE, "webAddress-1--url": "https://testy.example.com"})
        check("workday: only the test's own Next click", driver.execute_script("return window.__navClicks") == 1)
        return finish()
    finally:
        driver.quit()
        httpd.shutdown()
        helper.shutdown()
        shutil.rmtree(ext.parent, ignore_errors=True)
        (DIST / "embed-local.html").unlink(missing_ok=True)
        (DIST / "seed.html").unlink(missing_ok=True)


def finish():
    print("all passed" if not failures else f"{failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
