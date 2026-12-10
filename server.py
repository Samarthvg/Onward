"""Local helper for the dashboard: serves it at http://127.0.0.1:8765 and runs
resume tailoring jobs in the background. It also drafts answers to
application questions for the Onward Autofill browser extension, and
keeps the apply queue (prep.py): new jobs that match well get a tailored
resume and drafted answers before the user opens them.

Only this machine can reach it (bound to 127.0.0.1), and every write request
must come from the dashboard's own origin (or, for drafts, from the
extension), so other websites open in the same browser can't trigger
tailoring or read your resume.

Run:  pythonw server.py      (just the helper; app.py runs it with the tray and the scheduler)
"""

from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import ai
import answer_check
import autoapply
import appinfo
import ats
import config
import entitlements
import filters
import kit
import prep
import pricing
import radar
import facts
import resume_edit
import resume_import
import resume_tex as rt
import scheduler
import tailor
import texengine
import undo

HOST, PORT = appinfo.HOST, appinfo.PORT
ORIGINS = {f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"}
STORE = config.store()
DASHBOARD = STORE.path_for("dashboard")
LOADING_PAGE = (radar.ROOT / "loading.html").read_text(encoding="utf-8")     # while the dashboard is rebuilt
RESUME_DIR = STORE.path_for("resume_dir")
MASTER = RESUME_DIR / "master.tex"
FACTS = RESUME_DIR / facts.FILE
OUT_DIR = RESUME_DIR / "tailored"
DB_PATH = STORE.path_for("db")
LOG_PATH = STORE.path_for("logs_dir") / "server.log"
MAX_BODY = 2 * 1024 * 1024
FILE_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.(pdf|tex)$")
# Browser extensions' own pages; websites can't send these origins. The
# extension also sends X-Onward-Client, which no website can add without a
# CORS preflight, and this server never answers preflights.
EXT_ORIGIN = re.compile(r"^(moz|chrome)-extension://[A-Za-z0-9-]+$")
EXT_CLIENT = "autofill"

EXECUTOR = ThreadPoolExecutor(max_workers=2)
# Saving an edit is one or two compiles: it doesn't wait behind tailoring runs.
EDIT_EXECUTOR = ThreadPoolExecutor(max_workers=1)
# Links pasted to add companies, looked up a few at a time (each host keeps
# its own pace in radar.HostGate, so different sites run side by side).
LOOKUP_EXECUTOR = ThreadPoolExecutor(max_workers=4)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()

HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS tailored (
    id         TEXT PRIMARY KEY,
    job_key    TEXT NOT NULL,
    created    REAL NOT NULL,
    backend    TEXT NOT NULL,
    model      TEXT NOT NULL,
    pdf        TEXT NOT NULL,
    tex        TEXT NOT NULL,
    result     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tailored_job ON tailored(job_key, created);
"""


def log(msg: str) -> None:
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg + "\n")


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.executescript(HISTORY_SCHEMA + prep.SCHEMA + undo.SCHEMA + autoapply.SCHEMA)
    prep.migrate(conn)
    return conn


PREP = prep.Preparer(db, RESUME_DIR, OUT_DIR, log, store=STORE)
# What the extension attaches without a tailored version, for the copy kept of each application's resume.
PREP.master_pdf = lambda path: master_pdf(path)


def answer_context(key: str, job: dict) -> answer_check.Context:
    """What auto-apply checks a job's answers against: the applicant's own
    record (the resume with its fact sheet, About me, the Apply kit), the
    posting, and every other company they've applied to, queued or saved
    answers for."""
    master = PREP.master_for(job_roles(key))
    tex = facts.source(master) if master.exists() else ""
    about = tailor.about_path()
    profile = kit.value("profile")
    record = [rt.plain(tex), about.read_text(encoding="utf-8") if about.exists() else "",
              " ".join(str(v) for v in profile.values() if isinstance(v, (str, int, float)))]
    try:
        skills = rt.parse(tex).inventory if tex else set()
    except ValueError:
        skills = rt.find_skills(rt.plain(tex))
    skills |= set(PREP.confirmed_skills())
    row = job_row(key) or {}
    conn = db()
    try:
        others = [r[0] for r in conn.execute(
            "SELECT DISTINCT j.company FROM prep p JOIN jobs j ON j.key = p.job_key WHERE p.job_key != ?", (key,))]
        others += [r[0] for r in conn.execute("SELECT DISTINCT company FROM autoapply_runs WHERE job_key != ?", (key,))]
    finally:
        conn.close()
    company = job.get("company") or row.get("company") or ""
    return autoapply.context(company, job.get("title") or row.get("title") or "", row.get("description") or "",
                             record, skills, others + autoapply.saved_answer_companies(),
                             tuple(tailor.voice_settings()["banned_phrases"]))


def applicant_lines() -> str:
    """Where the applicant lives and their standard answers, for the fit check."""
    prof = kit.with_country(kit.value("profile"))
    where = ", ".join(str(prof.get(k) or "").strip() for k in ("city", "state", "country") if str(prof.get(k) or "").strip())
    return "\n".join(x for x in ((f"Lives in: {where}" if where else ""), tailor.standard_answers(kit.value("answers"))) if x)


AUTO = autoapply.AutoApply(db, STORE, PREP, answer_context, lambda *a, **k: tailor.ask(*a, **k),
                           lambda: STORE.section("tailoring")["draft_backend"], log,
                           has_password=lambda: ai.key_status(ACCOUNT_SECRET)["saved"], applicant=applicant_lines)
PREP.after_step = AUTO.fit_check
# Runs radar.py. Run now works everywhere; timed runs only in the app (app.py).
SCHEDULER = scheduler.Scheduler(STORE, log, automatic=False)
# Set by app.py: {"autostart": bool, "update": {...} or None, "port_conflict": str}
APP_STATE: dict = {}


def job_row(key: str) -> dict | None:
    conn = db()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        desc = "description" if "description" in cols else "''"
        row = conn.execute(f"SELECT company, title, {desc}, url FROM jobs WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {"company": row[0], "title": row[1], "description": row[2] or "", "url": row[3]}


def apply_url_candidates(page_url: str) -> list[str]:
    """apply_url values radar.py could have stored for the form at page_url."""
    u = urlparse(page_url)
    if u.scheme not in ("http", "https") or not u.netloc:
        return []
    host = u.netloc.lower()
    path = u.path.rstrip("/")
    q = parse_qs(u.query)
    out = []
    if host.endswith("greenhouse.io"):
        m = re.match(r"^/([^/]+)/jobs/(\d+)", path)
        board, jid = m.groups() if m else (None, None)
        if path.startswith("/embed/job_app"):
            board, jid = (q.get("for") or [None])[0], (q.get("token") or [None])[0]
        jid = jid or (q.get("gh_jid") or [None])[0]
        if board and jid:
            out.append(f"https://job-boards.greenhouse.io/embed/job_app?for={board}&token={jid}")
    if host.endswith(("myworkdayjobs.com", "myworkdaysite.com")):
        path = re.sub(r"^/[a-z]{2}-[A-Z]{2}(?=/)", "", path)        # locale prefix
        path = re.sub(r"/apply(/.*)?$", "", path)
    path = re.sub(r"/(apply|application|thanks)$", "", path)
    base = f"https://{host}{path}"
    return out + [base, base + "/apply", base + "/application"]


def job_by_url(page_url: str) -> dict | None:
    cands = apply_url_candidates(page_url)
    if not cands:
        return None
    conn = db()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "apply_url" not in cols:
            return None
        desc = "description" if "description" in cols else "''"
        pay = "pay_min, pay_max" if {"pay_min", "pay_max"} <= cols else "NULL, NULL"
        row = conn.execute(f"SELECT company, title, {desc}, url, key, {pay} FROM jobs WHERE apply_url IN "
                           f"({','.join('?' * len(cands))}) LIMIT 1", cands).fetchone()
    finally:
        conn.close()
    return {"company": row[0], "title": row[1], "description": row[2] or "", "url": row[3], "key": row[4],
            "pay_min": row[5], "pay_max": row[6]} if row else None


def job_keywords(page_url: str) -> dict:
    """The keywords (reqparse.keywords: [name, weight, "title"|"req"|"pref"]) of the
    job whose form is at page_url; found False when Onward doesn't know the job or
    hasn't read its description."""
    job = job_by_url(page_url) if page_url else None
    if not job:
        return {"found": False, "keywords": []}
    conn = db()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        row = conn.execute("SELECT kw FROM jobs WHERE key = ?", (job["key"],)).fetchone() if "kw" in cols else None
    finally:
        conn.close()
    try:
        kw = json.loads(row[0]) if row and row[0] else []
    except ValueError:
        kw = []
    kw = [k for k in kw if isinstance(k, list) and k and isinstance(k[0], str)]
    return {"found": bool(kw), "key": job["key"], "title": job["title"], "keywords": kw}


# --------------------------------------------------------------------------
# Settings and companies

# "stale": the page on disk is missing or from an older version, so the
# loading page is served until the rebuild finishes; phase/done/total say how
# far it is.
RENDER = {"pending": False, "finished": 0.0, "error": "", "jobs": None,
          "stale": False, "phase": "", "done": 0, "total": 0}
RENDER_WAKE = threading.Event()


def schedule_render() -> None:
    """Rebuild dashboard.html from stored jobs (radar.rerender) in the
    background, so changed roles show without waiting for the next run.
    Requests that arrive while one is running coalesce into one more."""
    RENDER["pending"] = True
    RENDER_WAKE.set()


def _render_progress(phase: str, done: int, total: int) -> None:
    RENDER.update(phase=phase, done=done, total=total)


def _render_loop() -> None:
    while True:
        RENDER_WAKE.wait()
        RENDER_WAKE.clear()
        try:
            RENDER.update(jobs=radar.rerender(STORE, _render_progress), error="", stale=False)
        except Exception as e:
            log(f"re-render failed:\n{traceback.format_exc()}")
            RENDER["error"] = f"{type(e).__name__}: {e}"
        RENDER.update(finished=time.time(), pending=RENDER_WAKE.is_set())


def settings_payload() -> dict:
    s = STORE.load()
    return {
        "settings": s, "warnings": STORE.warnings, "home": str(STORE.home), "file": str(STORE.path),
        "defaults": config.defaults(), "new_role": {**config.ROLE.default, "id": "", "name": "", "title_keywords": []},
        "choices": {
            # Starting points for the "Add role" form; they only fill in title keywords.
            "templates": [{"id": k, "label": label, "title_keywords": kw} for k, (label, kw) in filters.ROLE_TEMPLATES.items()],
            "countries": [{"code": c, "name": n} for c, (n, _) in filters.COUNTRIES.items()],
            "seniority": list(config.SENIORITY), "workplace": list(config.WORKPLACE),
            "visa": list(config.VISA_STATUS), "backends": list(config.TAILOR_BACKENDS),
            "draft_backends": list(config.DRAFT_BACKENDS), "sources": list(config.SOURCES),
            "tones": list(tailor.voice.TONES),
            "max_samples": tailor.voice.MAX_SAMPLES, "sample_max": tailor.voice.SAMPLE_MAX,
        },
        "resumes": {r["id"]: master_meta(r["id"]) for r in s["roles"]},
        "render": RENDER,
        "ai": ai_payload(),
        # Paid features (entitlements.py): which this copy may use.
        "features": entitlements.payload(),
    }


def ai_payload() -> dict:
    """Paid API providers for the Settings page: models with prices, whether
    a key is saved (never the key), this month's spend, and what a typical
    run costs with the user's resume."""
    out = {}
    for prov in ai.PROVIDERS:
        out[prov] = {"name": pricing.PROVIDER_NAMES[prov], "key": ai.key_status(prov),
                     "spent": round(ai.spent(prov), 4),
                     "models": [{"id": m.id, "label": m.label, "input": m.input, "output": m.output}
                                for m in pricing.MODELS[prov]]}
    return {"providers": out, "prices_as_of": pricing.PRICES_AS_OF, "month": ai.this_month(),
            "chatgpt_models": tailor.codex_models(), "claude_models": tailor.CLAUDE_MODELS,
            "typical": typical_costs(), "default_voice": list(tailor.voice.DEFAULT_BANNED)}


TYPICAL_JD = "x" * 5000       # a posting of usual length, for typical-cost estimates


def typical_costs() -> dict:
    """{backend: {"tailor": $, "draft": $}} for the API backends, from the
    master resume and a posting of usual length. Character-based token
    counts: quick, and no network."""
    if not MASTER.exists():
        return {}
    try:
        tex = facts.source(MASTER)
        job = {"company": "", "title": ""}
        out = {}
        for backend in pricing.API_BACKENDS:
            t = tailor.estimate_tailor(tex, job, TYPICAL_JD, backend, exact=False)
            d = tailor.estimate_draft(tex, job, "Why do you want to work here?", "", TYPICAL_JD, backend, exact=False)
            out[backend] = {"tailor": t["cost"], "draft": d["cost"], "model": t["model"]}
        return out
    except ValueError:
        return {}


def extension_info() -> dict:
    """Where the Autofill extension is, for the setup steps: store listings
    once they exist, else a signed .xpi shipped with the app, and the folder
    Chrome's Load unpacked needs."""
    folder = extension_dir()
    xpis = sorted(folder.glob("web-ext-artifacts/*.xpi"), key=lambda p: p.stat().st_mtime) if folder else []
    return {"firefox_store": appinfo.FIREFOX_ADDON_URL, "chrome_store": appinfo.CHROME_STORE_URL,
            "xpi": xpis[-1].name if xpis else None, "folder": str(folder) if folder else None}


def extension_dir() -> Path | None:
    """The unpacked extension. A packaged app keeps it inside its bundle,
    which a folder picker can't always reach (a macOS .app), so it is
    copied to the data folder whenever the bundled version changes."""
    src = Path(__file__).resolve().parent / "extension"
    if not (src / "manifest.json").exists():
        return None
    if not getattr(sys, "frozen", False):
        return src
    dest = STORE.home / "extension"
    try:
        same = (dest / "manifest.json").read_bytes() == (src / "manifest.json").read_bytes()
    except OSError:
        same = False
    if not same:
        import shutil
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns("test", "node_modules"))
    return dest


def firefox_exe() -> str | None:
    """Firefox on Windows: where its installer registered it, else its usual folders."""
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\firefox.exe") as k:
                exe = winreg.QueryValue(k, None)
        except OSError:
            continue
        if exe and Path(exe.strip('"')).exists():
            return exe.strip('"')
    for base in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        exe = Path(os.environ.get(base, "")) / "Mozilla Firefox" / "firefox.exe"
        if os.environ.get(base) and exe.exists():
            return str(exe)
    return None


def install_in_firefox(launch=None) -> None:
    """Opens the signed .xpi shipped with the app in Firefox, which asks to
    add it. Raises LookupError when there's no .xpi or no Firefox."""
    import shutil
    import subprocess
    info = extension_info()
    if not info["xpi"]:
        raise LookupError("This build has no signed extension")
    xpi = extension_dir() / "web-ext-artifacts" / info["xpi"]
    launch = launch or (lambda cmd: subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                     stderr=subprocess.DEVNULL))
    if sys.platform == "win32":
        exe = firefox_exe()
        if not exe:
            raise LookupError("Firefox isn't installed")
        launch([exe, xpi.as_uri()])
    elif sys.platform == "darwin":
        # open returns at once, and fails when there's no app by that name.
        if subprocess.run(["open", "-a", "Firefox", str(xpi)], capture_output=True, timeout=30).returncode != 0:
            raise LookupError("Firefox isn't installed")
    else:
        exe = shutil.which("firefox") or shutil.which("firefox-esr")
        if not exe:
            raise LookupError("Firefox isn't installed")
        # A snap Firefox can't read the hidden data folder, so it's served instead.
        launch([exe, f"http://{HOST}:{PORT}/api/extension.xpi"])


