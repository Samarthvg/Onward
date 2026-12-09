"""Checks on the answers auto-apply would submit (autoapply.py).

Every answer filled from AI, a saved answer or a prepared draft has to pass
before Onward submits a form on its own:

- plain words: no buzzwords or corporate filler, nothing lifted from the
  posting, no keyword lists, the user's banned phrases and the voice checks
  drafts already get (tailor.style_problems);
- honest: no skill or number the resume, fact sheet, About me and Apply kit
  don't back;
- this company only: no other company's name, so a reason written for one
  application never reaches another, unless the applicant's own record
  names that company (a past employer, a school, a project);
- a recruiter's read: one model pass over the form's answers flags what
  rules can't see (generic, padded, overstated).

An answer that fails gets one rewrite with the problems named; one that
still fails holds the application for the user. The checks themselves take
everything they need as arguments, so they're tested without a database or
a model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import filters
import resume_tex as rt
import voice

# Buzzwords and filler a recruiter reads as padding. Written like the banned
# phrases ("*" for any ending, "..." for any words between).
JARGON = (
    "results-driven", "results driven", "detail-oriented", "self-starter", "go-getter", "team player",
    "synerg*", "proven track record", "track record of success", "fast-paced environment", "spearhead*",
    "best-in-class", "best in class", "world-class", "thought leader*", "rockstar", "rock star", "ninja",
    "guru", "game-changer", "game changer", "paradigm shift", "move the needle", "value-add", "value add",
    "think outside the box", "hit the ground running", "wear many hats", "go above and beyond",
    "cross-functional synergies", "holistic", "end-to-end solutions", "mission-critical", "state-of-the-art",
    "next-generation", "innovative solutions", "dynamic team", "highly motivated", "hard-working",
    "hardworking", "strong work ethic", "excellent communication skills", "unique blend", "skill set",
    "skillset", "unparalleled", "utiliz*", "facilitat*", "empower*", "transformative", "revolutioniz*",
    "as an ai", "as a language model",
)
_JARGON = voice.compile_phrases(JARGON)

MAX_SENTENCE_WORDS = 40
MAX_POSTING_KEYWORDS = 4        # skills from the posting in one answer before it reads as a keyword list
COPIED_WORDS = 6                # this many words in a row from the posting, not from the applicant's own record
SHORT = 40                      # answers shorter than this are names, dates and choices: only the company check
CORPORATE = re.compile(r"[,.]?\s+(?:inc|llc|ltd|corp|corporation|co|company|group|holdings|technologies|"
                       r"technology|labs|plc|lp|llp|business|systems|solutions|services|financial|international|"
                       r"global)\.?$", re.I)


def _bare(name: str) -> str:
    """"Ramp Business Corporation" -> "Ramp": corporate words off the end, one by one."""
    while True:
        cut = CORPORATE.sub("", name).strip()
        if cut == name or not cut:
            return name
        name = cut


@dataclass
class Context:
    """What an application's answers are checked against."""
    company: str                        # the one this application is for
    jd: str = ""                        # its posting
    record: str = ""                    # resume, fact sheet, About me and Apply kit values, as plain text
    skills: set[str] = field(default_factory=set)       # skills the record backs (rt.find_skills names)
    others: list[str] = field(default_factory=list)     # other companies applied to, queued or saved answers for
    banned: tuple[str, ...] = ()        # the user's banned phrases (Settings, writing voice)

    def __post_init__(self) -> None:
        self._record_l = self.record.lower()
        self._record_nums = set(NUMBER.findall(self.record))


# A figure standing on its own ("40%", "12 services"), not digits inside a name ("42dot", "Web3").
NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?(?![A-Za-z_])")
WORD = re.compile(r"[a-z0-9][a-z0-9+#.'-]*")


def _names(company: str) -> list[str]:
    """The ways an answer would name a company: "Plaid", "Plaid Inc." -> "Plaid"."""
    name = (company or "").strip()
    out = [name]
    bare = _bare(name)
    if bare and bare != name:
        out.append(bare)
    return [n for n in dict.fromkeys(out) if len(n) >= 3]


def _mentions(text: str, name: str) -> bool:
    # One word ("Plaid", "Ramp") counts only capitalized, as a name; several words in any case.
    if " " in name:
        return re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text, re.I) is not None
    return re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text) is not None


def company_problems(answer: str, ctx: Context) -> list[str]:
    """Another company's name in this company's application."""
    mine = filters.norm_company(_bare(ctx.company))
    found = []
    for other in ctx.others:
        if not other or filters.norm_company(_bare(other)) == mine:
            continue
        for name in _names(other):
            # A company the applicant's own record names (a past employer, a school) is theirs to mention.
            if name.lower() in ctx._record_l:
                continue
            if _mentions(answer, name):
                found.append(name)
                break
    return [f"mentions {n}, another company you applied to" for n in dict.fromkeys(found)]


def jargon_problems(answer: str, ctx: Context) -> list[str]:
    """Buzzwords, filler, the posting's own words and keyword lists."""
    import tailor          # style_problems reads the user's voice settings; imported here to keep this module light
    out = tailor.style_problems(answer, ctx.company, ctx.banned)
    for rx in _JARGON:
        m = rx.search(answer)
        if m:
            out.append(f'uses the buzzword "{m.group(0)}"')
    # Wording lifted from the posting that the applicant's record doesn't have.
    jd_l, ans_words = ctx.jd.lower(), WORD.findall(answer.lower())
    for i in range(len(ans_words) - COPIED_WORDS + 1):
        run = " ".join(ans_words[i:i + COPIED_WORDS])
        if run in jd_l and run not in ctx._record_l:
            out.append(f'copies the posting\'s wording ("{run}")')
            break
    listed = sorted(rt.find_skills(answer) & rt.find_skills(ctx.jd))
    if len(listed) > MAX_POSTING_KEYWORDS:
        out.append("lists the posting's keywords (" + ", ".join(listed[:6]) + ")")
    for sentence in re.split(r"(?<=[.!?])\s+", answer):
        if len(sentence.split()) > MAX_SENTENCE_WORDS:
            out.append("has a sentence over 40 words")
            break
    return out


