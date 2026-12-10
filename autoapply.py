"""Auto-apply: Onward applies to prepared jobs on its own.

The extension drives the user's real browser; this module decides. A run
goes like this:

1. The queue's worker reads each ready job's posting against the resume
   once, ahead of time (fit_check): apply, skip (with reasons) or unsure.
2. The extension asks for the next run (next_run): the best ready job that
   passed, on a site the extension fills, inside the daily cap, outside
   quiet hours, and not at a company applied to in the last few weeks.
3. On each page it fills, the extension sends what's on the form (report).
   The answers go through answer_check; the reply is "next" (go on),
   "revise" (put in these rewritten answers, then report again), "submit"
   (live mode, final step), "stop" (dry run, final step) or "hold" (the
   user finishes it, with the reasons).
4. It reports how it ended (result).

Every run is kept in autoapply_runs, with each page's fields and answers,
for the dashboard's activity list. Nothing here submits anything itself.
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import uuid
from datetime import datetime
from typing import Callable

import answer_check
import config
import entitlements
import filters
import kit
import notify

SCHEMA = """
CREATE TABLE IF NOT EXISTS autoapply_runs (
    run_id    TEXT PRIMARY KEY,
    job_key   TEXT NOT NULL,
    company   TEXT NOT NULL DEFAULT '',
    title     TEXT NOT NULL DEFAULT '',
    apply_url TEXT NOT NULL DEFAULT '',
    mode      TEXT NOT NULL,             -- dry or live
    state     TEXT NOT NULL,             -- open, running, held, stopped, submitted, confirmed, unconfirmed, error, timeout
    started   REAL NOT NULL,
    updated   REAL NOT NULL,
    finished  REAL,
    step      INTEGER NOT NULL DEFAULT 0,
    reasons   TEXT NOT NULL DEFAULT '[]',
    pages     TEXT NOT NULL DEFAULT '[]', -- [{step, url, fields, needs}] as each page was reported
    answers   TEXT NOT NULL DEFAULT '[]', -- [{label, answer, source, problems, rewritten}] as checked
    checked   TEXT NOT NULL DEFAULT '{}'  -- {label: answer} that passed, so a page reported again isn't checked twice
);
CREATE INDEX IF NOT EXISTS autoapply_job ON autoapply_runs(job_key);
CREATE INDEX IF NOT EXISTS autoapply_started ON autoapply_runs(started);
CREATE TABLE IF NOT EXISTS autoapply_fit (
    job_key TEXT PRIMARY KEY,
    verdict TEXT NOT NULL,               -- apply, skip or unsure
    reasons TEXT NOT NULL DEFAULT '[]',
    at      REAL NOT NULL
);
"""

# Sites whose forms the extension fills (its manifest's host permissions).
SUPPORTED = re.compile(r"^https://(?:[\w-]+\.)*(?:greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|"
                       r"myworkdaysite\.com)/", re.I)
# Workday's ".../apply" opens a page asking how to apply (with a resume, manually, from
# a past application), and the posting itself (".../job/<place>/<title>") has an Apply
# button; ".../apply/applyManually" is the form itself.
WORKDAY_START = re.compile(r"^(https://[^/?#]+\.(?:myworkdayjobs|myworkdaysite)\.com/[^?#]*?/apply)/?(?=[?#]|$)", re.I)
WORKDAY_POSTING = re.compile(r"^(https://[^/?#]+\.(?:myworkdayjobs|myworkdaysite)\.com/(?!(?:[^?#]*/)?wday/cxs/)[^?#]*/job/[^?#]+?)/?(?=[?#]|$)", re.I)
DONE = ("submitted", "confirmed", "unconfirmed", "stopped")     # count toward the day's applications
ACTIVE = ("open", "running")
RETRYABLE = ("held", "error", "timeout")     # runs the user can send back to try again
STALE = 15 * 60             # a run with no report for this long has stopped
MAX_TRIES = 2               # runs that ended in error or timeout before a job is left to the user
SOURCES_CHECKED = {"ai", "saved", "prepared"}       # answers written for the form, as opposed to kit values

FIT_RULES = """You decide whether a job applicant should apply to one posting, before an application is sent for them automatically. Read the posting against the applicant's resume and what they're looking for. Say "skip" when the posting clearly doesn't fit: it asks for years of experience or a seniority they don't have, needs a security clearance or citizenship they don't have, needs sponsorship they need but the posting refuses, is in a place they didn't ask for, or is not the kind of role they want. Use ABOUT THE APPLICANT for where they live, their work authorization, sponsorship and citizenship: a role in another city fits someone willing to relocate, and a role needing a clearance or US citizenship doesn't fit someone who isn't a US citizen. Say "unsure" when it might fit but something important is unclear. Otherwise say "apply". Give the main reasons as short phrases."""

FIT_SCHEMA = {
    "type": "object",
    "properties": {"verdict": {"type": "string", "enum": ["apply", "skip", "unsure"]},
                   "reasons": {"type": "array", "items": {"type": "string"}}},
    "required": ["verdict", "reasons"],
    "additionalProperties": False,
}


def enabled(s: dict) -> bool:
    return bool(s.get("enabled")) and entitlements.allowed("auto_apply")


def can_enable(settings: dict) -> str | None:
    """Why auto-apply can't be turned on with these settings, or None."""
    if not entitlements.allowed("auto_apply"):
        return "Auto-apply isn't part of your plan."
    if not settings["tailoring"]["check_claims"]:
        return "Auto-apply needs the claim checks on (Settings, tailoring), so nothing it sends claims what your resume doesn't."
    return None