# Job sites' accounts. Workday has every company's applicants make an
# account on that company's own site; the extension fills its sign-in and
# create-account pages with the Apply kit's email and this one password,
# kept in the keychain like the API keys. Only those sites get it.
ACCOUNT_SECRET = "account-password"
ACCOUNT_HOSTS = re.compile(r"(^|\.)myworkday(jobs|site)\.com$")
ACCOUNT_RULES = ((r".{8,}", "at least 8 characters"), (r"[a-z]", "a lowercase letter"), (r"[A-Z]", "a capital letter"),
                 (r"\d", "a number"), (r"[^A-Za-z0-9]", "a symbol such as ! or #"))


def account_password_problem(pw: str) -> str | None:
    """What Workday's usual password rules would reject, or None."""
    missing = [what for rule, what in ACCOUNT_RULES if not re.search(rule, pw)]
    if len(pw) > 128:
        return "Use at most 128 characters."
    if not missing:
        return None
    return "Workday sites ask for " + (", ".join(missing[:-1]) + " and " + missing[-1] if len(missing) > 1 else missing[0]) + "."


def account_for(page_url: str) -> dict | None:
    """The email and password for a job site's account page, or None when
    there's no password saved or the page isn't a job site that has accounts."""
    host = (urlparse(page_url).hostname or "").lower()
    if urlparse(page_url).scheme != "https" or not ACCOUNT_HOSTS.search(host):
        return None
    pw = ai.get_key(ACCOUNT_SECRET)
    email = str(kit.value("profile").get("email") or "").strip()
    return {"email": email, "password": pw} if pw and email else None


def app_payload() -> dict:
    """The app's state for the dashboard's setup steps and status."""
    return {"name": appinfo.NAME, "version": appinfo.VERSION, "schedule": SCHEDULER.status(),
            "setup": STORE.section("setup"), "tex": texengine.status(),
            "extension": {**extension_info(), "seen": EXTENSION_SEEN.get("at"), "seen_version": EXTENSION_SEEN.get("version")},
            "backends": tailor.backend_status(), "data_folder": str(STORE.home),
            "account": ai.key_status(ACCOUNT_SECRET), **APP_STATE}


def job_roles(key: str) -> list[str]:
    """The roles a stored job was found for."""
    conn = db()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        row = conn.execute("SELECT roles FROM jobs WHERE key = ?", (key,)).fetchone() if "roles" in cols else None
    finally:
        conn.close()
    return json.loads(row[0]) if row and row[0] else []


def kit_payload() -> dict:
    """What the extension fills forms with: the Apply kit, the standard
    answers, its saved answers' backup, the master resume (a PDF and its
    entries) and which model drafts answers. It keeps a copy for when the
    app isn't running."""
    st = kit.state()
    prof = st.get("profile")
    if prof:
        prof = {**prof, "value": kit.with_country(prof["value"])}
    if prof and kit.location(prof["value"]):
        prof = {**prof, "value": {**prof["value"], "location": kit.location(prof["value"])}}
    out = {"profile": prof, "answers": st.get("answers"), "memory": st.get("memory"),
           "draft_backend": STORE.section("tailoring")["draft_backend"], "resume": None, "history": None}
    pdf = master_pdf(MASTER, wait=False)
    if pdf:
        out["resume"] = attached(pdf, resume_file_name(""))
    if MASTER.exists():
        try:
            out["history"] = rt.history(rt.parse(facts.source(MASTER)))
        except ValueError:
            pass
    return out


def set_role_resume(rid: str, name: str) -> None:
    with STORE.lock:
        s = STORE.load()
        for r in s["roles"]:
            if r["id"] == rid:
                r["resume"] = name
        STORE.save(s)


def _name_key(source: str, token: str) -> str:
    """The key radar.py looks display names up by for a board."""
    return token.split(".")[0] if source == "workday" else token


MAX_LINKS = 50            # links looked up in one batch
CHECKED_TTL = 1800        # seconds a board's lookup stands in for the check before it's added
CHECKED: dict[str, float] = {}      # "source:token" -> when a lookup found it answering
CHECKED_LOCK = threading.Lock()


def board_key(source: str, token: str) -> str:
    """What makes two boards the same: Workday's site names don't go by case
    (a careers page's "ghr.wd1/lateral-us" is the "ghr.wd1/Lateral-US" tracked)."""
    return f"{source}:{token.lower() if source == 'workday' else token}"


def lookup_link(url: str) -> dict:
    """ats.lookup for one pasted link, with whether the board is tracked
    already, as the tracked board and under the name it's known by. A board
    that answered is remembered for a while, so adding it right after
    needn't ask it again."""
    res = ats.lookup(str(url)[:2000])
    if res.get("board"):
        key = board_key(res["source"], res["token"])
        tracked = next((b for b in company_list()["boards"] if board_key(b["source"], b["token"]) == key), None)
        res["tracked"] = bool(tracked and not tracked["removed"])
        if tracked:
            res.update(token=tracked["token"], board=f"{tracked['source']}:{tracked['token']}", name=tracked["name"])
        else:
            known = known_names().get(_name_key(res["source"], res["token"]))
            if known and res.get("name") == ats.default_name(ats.Board(res["source"], res["token"])):
                res["name"] = known
        if res.get("ok"):
            with CHECKED_LOCK:
                CHECKED[res["board"]] = time.time()
    return res


def run_lookups(jid: str, urls: list[str]) -> None:
    """Looks up each link, filling the job's results as each one finishes."""
    with JOBS_LOCK:
        JOBS[jid].update(state="running", started=time.time())

    def one(i: int, url: str) -> None:
        try:
            res = lookup_link(url)
        except Exception as e:  # one link's failure doesn't stop the rest
            log(f"lookup {url} failed:\n{traceback.format_exc()}")
            res = {"ok": False, "error": f"Unexpected error: {e}"}
        with JOBS_LOCK:
            JOBS[jid]["results"][i] = {"url": url, **res}
            if all(r is not None for r in JOBS[jid]["results"]):
                JOBS[jid]["state"] = "done"

    for i, url in enumerate(urls):
        LOOKUP_EXECUTOR.submit(one, i, url)