def honesty_problems(answer: str, question: str, ctx: Context) -> list[str]:
    """Skills and numbers the applicant's record doesn't back."""
    out = []
    claimed = rt.find_skills(answer) - rt.with_implied(ctx.skills) - rt.find_skills(question)
    if claimed:
        out.append("claims " + ", ".join(sorted(claimed)) + ", which your resume and fact sheet don't show")
    nums = set(NUMBER.findall(answer)) - ctx._record_nums - set(NUMBER.findall(question)) - set(NUMBER.findall(ctx.company))
    if nums:
        out.append("uses numbers your resume doesn't have (" + ", ".join(sorted(nums)) + ")")
    return out


def problems(question: str, answer: str, ctx: Context, choice: bool = False) -> list[str]:
    """Everything wrong with one answer. Choices and short answers (a date, a
    name, an option) get only the company check."""
    answer = (answer or "").strip()
    if not answer:
        return []
    out = company_problems(answer, ctx)
    if choice or len(answer) < SHORT:
        return out
    return out + honesty_problems(answer, question, ctx) + jargon_problems(answer, ctx)


# --------------------------------------------------------------------------
# A recruiter's read, and the one rewrite a failing answer gets

REVIEW_RULES = """You review a job applicant's written answers before they are submitted, as an experienced recruiter would. Flag an answer when it:
- uses buzzwords, corporate filler or stock phrases instead of plain words;
- repeats the job posting's wording or lists its keywords;
- is generic: it could be sent to any company unchanged;
- overstates the applicant's role or claims anything the resume doesn't show;
- names or describes any company other than {company}, unless the resume names it.
Return one entry per id: "ok" true when the answer is fine as it is, else false with each problem as a short phrase in "problems"."""

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"reviews": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "string"}, "ok": {"type": "boolean"},
                       "problems": {"type": "array", "items": {"type": "string"}}},
        "required": ["id", "ok", "problems"], "additionalProperties": False}}},
    "required": ["reviews"],
    "additionalProperties": False,
}


def review(items: list[dict], ctx: Context, backend: str, ask) -> dict[str, list[str]]:
    """{id: problems} from one model pass over open answers. `ask` is
    tailor.ask (its signature), passed in so tests need no model."""
    if not items:
        return {}
    material = (f"JOB: {ctx.company}\n\nRESUME\n{ctx.record[:12000]}\n\nJOB POSTING\n{ctx.jd[:8000]}\n\nANSWERS\n"
                + "\n\n".join(f"[id {i['id']}] question: {i['question']}\nanswer: {i['answer']}" for i in items))
    raw, _, _ = ask(backend, REVIEW_RULES.replace("{company}", ctx.company), material, REVIEW_SCHEMA, "review")
    return {str(r.get("id")): [str(p) for p in r.get("problems") or []] for r in (raw or {}).get("reviews") or []
            if not r.get("ok") and r.get("problems")}


def rewrite(items: list[dict], ctx: Context, backend: str, ask) -> dict[str, str]:
    """{id: rewritten answer} for answers with problems: [{id, question, answer, problems, max_chars}]."""
    import tailor
    if not items:
        return {}
    lines = []
    for i in items:
        limit = f" (at most {i['max_chars']} characters)" if i.get("max_chars") else ""
        lines.append(f"[id {i['id']}]{limit}\nquestion: {i['question']}\nproblems: {'; '.join(i['problems'])}\n"
                     f"answer: {i['answer']}")
    rules = (tailor.rewrite_instructions() + f"\n\nThis application is for {ctx.company}: name no other company "
             "the resume doesn't name, and no skill or number the resume doesn't have.")
    material = f"RESUME\n{ctx.record[:12000]}\n\nANSWERS\n" + "\n\n".join(lines)
    raw, _, _ = ask(backend, rules, material, tailor.REWRITE_SCHEMA, "rewrite")
    return {str(a.get("id")): str(a.get("answer") or "").strip() for a in (raw or {}).get("answers") or []
            if str(a.get("answer") or "").strip()}


def gate(items: list[dict], ctx: Context, backend: str, ask, use_review: bool = True) -> list[dict]:
    """The answers of one form, checked: each item {id, question, answer,
    choice, max_chars} comes back with its (possibly rewritten) "answer",
    "problems" left (empty when it may be submitted) and "rewritten"."""
    out = [dict(i, answer=(i.get("answer") or "").strip(), rewritten=False) for i in items]
    for i in out:
        i["problems"] = problems(i["question"], i["answer"], ctx, bool(i.get("choice")))
    open_items = [i for i in out if not i.get("choice") and len(i["answer"]) >= SHORT]
    if use_review:
        for iid, found in review(open_items, ctx, backend, ask).items():
            for i in out:
                if i["id"] == iid:
                    i["problems"] = list(dict.fromkeys(i["problems"] + found))
    failing = [i for i in out if i["problems"] and not i.get("choice")]
    for iid, text in rewrite(failing, ctx, backend, ask).items():
        for i in out:
            if i["id"] == iid:
                i["answer"], i["rewritten"] = text, True
                # The rewrite is judged by the rules again; the recruiter's read isn't asked twice.
                i["problems"] = problems(i["question"], text, ctx, bool(i.get("choice")))
    return out