def supported(url: str) -> bool:
    return bool(SUPPORTED.match(url or ""))


def form_url(url: str) -> str:
    """The address that opens the application form itself."""
    url = url or ""
    if WORKDAY_START.match(url):
        return WORKDAY_START.sub(r"\1/applyManually", url, count=1)
    if "/apply" not in url.split("?")[0].lower():
        return WORKDAY_POSTING.sub(r"\1/apply/applyManually", url, count=1)
    return url


def _short(text, limit: int = 160) -> str:
    """One line of text, cut at a word with an ellipsis when it's long."""
    t = " ".join(str(text).split())
    if len(t) <= limit:
        return t
    cut = t[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.")
    return cut + "…"


def _int(v) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def _company_key(name: str) -> str:
    return filters.norm_company(answer_check._bare(name or ""))


class AutoApply:
    """`connect` opens jobs.db (server.db); `prep` is the queue (prep.Preparer);
    `context_for(key, job)` gathers answer_check.Context for a job; `ask`
    is tailor.ask; `backend` returns the drafting backend's name."""

    def __init__(self, connect: Callable, store: config.Store, prep, context_for: Callable,
                 ask: Callable, backend: Callable[[], str], log: Callable[[str], None] = print,
                 has_password: Callable[[], bool] = lambda: False, applicant: Callable[[], str] = lambda: ""):
        self.connect, self.store, self.prep = connect, store, prep
        self.context_for, self.ask, self.backend, self.log = context_for, ask, backend, log
        self.has_password = has_password
        self.applicant = applicant      # where they live and their standard answers, as lines

    # ------------------------------------------------------------ settings

    def settings(self) -> dict:
        s = dict(self.store.section("autoapply"))
        q = self.store.section("queue")
        s.update(quiet_start=q["quiet_start"], quiet_end=q["quiet_end"])
        return s

    @staticmethod
    def today_start(now: float) -> float:
        d = datetime.fromtimestamp(now)
        return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def done_today(self, conn, now: float) -> int:
        return conn.execute(f"SELECT COUNT(*) FROM autoapply_runs WHERE started >= ? AND state IN ({','.join('?' * len(DONE))})",
                            (self.today_start(now), *DONE)).fetchone()[0]

    # ------------------------------------------------------------ choosing jobs

    def candidates(self, conn, now: float) -> list[dict]:
        """Ready jobs auto-apply may take, best first, before the fit check."""
        s = self.settings()
        gap = now - s["company_gap_days"] * 86400
        recent = {_company_key(r[0]) for r in conn.execute(
            "SELECT j.company FROM prep p JOIN jobs j ON j.key = p.job_key WHERE p.state = 'applied' AND p.applied >= ?",
            (gap,))}
        recent |= {_company_key(r[0]) for r in conn.execute(
            f"SELECT company FROM autoapply_runs WHERE started >= ? AND state IN ({','.join('?' * len(DONE))})",
            (gap, *DONE))}
        tries: dict[str, list[str]] = {}
        for key, state in conn.execute("SELECT job_key, state FROM autoapply_runs WHERE state != 'retried'"):
            tries.setdefault(key, []).append(state)
        out = []
        for it in self.prep.items(("ready",)):
            states = tries.get(it["key"], [])
            if any(st not in ("error", "timeout") for st in states) or len(states) >= MAX_TRIES:
                continue        # applied, held or skipped before, or failed too often
            if (it.get("score") or 0) < s["min_score"] or not supported(it["apply_url"]):
                continue
            if _company_key(it["company"]) in recent:
                continue
            out.append(it)
        return out

    def fit_check(self, limit: int = 3) -> int:
        """Reads the next few candidates' postings against the resume, ahead
        of time, so next_run can answer at once. Called by the queue's worker."""
        s = self.settings()
        if not enabled(s) or not s["fit_check"]:
            return 0
        conn = self.connect()
        try:
            known = {r[0] for r in conn.execute("SELECT job_key FROM autoapply_fit")}
            todo = [it for it in self.candidates(conn, time.time()) if it["key"] not in known][:limit]
        finally:
            conn.close()
        done = 0
        for it in todo:
            verdict, reasons = self._fit(it)
            conn = self.connect()
            try:
                with conn:
                    conn.execute("INSERT OR REPLACE INTO autoapply_fit (job_key, verdict, reasons, at) VALUES (?,?,?,?)",
                                 (it["key"], verdict, json.dumps(reasons), time.time()))
            finally:
                conn.close()
            done += 1
        return done

    def _fit(self, it: dict) -> tuple[str, list[str]]:
        ctx = self.context_for(it["key"], it)
        wants = self.store.section("roles")
        material = (f"JOB: {it['title']} at {it['company']}, {it.get('location') or ''}\n\n"
                    f"WHAT THE APPLICANT IS LOOKING FOR\n" + "\n".join(
                        f"- {r['name']}: levels {', '.join(r.get('seniority') or [])}; visa {json.dumps(r.get('visa') or {})}"
                        for r in wants) + self._about() + f"\n\nRESUME\n{ctx.record[:12000]}\n\nJOB POSTING\n{ctx.jd[:15000]}")
        try:
            raw, _, _ = self.ask(self.backend(), FIT_RULES, material, FIT_SCHEMA, "fit")
        except Exception as e:      # a model that's down leaves the job for later, never applies blindly
            self.log(f"autoapply: fit check failed for {it['key']}: {e}")
            return "unsure", [f"couldn't check the posting ({type(e).__name__})"]
        verdict = (raw or {}).get("verdict")
        reasons = [str(r)[:200] for r in (raw or {}).get("reasons") or []][:6]
        return (verdict if verdict in ("apply", "skip", "unsure") else "unsure"), reasons

    def _about(self) -> str:
        try:
            about = (self.applicant() or "").strip()
        except Exception as e:      # the fit check still runs, just with less to go on
            self.log(f"autoapply: couldn't read the applicant's details: {e}")
            about = ""
        return f"\n\nABOUT THE APPLICANT\n{about}" if about else ""

    # ------------------------------------------------------------ runs

    def next_run(self, now: float | None = None) -> dict:
        """The extension's next application to open, or why there's none."""
        now = time.time() if now is None else now
        s = self.settings()
        if not enabled(s):
            return {"enabled": False}
        conn = self.connect()
        try:
            with conn:
                # A run that stopped reporting has stopped.
                conn.execute(f"UPDATE autoapply_runs SET state = 'timeout', finished = ? WHERE state IN ({','.join('?' * len(ACTIVE))}) "
                             "AND updated < ?", (now, *ACTIVE, now - STALE))
            if conn.execute(f"SELECT 1 FROM autoapply_runs WHERE state IN ({','.join('?' * len(ACTIVE))})", ACTIVE).fetchone():
                return {"enabled": True, "wait": "another application is open"}
            if notify.quiet(datetime.fromtimestamp(now), s["quiet_start"], s["quiet_end"]):
                return {"enabled": True, "wait": "quiet hours"}
            if self.done_today(conn, now) >= s["daily_cap"]:
                return {"enabled": True, "wait": "today's limit reached"}
            fits = {r[0]: (r[1], json.loads(r[2])) for r in conn.execute("SELECT job_key, verdict, reasons FROM autoapply_fit")}
            for it in self.candidates(conn, now):
                verdict, reasons = fits.get(it["key"], ("apply", []) if not s["fit_check"] else (None, []))
                if verdict is None:
                    continue                    # not read yet: the worker reads it next
                if verdict == "skip":
                    self._record(conn, it, "skipped", now, s, ["the posting doesn't fit: " + "; ".join(reasons)])
                    continue
                if verdict == "unsure":
                    self._record(conn, it, "held", now, s, ["unsure the posting fits: " + "; ".join(reasons)])
                    continue
                run_id = self._record(conn, it, "open", now, s, [])
                return {"enabled": True, "run_id": run_id, "key": it["key"], "apply_url": form_url(it["apply_url"]),
                        "mode": "live" if s["live"] else "dry", "attest": bool(s["attest"]),
                        "accounts": bool(s["accounts"]), "company": it["company"], "title": it["title"]}
            return {"enabled": True, "wait": "nothing ready to apply to"}
        finally:
            conn.close()

    def _record(self, conn, it: dict, state: str, now: float, s: dict, reasons: list[str]) -> str:
        run_id = uuid.uuid4().hex[:12]
        with conn:
            conn.execute("INSERT INTO autoapply_runs (run_id, job_key, company, title, apply_url, mode, state, started, "
                         "updated, finished, reasons) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (run_id, it["key"], it["company"], it["title"], it["apply_url"], "live" if s["live"] else "dry",
                          state, now, now, None if state in ACTIVE else now, json.dumps(reasons)))
        return run_id

    def _run(self, conn, run_id: str) -> dict | None:
        cols = ("run_id", "job_key", "company", "title", "apply_url", "mode", "state", "started", "step",
                "reasons", "pages", "answers", "checked")
        row = conn.execute(f"SELECT {', '.join(cols)} FROM autoapply_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            return None
        r = dict(zip(cols, row))
        for k in ("reasons", "pages", "answers", "checked"):
            r[k] = json.loads(r[k])
        return r

    def _save(self, conn, run_id: str, **kw) -> None:
        kw["updated"] = time.time()
        for k in ("reasons", "pages", "answers", "checked"):
            if k in kw:
                kw[k] = json.dumps(kw[k])
        with conn:
            conn.execute(f"UPDATE autoapply_runs SET {', '.join(f'{k} = ?' for k in kw)} WHERE run_id = ?",
                         (*kw.values(), run_id))

    def report(self, run_id: str, data: dict) -> dict:
        """What the extension does with the page it just filled."""
        conn = self.connect()
        try:
            run = self._run(conn, run_id)
            if not run or run["state"] not in ACTIVE:
                return {"action": "hold", "reasons": ["Onward isn't running this application any more"]}
            s = self.settings()
            fields = [f for f in data.get("fields") or [] if isinstance(f, dict)][:300]
            needs = [n for n in data.get("needs") or [] if isinstance(n, dict)][:300]
            page = {"step": str(data.get("step") or "")[:200], "url": str(data.get("url") or "")[:500],
                    "fields": fields, "needs": needs, "at": time.time()}
            pages = run["pages"] + [page]
            reasons = self._page_problems(data, needs, s, self.has_password())
            if not reasons and not enabled(s):
                reasons = ["auto-apply was turned off"]
            answers, revise = [], []
            if not reasons:
                answers, revise, reasons = self._check_answers(run, fields)
            checked = dict(run["checked"])
            checked.update({a["label"]: a["answer"] for a in answers if not a["problems"]})
            all_answers = [a for a in run["answers"] if a["label"] not in {x["label"] for x in answers}] + answers
            if reasons:
                self._save(conn, run_id, state="held", finished=time.time(), reasons=reasons, pages=pages,
                           answers=all_answers, checked=checked, step=len(pages))
                return {"action": "hold", "reasons": reasons}
            if revise:
                self._save(conn, run_id, state="running", pages=pages, answers=all_answers, checked=checked, step=len(pages))
                return {"action": "revise", "answers": revise, "reasons": []}
            final = bool(data.get("final"))
            action = "next" if not final else ("submit" if run["mode"] == "live" and s["live"] else "stop")
            if action == "submit" and self.done_today(conn, time.time()) >= s["daily_cap"]:
                action, reasons = "hold", ["today's limit was reached while this application was open"]
            self._save(conn, run_id, state="running" if action != "hold" else "held", pages=pages,
                       answers=all_answers, checked=checked, step=len(pages), reasons=reasons)
            return {"action": action, "reasons": reasons, "attest": bool(s["attest"])}
        finally:
            conn.close()

    @staticmethod
    def _page_problems(data: dict, needs: list[dict], s: dict, password: bool) -> list[str]:
        """Holds from the page itself: a CAPTCHA, errors, empty required fields, account pages."""
        out = []
        if data.get("captcha"):
            out.append("the page has a CAPTCHA or bot check")
        errors = [str(e)[:160] for e in data.get("errors") or [] if str(e).strip()]
        if errors:
            out.append("the form shows errors: " + "; ".join(errors[:4]))
        account = data.get("account")
        if account == "verify":
            out.append("the site wants you to confirm your email address")
        elif account in ("signin", "create") and not s["accounts"]:
            out.append("signing in to job sites is off in auto-apply settings")
        elif account in ("signin", "create") and not password:
            out.append("no account password is saved in the Apply kit")
        required = [n for n in needs if n.get("required")]
        if required:
            more = len(required) - 6
            out.append("Questions only you can answer:\n" + "\n".join("• " + _short(n.get("label") or "?") for n in required[:6])
                       + (f"\n• and {more} more" if more > 0 else ""))
        return out

    def _check_answers(self, run: dict, fields: list[dict]) -> tuple[list[dict], list[dict], list[str]]:
        """The written answers on this page through answer_check. Returns
        (checked answers, rewrites for the form, reasons to hold)."""
        items = []
        for i, f in enumerate(fields):
            label, value = str(f.get("label") or "").strip(), str(f.get("value") or "").strip()
            if f.get("source") not in SOURCES_CHECKED or not label or not value:
                continue
            if run["checked"].get(label) == value:
                continue                        # passed when this page was reported before
            items.append({"id": str(i), "label": label, "question": label, "answer": value,
                          "choice": f.get("kind") in ("select", "rselect", "combo", "listbutton", "radio", "checkbox",
                                                      "yesno", "prompt"),
                          "max_chars": _int(f.get("max_chars")), "source": f.get("source")})
        if not items:
            return [], [], []
        ctx = self.context_for(run["job_key"], {"company": run["company"], "title": run["title"]})
        try:
            got = answer_check.gate(items, ctx, self.backend(), self.ask)
        except Exception as e:
            self.log(f"autoapply: checking answers failed for {run['run_id']}: {e}")
            return [], [], [f"couldn't check the answers ({type(e).__name__})"]
        answers = [{"label": g["label"], "answer": g["answer"], "source": g["source"], "problems": g["problems"],
                    "rewritten": g["rewritten"]} for g in got]
        held = [a for a in answers if a["problems"]]
        if held:
            return answers, [], [f'"{a["label"][:60]}": {", ".join(a["problems"][:3])}' for a in held[:5]]
        return answers, [{"label": a["label"], "value": a["answer"]} for a in answers if a["rewritten"]], []

    def result(self, run_id: str, outcome: str, detail: str = "") -> bool:
        states = {"submitted": "submitted", "confirmed": "confirmed", "unconfirmed": "unconfirmed",
                  "held": "held", "stopped": "stopped", "error": "error", "timeout": "timeout"}
        state = states.get(outcome)
        conn = self.connect()
        try:
            run = self._run(conn, run_id)
            if not run or not state:
                return False
            reasons = run["reasons"]
            if state == "unconfirmed":
                reasons = reasons + ["submitted, but no confirmation page appeared: check it went through"]
            elif detail and state in ("error", "held") and not any(detail.strip()[:200] in r or r in detail for r in reasons):
                reasons = reasons + [str(detail)[:300]]         # not when it repeats the app's own reason
            self._save(conn, run_id, state=state, finished=time.time(), reasons=reasons)
            return True
        finally:
            conn.close()

    def retry(self, run_id: str = "") -> int:
        """Sends a held or failed run (or, with no run_id, every one) back to be
        tried again: the job is picked again as if it had never been tried. A
        run held by the fit check has its posting read again. Returns how many."""
        conn = self.connect()
        try:
            marks = ",".join("?" * len(RETRYABLE))
            sql = f"SELECT run_id, job_key, reasons FROM autoapply_runs WHERE state IN ({marks})"
            rows = conn.execute(sql + (" AND run_id = ?" if run_id else ""), (*RETRYABLE, *([run_id] if run_id else []))).fetchall()
            with conn:
                for rid, key, reasons in rows:
                    conn.execute("UPDATE autoapply_runs SET state = 'retried' WHERE run_id = ?", (rid,))
                    if any(str(r).startswith("unsure the posting fits") for r in json.loads(reasons or "[]")):
                        conn.execute("DELETE FROM autoapply_fit WHERE job_key = ?", (key,))
                    # Earlier failures of the same job don't count against the new try.
                    conn.execute(f"UPDATE autoapply_runs SET state = 'retried' WHERE job_key = ? AND state IN ({marks})",
                                 (key, *RETRYABLE))
        finally:
            conn.close()
        return len(rows)

    # ------------------------------------------------------------ for the dashboard

    def activity(self, days: int = 7, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        conn = self.connect()
        try:
            # Postings the fit check passed over aren't shown: there's nothing to do about them.
            rows = conn.execute("SELECT run_id FROM autoapply_runs WHERE started >= ? AND state NOT IN ('skipped', 'retried') "
                                "ORDER BY started DESC LIMIT 300", (now - days * 86400,)).fetchall()
            runs = [self._run(conn, r[0]) for r in rows]
            today = self.done_today(conn, now)
        finally:
            conn.close()
        for r in runs:
            r.pop("checked", None)
        s = self.settings()
        return {"enabled": enabled(s), "live": bool(s["live"]), "daily_cap": s["daily_cap"], "today": today,
                "allowed": entitlements.allowed("auto_apply"), "runs": runs}


def context(company: str, title: str, jd: str, record_parts: list[str], skills: set[str], others: list[str],
            banned: tuple[str, ...]) -> answer_check.Context:
    """answer_check.Context from the pieces server.py gathers."""
    return answer_check.Context(company=company, jd=jd, record="\n".join(p for p in record_parts if p),
                                skills=set(skills), others=[o for o in others if o], banned=tuple(banned))


def saved_answer_companies() -> list[str]:
    """Companies the extension's saved answers were written for."""
    out = []
    for k, v in kit.value("memory").items() if isinstance(kit.value("memory"), dict) else []:
        if k.startswith("mem:") and isinstance(v, dict) and v.get("company"):
            out.append(str(v["company"]))
        elif k.startswith("use:") and isinstance(v, list):
            out += [str(u.get("company")) for u in v if isinstance(u, dict) and u.get("company")]
    return out


def host_of(url: str) -> str:
    return (urllib.parse.urlparse(url or "").hostname or "").lower()