def submit_lookups(urls: list[str]) -> str:
    jid = _register(kind="lookup", backend="", results=[None] * len(urls), urls=urls)
    run_lookups(jid, urls)
    return jid


def recently_checked(board: str) -> bool:
    with CHECKED_LOCK:
        at = CHECKED.get(board)
    return bool(at and time.time() - at < CHECKED_TTL)


def add_board(c: dict, source: str, token: str, name: str) -> None:
    """Puts one board into the companies settings `c` (saved by the caller)."""
    board = f"{source}:{token}"
    key = board_key(source, token)
    if not any(board_key(source, t) == key for t in c["added"].get(source, [])) and not any(
            b["origin"] == "builtin" and board_key(b["source"], b["token"]) == key for b in company_list()["boards"]):
        c["added"].setdefault(source, []).append(token)
    if name:
        c["display_names"][_name_key(source, token)] = name
    c["removed"] = [r for r in c["removed"] if r != board]


GREENHOUSE_BOARD = re.compile(r"greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)")


def seen_names() -> dict[str, str]:
    """Greenhouse boards name their company in each posting; the names
    stored jobs carry, by board token."""
    conn = db()
    try:
        rows = conn.execute("SELECT company, apply_url FROM jobs WHERE source = 'greenhouse'").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    out = {}
    for company, url in rows:
        m = GREENHOUSE_BOARD.search(url or "")
        if m:
            out.setdefault(m.group(1), company)
    return out


def known_names() -> dict[str, str]:
    """Company names by _name_key: seen on postings, shipped, then the user's own."""
    builtin = json.loads(radar.COMPANIES_PATH.read_text(encoding="utf-8"))
    return {**seen_names(), **builtin.get("display_names", {}), **STORE.section("companies")["display_names"]}


def company_list() -> dict:
    builtin = json.loads(radar.COMPANIES_PATH.read_text(encoding="utf-8"))
    c = STORE.section("companies")
    names = known_names()
    removed = set(c["removed"])
    rows = []
    for origin, boards in (("builtin", builtin), ("added", c["added"])):
        for src, toks in boards.items():
            if src not in config.SOURCES:
                continue
            for tok in toks:
                rows.append({"source": src, "token": tok, "origin": origin, "removed": f"{src}:{tok}" in removed,
                             "name": names.get(_name_key(src, tok)) or ats.default_name(ats.Board(src, tok))})
    rows.sort(key=lambda r: (r["name"].lower(), r["source"]))
    return {"boards": rows, "blocked": c["blocked"]}


def master_path(role: str = "") -> Path:
    """The master resume a role tailors from: its own, when it has one
    uploaded, else master.tex."""
    r = STORE.role(role) if role else None
    own = RESUME_DIR / r["resume"] if r and r["resume"] else None
    return own if own and own.exists() else MASTER


# The list the user is working through: the jobs shown below the one whose
# Apply they clicked in the dashboard, in order. Kept in memory; after a
# restart, or when they apply from the queue, "next" is the next ready job
# in the Apply queue instead.
APPLY_LIST: dict = {"keys": [], "at": 0.0}
APPLY_LIST_LOCK = threading.Lock()


def set_apply_list(keys: list[str]) -> None:
    with APPLY_LIST_LOCK:
        APPLY_LIST["keys"] = keys[:500]
        APPLY_LIST["at"] = time.time()


def next_job(after_key: str) -> dict | None:
    """The job to apply to after `after_key`: the next one in the list the
    user is working through that isn't applied or dismissed, else the next
    ready job in the Apply queue."""
    with APPLY_LIST_LOCK:
        keys = list(APPLY_LIST["keys"])
    if after_key in keys:
        rest = keys[keys.index(after_key) + 1:][:200]
        if rest:
            q = ",".join("?" * len(rest))
            conn = db()
            try:
                done = {r[0] for r in conn.execute(
                    f"SELECT job_key FROM prep WHERE job_key IN ({q}) AND state IN ('applied', 'dismissed')", rest)}
                rows = {r[0]: r for r in conn.execute(
                    f"SELECT key, company, title, apply_url, url FROM jobs WHERE key IN ({q})", rest)}
            except sqlite3.OperationalError:   # no prep table yet
                done, rows = set(), {}
            finally:
                conn.close()
            for k in rest:
                r = rows.get(k)
                if r and k not in done:
                    return {"key": k, "company": r[1], "title": r[2], "apply_url": r[3] or r[4], "from": "list"}
    nxt = PREP.next_ready(after_key)
    return dict(nxt, **{"from": "queue"}) if nxt else None


def master_meta(role: str = "") -> dict | None:
    path = master_path(role)
    if not path.exists():
        return None
    meta_path = path.with_suffix(".json")
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    meta["own"] = path != MASTER
    try:
        res = rt.parse(path.read_text(encoding="utf-8"))
        meta.update(rt.summary(res))
    except ValueError as e:
        meta["error"] = str(e)
    return meta


# --------------------------------------------------------------------------
# Undo (undo.py): each change records what it replaces

class UndoFailed(Exception):
    """An undo that can't be applied, with what to do instead."""


def remember(kind: str, label: str, payload: dict) -> str:
    conn = db()
    try:
        return undo.record(conn, kind, label, payload)
    finally:
        conn.close()


def save_settings(patch: dict, label: str) -> str | None:
    """STORE.update(patch), recording the sections it changed. Returns the
    undo id, or None when nothing changed (or only the setup steps moved)."""
    with STORE.lock:
        before = STORE.load()
        STORE.update(patch)
        after = STORE.load()
    changed = {k: before[k] for k in patch if k in before and before[k] != after.get(k) and k != "setup"}
    return remember("settings", label, {"before": changed}) if changed else None


# --------------------------------------------------------------------------
# The Apply kit, the standard answers, the marks and the extension's saved
# answers are kept by kit.py. The master resume as a PDF, for the extension
# to attach when no tailored one is chosen, is compiled once per version.

MASTER_PDF_LOCK = threading.Lock()


def master_pdf(path: Path, wait: bool = True) -> Path | None:
    """The compiled master resume at `path`, cached by its contents. None
    when there's no master or it doesn't compile; without `wait`, also while
    it hasn't been compiled yet (warm_master_pdf then compiles it)."""
    if not path.exists():
        return None
    tex = path.read_text(encoding="utf-8")
    out = master_pdf_path(path, tex)
    if out is None:
        return None
    if out.exists():
        return out
    if not wait:
        warm_master_pdf(path)
        return None
    with MASTER_PDF_LOCK:
        if out.exists():
            return out
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        try:
            rt.compile_pdf(tex, out)
        except (rt.CompileError, OSError, ValueError) as e:
            log(f"master pdf: {e}")
            return None
        drop_old_master_pdfs(path, out)
    return out if out.exists() else None


def drop_old_master_pdfs(path: Path, keep: Path) -> None:
    for old in OUT_DIR.glob(f"attach-{path.stem}-*.pdf"):
        if old != keep and old.name != keep.name:
            old.unlink(missing_ok=True)


def master_pdf_path(path: Path, tex: str) -> Path | None:
    try:
        return OUT_DIR / f"attach-{path.stem}-{rt.parse(tex).digest[:12]}.pdf"
    except ValueError:
        return None


def warm_master_pdf(path: Path | None = None) -> None:
    """Compiles a master PDF in the background, so the extension's first
    application doesn't wait for it."""
    threading.Thread(target=lambda: master_pdf(path or MASTER), daemon=True, name="master-pdf").start()


def attached(pdf: Path, name: str) -> dict:
    return {"name": name, "data": base64.b64encode(pdf.read_bytes()).decode()}


# When the extension last reached the helper, for the setup step.
EXTENSION_SEEN: dict = {}


NAME_LINE = re.compile(r"[A-Z][A-Za-z'.-]+(?: [A-Z][A-Za-z'.-]+){1,3}")


def applicant_name() -> str:
    """The applicant's name, for the files employers see: the Apply kit's,
    else the first line of the scored resume that looks like a name. Empty
    when there's none."""
    prof = kit.value("profile")
    name = " ".join(str(prof.get(k) or "").strip() for k in ("firstName", "lastName")).strip()
    if name:
        return name
    scoring = PREP.scoring() or {}
    lines = [ln.strip() for ln in str(scoring.get("text") or "").splitlines() if ln.strip()][:5]
    return next((ln for ln in lines if NAME_LINE.fullmatch(ln)), "")


def resume_file_name(company: str) -> str:
    """Firstname_Lastname_Company_Resume.pdf: what a tailored resume is called
    when it's attached to an application or downloaded. The stored file keeps
    its own unique name, so two for one company never collide."""
    bits = [tailor._slug(p) for p in (applicant_name(), company) if p and p.strip()]
    return "_".join(bits + ["Resume"]) + ".pdf"


def file_state(*paths: Path) -> dict[str, str | None]:
    """Files as they are now, for an undo: base64 contents, None if missing."""
    out = {}
    for p in paths:
        try:
            out[str(p)] = base64.b64encode(p.read_bytes()).decode()
        except FileNotFoundError:
            out[str(p)] = None
    return out


def queue_undo(keys, label: str):
    """Snapshot the queue rows of `keys`; call the result after the change
    to record its undo (None when nothing changed)."""
    before = PREP.snapshot(keys)

    def done(applications=()) -> str | None:
        if PREP.snapshot(keys) == before and not applications:
            return None
        return remember("prep", label, {"rows": before, "applications": list(applications)})
    return done


def _undo_settings(payload: dict, uid: str) -> dict:
    before = payload["before"]
    # Each changed section goes back whole. Merged in, it would keep keys added
    # since: undoing the first board of an ATS left {"added": {"lever": [...]}}.
    with STORE.lock:
        STORE.save({**STORE.load(), **before}, strict=False)
    PREP.poke()
    rerender = bool(set(before) - {"setup", "app", "ui"})
    if rerender:
        schedule_render()
    return {"settings": settings_payload(), "rerender": rerender}


def _undo_files(payload: dict, uid: str) -> dict:
    # abspath, not resolve(): see the /files handler.
    allowed = {os.path.normcase(os.path.abspath(d)) for d in (RESUME_DIR, OUT_DIR)}
    for name, data in payload["files"].items():
        p = Path(name)
        if os.path.normcase(os.path.dirname(os.path.abspath(p))) not in allowed:
            raise UndoFailed(f"{p.name} isn't in the resume folder any more, so it wasn't restored.")
    for name, data in payload["files"].items():
        p = Path(name)
        if data is None:
            p.unlink(missing_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(base64.b64decode(data))
    if payload.get("settings"):
        STORE.update(payload["settings"], strict=False)
    PREP.poke()
    return {}


def _undo_prep(payload: dict, uid: str) -> dict:
    PREP.restore(payload["rows"], payload.get("applications") or [])
    return {}


def _undo_tailored(payload: dict, uid: str) -> dict:
    conn = db()
    try:
        with conn:
            conn.execute("DELETE FROM tailored WHERE id = ?", (payload["id"],))
    finally:
        conn.close()
    if payload.get("rows"):
        PREP.restore(payload["rows"])
    return {}


def tailor_master(role: str, key: str) -> Path:
    """The master resume one tailoring starts from: the role's, when the
    dashboard names one, else that of the job's own roles."""
    return master_path(role) if role else PREP.master_for(job_roles(key))


def _undo_key(payload: dict, uid: str) -> dict:
    provider = payload["provider"]
    known, old = undo.pop_secret(uid)
    if not known:
        raise UndoFailed("Onward restarted since then, so the earlier key is gone. "
                         "Paste it again in Settings, under AI models.")
    if old is None:
        ai.delete_key(provider)
    else:
        ai.save_key(provider, old)
    PREP.poke()
    return {"key": ai.key_status(provider)}


UNDO_APPLY = {"settings": _undo_settings, "files": _undo_files, "prep": _undo_prep,
              "tailored": _undo_tailored, "key": _undo_key}


# --------------------------------------------------------------------------
# Jobs

def tailor_level(data: dict) -> str:
    """How much one tailoring may change (config.STRICTNESS): the dashboard's
    choice for this run, else the user's setting."""
    level = str(data.get("strictness") or "")
    return level if level in config.STRICTNESS else STORE.section("tailoring")["strictness"]


def run_job(jid: str, params: dict) -> None:
    def update(**kw):
        with JOBS_LOCK:
            JOBS[jid].update(kw)

    update(state="running", started=time.time())
    try:
        master = facts.source(Path(params["master"]))
        backend = params["backend"]
        meta = {"company": params.get("company", ""), "title": params.get("title", ""),
                "instruction": params.get("instruction", "")}
        result = tailor.tailor(master, meta, params["jd"], backend, OUT_DIR,
                               manual_answer=params.get("answer"), level=params.get("level"),
                               confirmed=PREP.confirmed_skills())
        result["score"] = PREP.score_tailored(params.get("key", ""), result["tex"])
        result["id"] = jid          # for editing it (/api/tailored/edit)
        conn = db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO tailored (id, job_key, created, backend, model, pdf, tex, result) VALUES (?,?,?,?,?,?,?,?)",
                    (jid, params.get("key", ""), time.time(), backend, result["model"],
                     result["pdf"], result["tex"], json.dumps(result)))
        finally:
            conn.close()
        # The new version is the job's resume now, in the apply queue and for the extension.
        rows = PREP.snapshot([params["key"]]) if params.get("key") else {}
        if params.get("key"):
            PREP.use_tailored(params["key"], jid)
        update(state="done", result=result, undo=remember("tailored", "the new resume version", {"id": jid, "rows": rows}))
    except (tailor.BackendError, rt.CompileError, ValueError) as e:
        update(state="error", error=str(e))
    except Exception as e:  # report, don't kill the worker
        log(f"job {jid} failed:\n{traceback.format_exc()}")
        update(state="error", error=f"Unexpected error: {e}")


MAX_SOURCE = 400_000      # characters of LaTeX saved from the editor


def tailored_row(tid: str) -> dict | None:
    conn = db()
    try:
        r = conn.execute("SELECT id, job_key, created, backend, model, pdf, tex, result FROM tailored WHERE id = ?",
                         (tid,)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    return {"id": r[0], "key": r[1], "created": r[2], "backend": r[3], "model": r[4], "pdf": r[5],
            "tex": r[6], "result": json.loads(r[7])}


def run_edit(jid: str, params: dict) -> None:
    """A new version from edits made by hand to one (resume_edit), or from
    its LaTeX as edited. The version edited stays as it was."""
    def update(**kw):
        with JOBS_LOCK:
            JOBS[jid].update(kw)

    update(state="running", started=time.time())
    started = time.time()
    try:
        base = tailored_row(params["id"])
        path = OUT_DIR / base["tex"] if base else None
        if not path or not path.is_file():
            raise resume_edit.EditError("That version isn't stored any more.")
        before = path.read_text(encoding="utf-8")
        if params.get("source") is not None:
            tex, edits = params["source"], [resume_edit.Edit("source", "", "LaTeX", "", "")]
            if tex == before:
                raise resume_edit.EditError("Nothing changed.")
        else:
            tex, edits = resume_edit.apply(before, params["edits"])
            if not edits:
                raise resume_edit.EditError("Nothing changed.")
        stem = re.sub(r"_\d{8}-\d{6}$", "", path.stem)
        name = f"{stem}_{time.strftime('%Y%m%d-%H%M%S')}"
        tex_path, pdf_path = OUT_DIR / f"{name}.tex", OUT_DIR / f"{name}.pdf"
        try:
            pages = rt.compile_pdf(tex, pdf_path)
        except rt.CompileError as e:
            pdf_path.unlink(missing_ok=True)
            raise resume_edit.EditError(f"Your edit doesn't compile: {e}") from e
        tex_path.write_text(tex, encoding="utf-8")

        # How the edited pieces sit on the page: one that leaves a few words
        # on a line of their own is pointed out, not changed.
        notes = []
        target = tailor.target_pages()
        if pages > target:
            notes.append(f"It's {pages} pages now, over your {target}-page limit. Shorten or remove something.")
        if params.get("source") is None:
            try:
                marked, names = resume_edit.measured(tex, edits)
                layout: dict = {}
                rt.compile_pdf(marked, layout=layout)
                notes += [f"{names[m]} leaves a few words on a line of their own." for m in names
                          if tailor.spills(rt.line_fit(layout, m))]
            except (rt.CompileError, ValueError):
                pass

        key = base["key"]
        result = dict(base["result"])
        master = tailor_master("", key) if key else None
        if master and master.exists() and result.get("keywords"):
            try:
                result["keywords"] = tailor.verify_keywords(result["keywords"], facts.source(master), tex)
            except (ValueError, OSError):
                pass
        result.update({"id": jid, "backend": "edited", "model": "edited by you", "cost": None, "pages": pages,
                       "target_pages": target, "tex": tex_path.name, "pdf": pdf_path.name,
                       "seconds": round(time.time() - started, 1), "edited_from": base["id"],
                       "edits": [asdict(x) for x in edits], "notes": notes})
        result["score"] = PREP.score_tailored(key, tex_path.name) if key else None
        conn = db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO tailored (id, job_key, created, backend, model, pdf, tex, result) VALUES (?,?,?,?,?,?,?,?)",
                    (jid, key, time.time(), "edited", "edited by you", pdf_path.name, tex_path.name, json.dumps(result)))
        finally:
            conn.close()
        # The edited version is the one sent, as a new tailored one is.
        rows = PREP.snapshot([key]) if key else {}
        if key:
            PREP.use_tailored(key, jid)
        update(state="done", result=result, undo=remember("tailored", "the edited version", {"id": jid, "rows": rows}))
    except (resume_edit.EditError, ValueError) as e:
        update(state="error", error=str(e))
    except Exception as e:  # report, don't kill the worker
        log(f"edit {jid} failed:\n{traceback.format_exc()}")
        update(state="error", error=f"Unexpected error: {e}")


def run_draft(jid: str, params: dict) -> None:
    """A draft for one question, or (with params["questions"]) answers for several."""
    def update(**kw):
        with JOBS_LOCK:
            JOBS[jid].update(kw)

    update(state="running", started=time.time())
    try:
        master = facts.source(MASTER)
        job = {"company": params["company"], "title": params["title"]}
        if "questions" in params:
            call = lambda: tailor.answer_questions(master, job, params["profile"], params["questions"],
                                                   params["jd"], params["backend"], entries=params.get("entries", ""),
                                                   standard=params.get("standard", ""))
        else:
            call = lambda: tailor.draft_answer(master, job, params["question"], params["context"], params["jd"],
                                               params["backend"], params["max_chars"],
                                               params.get("note", ""), params.get("previous", ""),
                                               entries=params.get("entries", ""))
        result = call()
        update(state="done", result=result)
    except (tailor.BackendError, ValueError) as e:
        update(state="error", error=str(e))
    except Exception as e:  # report, don't kill the worker
        log(f"draft {jid} failed:\n{traceback.format_exc()}")
        update(state="error", error=f"Unexpected error: {e}")


def _register(**fields) -> str:
    jid = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        # Keep the in-memory table bounded; tailoring results also live in SQLite.
        if len(JOBS) > 200:
            for old in sorted(JOBS, key=lambda k: JOBS[k]["created"])[:100]:
                JOBS.pop(old, None)
        JOBS[jid] = {"id": jid, "state": "queued", "created": time.time(), **fields}
    return jid


def submit_draft(params: dict) -> str:
    jid = _register(kind="draft", backend=params["backend"])
    EXECUTOR.submit(run_draft, jid, params)
    return jid


def submit_edit(params: dict) -> str:
    jid = _register(kind="edit", backend="edited")
    EDIT_EXECUTOR.submit(run_edit, jid, params)
    return jid


def submit(params: dict) -> str:
    jid = _register(backend=params["backend"])
    EXECUTOR.submit(run_job, jid, params)
    return jid


# --------------------------------------------------------------------------
# HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "Onward/1.0"

    def log_message(self, fmt, *args):  # quiet; errors go to server.log
        pass

    # -- helpers
    def _host_ok(self) -> bool:
        # Blocks DNS-rebinding: only our own host names are served.
        return self.headers.get("Host", "") in {f"{HOST}:{PORT}", f"localhost:{PORT}"}

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data) -> None:
        self._send(status, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")

    def _err(self, status: int, msg: str) -> None:
        self._json(status, {"error": msg})

    def _origin_ok(self, allow_extension: bool = False) -> bool:
        origin = self.headers.get("Origin")
        if origin in ORIGINS:
            return True
        # Firefox may omit Origin on an extension's own requests. Extension
        # versions before 0.2.5 sent the header under its old name.
        client = self.headers.get("X-Onward-Client") or self.headers.get("X-JobRadar-Client")
        ok = (allow_extension and client == EXT_CLIENT
              and (origin is None or bool(EXT_ORIGIN.match(origin))))
        if ok:
            EXTENSION_SEEN.update(at=time.time(), version=str(self.headers.get("X-Onward-Version") or "")[:20])
        return ok

    def _body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request too large")
            return None
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._err(HTTPStatus.BAD_REQUEST, "Invalid JSON")
            return None
        if not isinstance(data, dict):
            self._err(HTTPStatus.BAD_REQUEST, "Expected a JSON object")
            return None
        return data

    # -- GET
    def do_GET(self):
        if not self._host_ok():
            return self._err(HTTPStatus.FORBIDDEN, "Bad host")
        url = urlparse(self.path)
        q = parse_qs(url.query)
        path = url.path

        if path == "/api/render":
            # For the loading page: whether the dashboard is ready, and how far its rebuild is.
            return self._json(200, {"ready": not RENDER["stale"], "error": RENDER["error"],
                                    **{k: RENDER[k] for k in ("phase", "done", "total")}})
        if path in ("/", "/index.html", "/dashboard.html"):
            if RENDER["stale"]:
                return self._send(200, LOADING_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if not DASHBOARD.exists():
                return self._err(HTTPStatus.NOT_FOUND, "Run radar.py once to build the dashboard")
            return self._send(200, DASHBOARD.read_bytes(), "text/html; charset=utf-8")

        if path == "/rules.js":
            # The extension's form rules: the Apply kit shows the fields they fill.
            folder = extension_dir()
            f = folder / "src" / "shared" / "rules.js" if folder else None
            if not f or not f.is_file():
                return self._err(HTTPStatus.NOT_FOUND, "Not found")
            return self._send(200, f.read_bytes(), "text/javascript; charset=utf-8")

        if path == "/api/status":
            role = (q.get("role") or [""])[0][:40]
            return self._json(200, {"backends": tailor.backend_status(), "master": master_meta(role),
                                    "costs": typical_costs()})

        if path == "/api/state":
            # The dashboard's saved Apply kit and marks: for the dashboard (same origin,
            # no Origin header) and the extension's import; never another site.
            if self.headers.get("Origin") not in (None, *ORIGINS) and not self._origin_ok(allow_extension=True):
                return self._err(HTTPStatus.FORBIDDEN, "Forbidden")
            return self._json(200, kit.state())

        if path == "/api/scoring":
            # The resume this browser last scored with, for a browser that has none stored.
            # Same-origin GETs carry no Origin; any other origin is refused outright.
            if self.headers.get("Origin") not in (None, *ORIGINS):
                return self._err(HTTPStatus.FORBIDDEN, "Forbidden")
            s = PREP.scoring()
            if not s:
                return self._err(HTTPStatus.NOT_FOUND, "No resume saved yet")
            return self._json(200, {**{k: s.get(k) for k in ("name", "text", "skills", "off", "added", "years")},
                                    "at": PREP.changed_at(s)})

        if path == "/api/facts":
            # The fact sheet, to edit; same origin only, like /api/scoring.
            if self.headers.get("Origin") not in (None, *ORIGINS):
                return self._err(HTTPStatus.FORBIDDEN, "Forbidden")
            return self._json(200, {"text": FACTS.read_text(encoding="utf-8") if FACTS.exists() else ""})

        if path == "/api/settings":
            return self._json(200, settings_payload())

        if path == "/api/companies":
            return self._json(200, company_list())

        if path == "/api/render":
            return self._json(200, RENDER)

        if path == "/api/app":
            return self._json(200, app_payload())

        if path == "/api/extension.xpi":
            info = extension_info()
            if not info["xpi"]:
                return self._err(HTTPStatus.NOT_FOUND, "No signed extension in this build")
            f = extension_dir() / "web-ext-artifacts" / info["xpi"]
            return self._send(200, f.read_bytes(), "application/x-xpinstall",
                              {"Content-Disposition": f'attachment; filename="{info["xpi"]}"'})

        if path == "/api/about":
            return self._json(200, {"text": tailor.about_me(), "max": tailor.ABOUT_MAX})

        if path == "/api/usage":
            return self._json(200, ai.usage_summary())

        if path == "/api/job":
            row = job_row((q.get("key") or [""])[0])
            return self._json(200, row) if row else self._err(HTTPStatus.NOT_FOUND, "Unknown job")

        if path.startswith(("/api/tailor/", "/api/draft/", "/api/lookup/")):
            jid = path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                job = dict(JOBS.get(jid) or {})
            return self._json(200, job) if job else self._err(HTTPStatus.NOT_FOUND, "Unknown job")

        if path == "/api/history":
            key = (q.get("key") or [""])[0]
            conn = db()
            try:
                rows = conn.execute(
                    "SELECT id, created, backend, model, pdf, tex, result FROM tailored "
                    "WHERE job_key = ? ORDER BY created DESC LIMIT 10", (key,)).fetchall()
            finally:
                conn.close()
            using = PREP.prepared(key) or {}
            in_use = using.get("tailored_id") if using.get("choice") == "tailored" else ""
            out = [{"id": r[0], "created": r[1], "backend": r[2], "model": r[3], "in_use": r[0] == in_use,
                    "pdf": r[4], "tex": r[5], "result": json.loads(r[6])} for r in rows]
            for h in out:
                h["result"]["id"] = h["id"]
                # Versions made before scores were kept with them.
                if "score" not in h["result"]:
                    h["result"]["score"] = PREP.score_tailored(key, h["tex"])
            return self._json(200, out)

        if path == "/api/tailored/edit":
            # One version's pieces for the editor, and its LaTeX.
            row = tailored_row((q.get("id") or [""])[0][:40])
            src = OUT_DIR / row["tex"] if row else None
            if not src or not src.is_file():
                return self._err(HTTPStatus.NOT_FOUND, "That version isn't stored any more")
            tex = src.read_text(encoding="utf-8")
            try:
                got = resume_edit.pieces(tex)
            except ValueError as e:
                got = {"entries": [], "skills": [], "problem": str(e)}
            return self._json(200, {"id": row["id"], "key": row["key"], **got, "source": tex})

        if path == "/api/raise":
            # What would raise one job's match score, for the Tailor dialog.
            got = PREP.raise_score((q.get("key") or [""])[0][:600])
            return self._json(200, got) if got else self._err(HTTPStatus.NOT_FOUND, "No score for this job yet")

        if path == "/api/sent":
            # {job key: the resume its application went out with}, for the dashboard's applied jobs.
            return self._json(200, PREP.sent())

        if path == "/api/queue":
            return self._json(200, {**PREP.summary(), "items": PREP.items(),
                                    # Recent applied/dismissed, so the dashboard's own marks catch up.
                                    "done": PREP.items(("applied", "dismissed"), since=time.time() - 14 * 86400)})

        if path == "/api/resume/entries":
            if not self._origin_ok(allow_extension=True):
                return self._err(HTTPStatus.FORBIDDEN, "Only the Onward extension can ask for this")
            return self._resume_entries((q.get("url") or [""])[0][:2000])

        if path == "/api/autoapply/next":
            # Auto-apply: the next application the extension opens (autoapply.py).
            if not self._origin_ok(allow_extension=True):
                return self._err(HTTPStatus.FORBIDDEN, "Only the Onward extension can ask for this")
            return self._json(200, AUTO.next_run())

        if path == "/api/autoapply/activity":
            # The dashboard's list of what auto-apply did, with every answer it sent.
            raw = (q.get("days") or ["7"])[0]
            days = min(max(int(raw), 1), 60) if raw.isdigit() else 7
            return self._json(200, AUTO.activity(days))

        if path == "/api/apply/next":
            # "Next job" in the autofill panel: after the job whose form this tab shows.
            if not self._origin_ok(allow_extension=True):
                return self._err(HTTPStatus.FORBIDDEN, "Only the Onward extension can ask for this")
            key = (q.get("key") or [""])[0][:500]
            if not key:
                job = job_by_url((q.get("url") or [""])[0][:2000])
                key = job["key"] if job else ""
            return self._json(200, {"key": key, "next": next_job(key)})

        if path == "/api/job/keywords":
            # The posting's checklist the match score uses, so autofill adds the skills this job asks for.
            if not self._origin_ok(allow_extension=True):
                return self._err(HTTPStatus.FORBIDDEN, "Only the Onward extension can ask for this")
            return self._json(200, job_keywords((q.get("url") or [""])[0][:2000]))

        if path == "/api/kit":
            if not self._origin_ok(allow_extension=True):
                return self._err(HTTPStatus.FORBIDDEN, "Only the Onward extension can ask for this")
            return self._json(200, kit_payload())

        if path == "/api/account":
            # The extension only: the dashboard never reads the password back.
            if self.headers.get("Origin") in ORIGINS or not self._origin_ok(allow_extension=True):
                return self._err(HTTPStatus.FORBIDDEN, "Only the Onward extension can ask for this")
            acct = account_for((q.get("url") or [""])[0][:2000])
            if not acct:
                return self._err(HTTPStatus.NOT_FOUND, "No account password saved in the Apply kit")
            return self._json(200, acct)

        if path == "/api/prepared":
            if not self._origin_ok(allow_extension=True):
                return self._err(HTTPStatus.FORBIDDEN, "Only the Onward extension can ask for this")
            return self._prepared((q.get("url") or [""])[0][:2000])

        if path.startswith("/sent/"):
            # A kept copy of the resume an application went out with.
            name = path[len("/sent/"):]
            f = PREP.sent_dir() / name
            if not FILE_NAME.match(name) or not name.endswith(".pdf") or not f.is_file():
                return self._err(HTTPStatus.NOT_FOUND, "Not found")
            return self._send(200, f.read_bytes(), "application/pdf", {"Content-Disposition": f'inline; filename="{name}"'})
        if path.startswith("/files/"):
            name = path[len("/files/"):]
            if not FILE_NAME.match(name):
                return self._err(HTTPStatus.BAD_REQUEST, "Bad file name")
            # FILE_NAME allows no separators, so the file is in OUT_DIR. Not
            # resolve(): under Windows app isolation it can name the redirected
            # copy for the file but not for the folder.
            f = OUT_DIR / name
            if not f.is_file():
                return self._err(HTTPStatus.NOT_FOUND, "Not found")
            if name.endswith(".pdf"):
                # A tailored resume downloads under the name it's attached with.
                conn = db()
                try:
                    row = conn.execute("SELECT j.company FROM tailored t JOIN jobs j ON j.key = t.job_key "
                                       "WHERE t.pdf = ?", (name,)).fetchone()
                finally:
                    conn.close()
                shown = resume_file_name(row[0]) if row else name
                return self._send(200, f.read_bytes(), "application/pdf",
                                  {"Content-Disposition": f'inline; filename="{shown}"'})
            return self._send(200, f.read_bytes(), "application/x-tex; charset=utf-8",
                              {"Content-Disposition": f'attachment; filename="{name}"'})

        return self._err(HTTPStatus.NOT_FOUND, "Not found")

    # -- POST
    def _refuse(self, msg: str) -> None:
        """403 for a POST, after reading its body: answering an unread request
        makes Windows abort the connection, so the client never sees why."""
        length = int(self.headers.get("Content-Length") or 0)
        if 0 < length <= MAX_BODY:
            self.rfile.read(length)
        self.close_connection = True
        self._err(HTTPStatus.FORBIDDEN, msg)

    def do_POST(self):
        if not self._host_ok():
            return self._refuse("Bad host")
        path = urlparse(self.path).path
        if not self._origin_ok(allow_extension=path in ("/api/draft", "/api/answers", "/api/applied", "/api/state",
                                                        "/api/autoapply/report", "/api/autoapply/result")):
            return self._refuse("Requests must come from the dashboard")
        data = self._body()
        if data is None:
            return

        if path == "/api/settings":
            return self._settings(data)
        if path == "/api/undo":
            return self._undo(str(data.get("id", ""))[:40])
        if path == "/api/keys":
            return self._keys(data)
        if path == "/api/estimate":
            return self._estimate(data)
        if path == "/api/titles/check":
            return self._titles_check(data)
        if path == "/api/titles/suggest":
            return self._titles_suggest(data)
        if path.startswith("/api/companies/"):
            return self._companies(path.rsplit("/", 1)[-1], data)
        if path == "/api/draft":
            return self._draft(data)
        if path == "/api/answers":
            return self._answers(data)
        if path == "/api/autoapply/report":
            # A page the extension filled for an auto-apply run: what to do next.
            run_id = str(data.get("run_id", ""))[:40]
            if not run_id:
                return self._err(HTTPStatus.BAD_REQUEST, "Expected run_id")
            try:
                return self._json(200, AUTO.report(run_id, data))
            except Exception as e:      # a page Onward can't read is the user's to finish, never a dropped request
                log(f"autoapply report {run_id} failed:\n{traceback.format_exc()}")
                return self._json(200, {"action": "hold", "reasons": [f"Onward couldn't read this page ({type(e).__name__})"]})
        if path == "/api/autoapply/retry":
            # The dashboard's Try again: one run, or every held or failed one.
            n = AUTO.retry(str(data.get("run_id") or "")[:40])
            if n:
                PREP.wake.set()         # the queue's worker reads postings held by the fit check again
            return self._json(200, {"retried": n})
        if path == "/api/autoapply/result":
            ok = AUTO.result(str(data.get("run_id", ""))[:40], str(data.get("outcome", ""))[:20],
                             str(data.get("detail", ""))[:500])
            return self._json(200 if ok else 404, {"ok": ok})
        if path == "/api/applied":
            return self._applied(data)

        if path == "/api/state":
            key, at = data.get("key"), data.get("at")
            if key not in kit.CLEAN or not isinstance(at, (int, float)) or isinstance(at, bool):
                return self._err(HTTPStatus.BAD_REQUEST, "Expected a key and when it changed")
            try:
                return self._json(200, kit.save(key, data.get("value"), float(at)))
            except ValueError as e:
                return self._err(HTTPStatus.BAD_REQUEST, str(e))

        if path == "/api/scoring":
            if data.get("remove") is True and isinstance(data.get("at"), (int, float)):
                return self._json(200, {"ok": PREP.remove_scoring(float(data["at"]))})
            if len(str(data.get("text", ""))) < 200:
                return self._err(HTTPStatus.BAD_REQUEST, "No resume text")
            if not PREP.save_scoring(data):
                return self._json(HTTPStatus.CONFLICT, {"error": "A newer resume is saved", "stale": True})
            return self._json(200, {"ok": True})
        if path == "/api/prep/settings":
            before = STORE.section("queue")
            s = PREP.save_settings(data)
            uid = remember("settings", "the apply queue settings", {"before": {"queue": before}}) if s != before else None
            return self._json(200, {**s, "undo": uid})
        if path == "/api/queue/choice":
            choice = data.get("choice")
            if choice not in ("tailored", "master"):
                return self._err(HTTPStatus.BAD_REQUEST, "choice must be tailored or master")
            key = str(data.get("key", ""))
            done = queue_undo([key], "the resume choice")
            if not PREP.set_choice(key, choice):
                return self._err(HTTPStatus.NOT_FOUND, "This job has no tailored resume any more. "
                                 "Reload the queue to see where it stands.")
            return self._json(200, {"ok": True, "undo": done()})
        if path == "/api/account":
            # The job sites' account password, typed into the Apply kit; empty removes it.
            pw = str(data.get("password") or "")
            if not pw:
                ai.delete_key(ACCOUNT_SECRET)
            else:
                problem = account_password_problem(pw)
                if problem:
                    return self._err(HTTPStatus.BAD_REQUEST, problem)
                ai.save_secret(ACCOUNT_SECRET, pw)
            return self._json(200, ai.key_status(ACCOUNT_SECRET))
        if path == "/api/tailored/edit":
            tid = str(data.get("id", ""))[:40]
            if not tailored_row(tid):
                return self._err(HTTPStatus.NOT_FOUND, "That version isn't stored any more")
            source = data.get("source")
            if source is not None:
                if not isinstance(source, str) or len(source) > MAX_SOURCE or "\\begin{document}" not in source:
                    return self._err(HTTPStatus.BAD_REQUEST, "Expected the whole LaTeX document")
            elif not isinstance(data.get("edits"), dict):
                return self._err(HTTPStatus.BAD_REQUEST, "Expected the edits")
            return self._json(202, {"id": submit_edit({"id": tid, "edits": data.get("edits"), "source": source})})
        if path == "/api/tailored/use":
            # A version from the Tailor dialog's list becomes the job's resume.
            key, tid = str(data.get("key", ""))[:600], str(data.get("id", ""))[:40]
            conn = db()
            try:
                ok = conn.execute("SELECT 1 FROM tailored WHERE id = ? AND job_key = ?", (tid, key)).fetchone()
            finally:
                conn.close()
            if not ok:
                return self._err(HTTPStatus.NOT_FOUND, "That version isn't stored any more")
            done = queue_undo([key], "using that version")
            PREP.use_tailored(key, tid)
            return self._json(200, {"ok": True, "undo": done()})
        if path == "/api/queue/retry":
            key = str(data.get("key", ""))
            done = queue_undo([key], "the retry")
            PREP.retry(key)
            return self._json(200, {"ok": True, "undo": done()})
        if path == "/api/apply/list":
            # The dashboard's list from the job whose Apply was clicked on down.
            keys = [str(k)[:500] for k in (data.get("keys") or []) if k][:500]
            set_apply_list(keys)
            return self._json(200, {"ok": True, "count": len(keys)})

        if path == "/api/marks":
            # The dashboard's Applied / Dismiss marks, so the queue skips those jobs.
            marks = data.get("marks") if isinstance(data.get("marks"), dict) else {}
            marks = {str(k)[:500]: v for k, v in list(marks.items())[:5000] if v in ("applied", "dismissed", None)}
            # A click marks one job; the bulk sync of older marks isn't a change to undo.
            done = queue_undo(list(marks), "the mark") if len(marks) <= 20 else None
            recorded: list[str] = []
            n = PREP.mark_many(marks, recorded)
            return self._json(200, {"ok": True, "matched": n, "undo": done(recorded) if done else None})

        if path == "/api/about":
            # The applicant's own notes on interests and motivations, used by
            # drafted answers. Kept in resume/, which never leaves this machine.
            before = file_state(tailor.about_path())
            tailor.save_about_me(str(data.get("text", "")))
            changed = file_state(tailor.about_path()) != before
            return self._json(200, {"ok": True, "undo": remember("files", "your About me notes", {"files": before})
                                    if changed else None})

        if path == "/api/app/run":
            if not SCHEDULER.run_now("dashboard"):
                return self._err(HTTPStatus.CONFLICT, "A job search is already running")
            return self._json(202, app_payload())
        if path == "/api/extension/install":
            try:
                install_in_firefox()
            except LookupError as e:
                return self._err(HTTPStatus.NOT_FOUND, str(e))
            except Exception as e:      # OSError, or open timing out on macOS
                return self._err(HTTPStatus.INTERNAL_SERVER_ERROR, f"Couldn't open Firefox: {e}")
            return self._json(200, {"ok": True})
        if path == "/api/app/tectonic":
            # The user agreed in the dashboard to download Tectonic.
            if not texengine.tectonic_asset():
                return self._err(HTTPStatus.BAD_REQUEST, "Tectonic has no download for this computer")
            texengine.DOWNLOAD.start()
            return self._json(202, texengine.status())

        if path == "/api/master/outline":
            # Text read from a PDF or text resume, as an outline the user can correct.
            text = str(data.get("text", ""))[:200_000]
            if len(text.strip()) < 200:
                return self._err(HTTPStatus.BAD_REQUEST, "No resume text")
            return self._json(200, {"outline": resume_import.text_to_outline(text)})

        if path == "/api/facts":
            return self._save_facts(str(data.get("text", ""))[:200_000])

        if path == "/api/facts/import":
            # A longer or older resume, as fact sheet lines for what the master doesn't have.
            if not MASTER.exists():
                return self._err(HTTPStatus.CONFLICT, "Upload your resume first: the fact sheet adds to it")
            try:
                outline = resume_import.tex_to_outline(str(data["tex"])) if data.get("tex") \
                    else resume_import.text_to_outline(str(data.get("text", ""))[:200_000])
                return self._json(200, {"text": facts.extras(MASTER.read_text(encoding="utf-8"), outline)})
            except (ValueError, KeyError) as e:
                return self._err(HTTPStatus.UNPROCESSABLE_ENTITY, f"Couldn't read that resume: {e}")

        if path == "/api/master":
            tex = str(data.get("tex", ""))
            if "outline" in data:
                # A PDF or text resume, as the outline the user checked: made into a .tex master.
                try:
                    tex = resume_import.outline_to_tex(str(data["outline"])[:200_000])
                except ValueError as e:
                    return self._err(HTTPStatus.UNPROCESSABLE_ENTITY, str(e))
            # With a role, the resume becomes that role's own master.
            role = str(data.get("role") or "")[:40]
            if role and role not in {r["id"] for r in STORE.load()["roles"]}:
                return self._err(HTTPStatus.BAD_REQUEST, "Unknown role")
            # The PDF is kept next to the tailored ones, so the user can look at it.
            preview = OUT_DIR / (f"master-{role}-preview.pdf" if role else "master-preview.pdf")
            old_preview = file_state(preview)
            try:
                res = rt.parse(tex)
                pages = rt.compile_pdf(tex, preview)
            except (ValueError, rt.CompileError) as e:
                return self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {
                    "error": f"Couldn't use this resume: {e}",
                    "no_engine": texengine.pick(rt.engine_for(tex)) is None})
            RESUME_DIR.mkdir(parents=True, exist_ok=True)
            target = RESUME_DIR / f"master-{role}.tex" if role else MASTER
            # Undo puts back the previous master, its details and its preview.
            before = {**file_state(target, target.with_suffix(".json")), **old_preview}
            roles_before = STORE.load()["roles"] if role else None
            target.write_text(tex, encoding="utf-8")
            # The preview is the master as the extension attaches it.
            cached = master_pdf_path(target, tex)
            if cached and preview.exists():
                cached.write_bytes(preview.read_bytes())
                drop_old_master_pdfs(target, cached)
            target.with_suffix(".json").write_text(json.dumps({"name": str(data.get("name", "master.tex"))[:200],
                                                               "uploaded": time.time(), "pages": pages}), encoding="utf-8")
            if role:
                set_role_resume(role, target.name)
            PREP.poke()
            uid = remember("files", "the new master resume",
                           {"files": before, **({"settings": {"roles": roles_before}} if role else {})})
            return self._json(200, {**rt.summary(res), "pages": pages, "name": data.get("name"),
                                    "preview": f"/files/{preview.name}", "undo": uid})

        if path in ("/api/tailor", "/api/prompt"):
            role = str(data.get("role") or "")[:40]
            key = str(data.get("key", ""))
            master = tailor_master(role, key)
            if not master.exists():
                return self._err(HTTPStatus.CONFLICT, "Upload your master .tex resume first")
            row = job_row(key) or {}
            jd = str(data.get("jd") or row.get("description") or "")
            params = {"key": key, "jd": jd, "company": row.get("company", data.get("company", "")),
                      "title": row.get("title", data.get("title", "")),
                      "backend": str(data.get("backend") or STORE.section("tailoring")["backend"]),
                      "answer": data.get("answer"), "instruction": tailor.clean_instruction(data.get("instruction")),
                      "master": str(master), "level": tailor_level(data)}
            if path == "/api/prompt":
                try:
                    prompt = tailor.build_manual_prompt(facts.source(master), params, jd,
                                                        params["level"], confirmed=PREP.confirmed_skills())
                except ValueError as e:
                    return self._err(HTTPStatus.UNPROCESSABLE_ENTITY, str(e))
                return self._json(200, {"prompt": prompt})
            if params["backend"] not in set(tailor.BACKENDS) | {"manual"}:
                return self._err(HTTPStatus.BAD_REQUEST, "Unknown backend")
            if len(jd.strip()) < 200:
                return self._err(HTTPStatus.UNPROCESSABLE_ENTITY,
                                 "No job description saved for this posting. Paste it into the box first.")
            if params["instruction"] and params["backend"] == "chatgpt" and not PREP.reserve_run():
                return self._err(HTTPStatus.TOO_MANY_REQUESTS,
                                 "Today's ChatGPT runs for Onward are used up. Raise the limit in the apply queue settings, "
                                 "or pick another model.")
            return self._json(202, {"id": submit(params)})

        return self._err(HTTPStatus.NOT_FOUND, "Not found")

    def _settings(self, data: dict):
        """Saves settings ({"settings": {...}}, whole or in part). Anything
        invalid rejects the save with the list of problems."""
        patch = data.get("settings")
        if not isinstance(patch, dict):
            return self._err(HTTPStatus.BAD_REQUEST, "Expected {\"settings\": {...}}")
        patch.pop("version", None)
        chosen = patch.get("chatgpt")
        if isinstance(chosen, dict) and ({"model", "effort"} & set(chosen)):
            cur = STORE.load()["chatgpt"]
            try:
                tailor.codex_choice(str(chosen.get("model", cur["model"])), str(chosen.get("effort", cur["effort"])))
            except tailor.BackendError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e), "errors": [str(e)]})
        # Auto-apply runs only with the claim checks on, and only on a plan that has it.
        if {"autoapply", "tailoring"} & set(patch):
            merged = config.merge(STORE.load(), patch)
            why = autoapply.can_enable(merged) if merged["autoapply"]["enabled"] else None
            if why:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": why, "errors": [why]})
        try:
            uid = save_settings(patch, str(data.get("label") or "the settings change")[:80])
        except config.SettingsError as e:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "Some settings aren't valid. Fix the ones listed and save again.",
                                                       "errors": e.errors})
        PREP.poke()
        if set(patch) - {"setup", "app", "ui"}:      # neither changes the job list
            schedule_render()
        return self._json(200, {**settings_payload(), "undo": uid})

    def _save_facts(self, text: str):
        """The fact sheet, checked against the resume it adds to: drawn into it
        and compiled, so a sheet that would break tailoring isn't saved."""
        report = {"entries": [], "bullets": {}, "skills": 0, "unused": facts.parse(text).unused, "short": []}
        if MASTER.exists() and text.strip():
            try:
                tex, report = facts.combine(MASTER.read_text(encoding="utf-8"), text, tailor.min_bullets())
                rt.compile_pdf(tex)
            except (ValueError, rt.CompileError) as e:
                return self._err(HTTPStatus.UNPROCESSABLE_ENTITY, f"Couldn't add this fact sheet to your resume: {e}")
        before = file_state(FACTS)
        RESUME_DIR.mkdir(parents=True, exist_ok=True)
        if text.strip():
            FACTS.write_text(text, encoding="utf-8")
        else:
            FACTS.unlink(missing_ok=True)
        uid = remember("files", "the fact sheet", {"files": before})
        PREP.poke()
        return self._json(200, {**report, "undo": uid})

    def _undo(self, uid: str):
        """Put back what an earlier change replaced (undo.py)."""
        conn = db()
        try:
            kind, label, payload = undo.take(conn, uid)
        except undo.Gone:
            return self._err(HTTPStatus.GONE, "This can't be undone any more: it was undone already, or it's over a week old.")
        finally:
            conn.close()
        try:
            out = UNDO_APPLY[kind](payload, uid)
        except UndoFailed as e:
            return self._err(HTTPStatus.CONFLICT, str(e))
        except Exception as e:
            log(f"undo {uid} ({kind}) failed:\n{traceback.format_exc()}")
            conn = db()
            try:
                undo.release(conn, uid)
            finally:
                conn.close()
            return self._err(HTTPStatus.INTERNAL_SERVER_ERROR, f"Couldn't undo {label} ({e}). Nothing was lost; try Undo again.")
        return self._json(200, {"ok": True, "label": label, **out})

    def _keys(self, data: dict):
        """Save ({"provider", "key"}) or remove ({"provider", "key": ""}) an
        API key. The answer says only whether one is saved now."""
        provider = str(data.get("provider", ""))
        if provider not in ai.PROVIDERS:
            return self._err(HTTPStatus.BAD_REQUEST, "Unknown provider")
        key = str(data.get("key") or "")
        # The key being replaced is kept in memory only, for Undo.
        old = ai.get_key(provider) if ai.key_status(provider)["where"] in ("keychain", "file") else None

        def undo_id() -> str:
            uid = remember("key", f"the {pricing.PROVIDER_NAMES[provider]} key change", {"provider": provider})
            undo.keep_secret(uid, old)
            return uid
        if not key.strip():
            ai.delete_key(provider)
            PREP.poke()
            return self._json(200, {"provider": provider, "key": ai.key_status(provider), "warning": "",
                                    "undo": undo_id() if old else None})
        try:
            key = ai.clean_key(key)
        except ValueError as e:
            return self._err(HTTPStatus.BAD_REQUEST, str(e))
        problem = ai.verify_key(provider, key)
        warning = ""
        if problem == "connection":
            warning = "Saved, but it couldn't be checked: no connection to the provider."
        elif problem:
            return self._err(HTTPStatus.UNPROCESSABLE_ENTITY, problem)
        ai.save_key(provider, key)
        PREP.poke()
        return self._json(200, {"provider": provider, "key": ai.key_status(provider), "warning": warning, "undo": undo_id()})

    def _titles_check(self, data: dict):
        """The role editor's title keyword helper: notes on lines that won't
        do what they seem to, and which line decides a sample title."""
        raw = data.get("lines")
        lines = [str(x)[:1000] for x in raw[:200]] if isinstance(raw, list) else []
        out = {"warnings": filters.keyword_warnings(lines)}
        title = str(data.get("title") or "").strip()[:300]
        if title:
            line, keep = filters.TitleRules(lines).decide(title)
            wanted = data.get("seniority")
            levels = sorted(filters.title_levels(title))
            out["title"] = {"line": None if line is None else line + 1, "text": None if line is None else lines[line].strip(),
                            "keep": keep, "levels": levels,
                            "level_ok": bool(set(levels) & set(wanted)) if isinstance(wanted, list) else None}
        return self._json(200, out)

    def _titles_suggest(self, data: dict):
        """Words the role editor could add to the title keywords as they stand:
        to keep titles the last week's postings had that no line keeps, and to
        leave out titles the person passed on."""
        raw = data.get("lines")
        lines = [str(x)[:1000] for x in raw[:200]] if isinstance(raw, list) else []
        seniority = [str(x) for x in data.get("seniority") or []][:10] if isinstance(data.get("seniority"), list) else []
        role = str(data.get("role") or "")[:40]
        week = time.time() - 7 * 86400
        counts: dict[str, int] = {}
        conn = db()
        try:
            # Titles the radar left out when it searched boards itself, and feed
            # postings stored here that no role keeps.
            for sql in ("SELECT title, n FROM title_misses WHERE last >= ?",
                        "SELECT title, COUNT(*) FROM jobs WHERE roles = '[]' AND last_seen >= ? GROUP BY title"):
                try:
                    for title, n in conn.execute(sql, (week,)):
                        counts[title] = counts.get(title, 0) + n
                except sqlite3.OperationalError:    # no run since the table or column came
                    pass
        finally:
            conn.close()
        misses = list(counts.items())
        bad, good = PREP.title_feedback(role, kit.value("marks"))
        return self._json(200, {"keep": filters.keep_suggestions(lines, misses, seniority),
                                "drop": filters.drop_suggestions(lines, bad, good),
                                "learned_from": {"missed": sum(n for _, n in misses), "passed_on": len(bad), "others": len(good)}})

    def _estimate(self, data: dict):
        """What tailoring one job would cost on a paid API, before running it.
        {"cost": null} for the subscription logins and manual paste."""
        backend = str(data.get("backend", ""))
        provider = pricing.API_BACKENDS.get(backend)
        if not provider:
            return self._json(200, {"cost": None})
        role = str(data.get("role") or "")[:40]
        if not master_path(role).exists():
            return self._err(HTTPStatus.CONFLICT, "Upload your master .tex resume first")
        key = str(data.get("key", ""))
        row = job_row(key) or {}
        jd = str(data.get("jd") or row.get("description") or "")
        job = {"company": row.get("company", data.get("company", "")), "title": row.get("title", data.get("title", "")),
               "instruction": tailor.clean_instruction(data.get("instruction"))}
        try:
            est = tailor.estimate_tailor(facts.source(master_path(role)), job, jd, backend,
                                         tailor_level(data), confirmed=PREP.confirmed_skills())
        except ValueError as e:
            return self._err(HTTPStatus.UNPROCESSABLE_ENTITY, str(e))
        budget = ai.settings(provider)["monthly_budget"]
        spent = ai.spent(provider)
        return self._json(200, {**est, "budget": budget, "spent": round(spent, 4),
                                "over_budget": spent + est["cost"] > budget})

    def _companies(self, action: str, data: dict):
        c = STORE.section("companies")
        if action == "lookup":
            return self._json(200, lookup_link(str(data.get("url", ""))))
        if action == "lookup-many":
            # Several links at once: looked up in the background, results by /api/lookup/<id>.
            urls = data.get("urls")
            if not isinstance(urls, list) or not urls or not all(isinstance(u, str) for u in urls):
                return self._err(HTTPStatus.BAD_REQUEST, "Expected a list of links")
            urls = list(dict.fromkeys(u.strip()[:2000] for u in urls if u.strip()))
            if not urls:
                return self._err(HTTPStatus.BAD_REQUEST, "Expected a list of links")
            if len(urls) > MAX_LINKS:
                return self._err(HTTPStatus.BAD_REQUEST, f"Paste up to {MAX_LINKS} links at a time")
            return self._json(202, {"id": submit_lookups(urls)})
        if action == "add-many":
            return self._add_many(c, data.get("boards"))
        source, token = str(data.get("source", "")), str(data.get("token", "")).strip()[:300]
        if action in ("add", "remove", "restore"):
            if source not in config.SOURCES or not token:
                return self._err(HTTPStatus.BAD_REQUEST, "Unknown board")
            board = f"{source}:{token}"
            if action == "add":
                # Checked again here: only boards that answer are saved.
                res = ats.check(ats.Board(source, token))
                if not res["ok"]:
                    return self._err(HTTPStatus.UNPROCESSABLE_ENTITY, res["error"])
                add_board(c, source, token, str(data.get("name") or "").strip()[:120])
            elif action == "remove":
                if token in c["added"].get(source, []):
                    c["added"][source] = [t for t in c["added"][source] if t != token]
                elif board not in c["removed"]:
                    c["removed"].append(board)
            else:
                c["removed"] = [r for r in c["removed"] if r != board]
        elif action in ("block", "unblock"):
            name = str(data.get("name", "")).strip()[:120]
            if not name:
                return self._err(HTTPStatus.BAD_REQUEST, "No company name")
            key = filters.norm_company(name)
            c["blocked"] = [b for b in c["blocked"] if filters.norm_company(b) != key]
            if action == "block":
                c["blocked"].append(name)
        else:
            return self._err(HTTPStatus.NOT_FOUND, "Not found")
        try:
            uid = save_settings({"companies": c}, "the company change")
        except config.SettingsError as e:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "Couldn't save that", "errors": e.errors})
        if action in ("block", "unblock"):
            schedule_render()
        return self._json(200, {**company_list(), "undo": uid})

    def _add_many(self, c: dict, boards):
        """Adds several boards in one change (one undo). Each must answer: a
        lookup that found it answering in the last half hour counts, the
        rest are checked now. Those that don't are reported, not saved."""
        if not isinstance(boards, list) or not boards or len(boards) > MAX_LINKS * 2:
            return self._err(HTTPStatus.BAD_REQUEST, "Expected the boards to add")
        want = []
        for b in boards:
            source = str((b or {}).get("source", "")) if isinstance(b, dict) else ""
            token = str(b.get("token", "")).strip()[:300] if isinstance(b, dict) else ""
            if source not in config.SOURCES or not token:
                return self._err(HTTPStatus.BAD_REQUEST, "Unknown board")
            want.append((source, token, str(b.get("name") or "").strip()[:120]))
        unchecked = [(s, t) for s, t, _ in want if not recently_checked(f"{s}:{t}")]
        answers = dict(zip(unchecked, LOOKUP_EXECUTOR.map(lambda st: ats.check(ats.Board(*st)), unchecked)))
        added, failed = [], []
        for source, token, name in want:
            res = answers.get((source, token))
            if res is not None and not res["ok"]:
                failed.append({"board": f"{source}:{token}", "name": name or token, "error": res["error"]})
                continue
            add_board(c, source, token, name)
            added.append(f"{source}:{token}")
        uid = None
        if added:
            try:
                uid = save_settings({"companies": c}, f"adding {len(added)} compan{'y' if len(added) == 1 else 'ies'}")
            except config.SettingsError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "Couldn't save that", "errors": e.errors})
        return self._json(200, {**company_list(), "added": added, "failed": failed, "undo": uid})

    def _prepared(self, page_url: str):
        """The resume and drafted answers prepared for the job behind an
        application form. The resume is sent inline so the extension can
        attach it; without a prepared one it attaches its stored master."""
        job = job_by_url(page_url)
        if not job:
            return self._err(HTTPStatus.NOT_FOUND, "Onward doesn't know this job")
        p = PREP.prepared(job["key"]) or {"state": None, "choice": "master", "pdf": None, "answers": []}
        pdf = p.pop("pdf") or master_pdf(PREP.master_for(job_roles(job["key"])), wait=False)
        return self._json(200, {"job": {"key": job["key"], "company": job["company"], "title": job["title"]},
                                **p, "resume": attached(pdf, resume_file_name(job["company"])) if pdf else None,
                                "salary": kit.desired_salary(job.get("pay_min"), job.get("pay_max"), kit.value("answers"))})

    def _resume_entries(self, page_url: str):
        """Work history and education from the master resume behind the job
        at page_url (its role's own master when it has one), for filling
        Work Experience and Education sections field by field."""
        job = job_by_url(page_url) if page_url else None
        path = PREP.master_for(job_roles(job["key"])) if job else MASTER
        if not path.exists():
            return self._err(HTTPStatus.NOT_FOUND, "Upload your master .tex resume in the dashboard first")
        try:
            return self._json(200, rt.history(rt.parse(path.read_text(encoding="utf-8"))))
        except ValueError as e:
            return self._err(HTTPStatus.UNPROCESSABLE_ENTITY, f"Couldn't read your resume: {e}")

    def _applied(self, data: dict):
        """The extension saw the ATS's "application received" page."""
        key = str(data.get("key", ""))[:500]
        if not key:
            job = job_by_url(str(data.get("url", ""))[:2000])
            key = job["key"] if job else ""
        if not key or not PREP.mark(key, "applied"):
            return self._err(HTTPStatus.NOT_FOUND, "Onward doesn't know this job")
        return self._json(200, {"ok": True, "key": key, "next": next_job(key)})

    def _draft(self, data: dict):
        if not MASTER.exists():
            return self._err(HTTPStatus.CONFLICT, "Upload your master .tex resume in the dashboard first")
        backend = str(data.get("backend") or STORE.section("tailoring")["draft_backend"])
        if backend not in set(tailor.DRAFT_BACKENDS) | {"manual"}:
            return self._err(HTTPStatus.BAD_REQUEST, "Drafting works with " + ", ".join(tailor.DRAFT_BACKENDS) + " or manual")
        question = str(data.get("question", "")).strip()[:2000]
        if not question:
            return self._err(HTTPStatus.BAD_REQUEST, "No question to answer")
        row = job_by_url(str(data.get("url", ""))[:2000]) or {}
        try:
            max_chars = max(0, min(int(data.get("max_chars") or 0), 20000))
        except (TypeError, ValueError):
            max_chars = 0
        params = {"backend": backend, "question": question, "max_chars": max_chars,
                  "context": str(data.get("context", ""))[:2000],
                  "company": row.get("company") or str(data.get("company", ""))[:200],
                  "title": row.get("title") or str(data.get("title", ""))[:300],
                  "jd": row.get("description") or str(data.get("jd", ""))[:30000],
                  # A redraft: what to change, and the answer it changes.
                  "note": tailor.clean_instruction(data.get("note")), "previous": str(data.get("previous") or "")[:20000],
                  # The applicant's own entries relevant to this job, picked by the extension.
                  "entries": str(data.get("entries") or "")[:6000]}
        if backend == "manual":
            prompt = tailor.build_draft_prompt(facts.source(MASTER),
                                               {"company": params["company"], "title": params["title"]},
                                               question, params["context"], params["jd"], max_chars,
                                               params["note"], params["previous"], params["entries"])
            return self._json(200, {"prompt": prompt})
        est = None
        if backend in pricing.API_BACKENDS:
            est = tailor.estimate_draft(facts.source(MASTER), {"company": params["company"], "title": params["title"]},
                                        question, params["context"], params["jd"], backend, max_chars, exact=False,
                                        note=params["note"], previous=params["previous"], entries=params["entries"])
        return self._json(202, {"id": submit_draft(params), "estimate": est and est["cost"]})

    def _answers(self, data: dict):
        """Answers for the questions autofill couldn't fill; poll /api/draft/<id>."""
        if not MASTER.exists():
            return self._err(HTTPStatus.CONFLICT, "Upload your master .tex resume in the dashboard first")
        backend = str(data.get("backend") or STORE.section("tailoring")["draft_backend"])
        if backend not in tailor.DRAFT_BACKENDS:
            return self._err(HTTPStatus.BAD_REQUEST, "Answering works with " + ", ".join(tailor.DRAFT_BACKENDS))
        questions = []
        for q in (data.get("questions") or [])[:60]:
            if not isinstance(q, dict) or not str(q.get("question", "")).strip():
                continue
            try:
                max_chars = max(0, min(int(q.get("max_chars") or 0), 20000))
            except (TypeError, ValueError):
                max_chars = 0
            questions.append({"id": str(q.get("id", ""))[:20], "question": str(q["question"])[:1500],
                              "kind": str(q.get("kind", "text"))[:20], "max_chars": max_chars,
                              "context": str(q.get("context", ""))[:800],
                              "options": [str(o)[:300] for o in (q.get("options") or [])[:200]]})
        if not questions:
            return self._err(HTTPStatus.BAD_REQUEST, "No questions to answer")
        profile = kit.with_country(kit.value("profile"))
        row = job_by_url(str(data.get("url", ""))[:2000]) or {}
        params = {"backend": backend, "questions": questions,
                  "profile": {k: str(v)[:300] for k, v in profile.items() if k in tailor.PROFILE_FOR_ANSWERS},
                  "standard": tailor.standard_answers(kit.value("answers")),
                  "company": row.get("company") or str(data.get("company", ""))[:200],
                  "title": row.get("title") or str(data.get("title", ""))[:300],
                  "jd": row.get("description") or str(data.get("jd", ""))[:30000],
                  "entries": str(data.get("entries") or "")[:6000]}
        return self._json(202, {"id": submit_draft(params)})


def prepare(render_now: bool = True) -> None:
    """Folders, settings and a first dashboard page, before serving. With
    render_now False (the app), a page that needs rebuilding is rebuilt in
    the background once serving starts, and the loading page shows until then."""
    if not STORE.path.exists():
        # A new install: its settings are written before anything else
        # creates files here, so it isn't taken for an older install that
        # has already done the setup steps (config._v3).
        STORE.save(STORE.load(), strict=False)
    for d in (RESUME_DIR, OUT_DIR, DB_PATH.parent, LOG_PATH.parent):
        d.mkdir(parents=True, exist_ok=True)
    STORE.load()
    for w in STORE.warnings:
        log(f"settings: {w}")
    if not radar.page_current(DASHBOARD):        # missing, or built by an older version
        if render_now:
            radar.rerender(STORE)
        else:
            RENDER.update(stale=True, phase="Starting", done=0, total=0)
            schedule_render()


def bind() -> ThreadingHTTPServer:
    """Raises OSError when the port is taken."""
    return ThreadingHTTPServer((HOST, PORT), Handler)


def start_background() -> None:
    threading.Thread(target=_render_loop, name="render", daemon=True).start()
    PREP.start()
    SCHEDULER.start()
    warm_master_pdf()


def main() -> int:
    prepare()
    try:
        httpd = bind()
    except OSError as e:
        log(f"could not bind {HOST}:{PORT}: {e}")
        return 1
    log(f"serving http://{HOST}:{PORT}")
    start_background()
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
