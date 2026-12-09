"""The checks auto-apply runs on answers before submitting (answer_check.py),
and the role-raising check on tailored bullets (resume_tex.check_honesty).

Run:  python -m unittest tests.test_answer_check
"""

import unittest

import answer_check as ac
import resume_tex as rt

RECORD = """Samarth Galchar. Software Engineer Intern at Example Labs (2025): built billing APIs in Python and
FastAPI on AWS, cut report time by 60% with Redis caching. Research Assistant at Example State University.
Projects: Shelf Tracker in React and Node. Skills: Python, Go, SQL, React, AWS, Redis, Docker."""
JD = """Plaid is hiring a Software Engineer to build reliable payment APIs. You will design services in Go and
Python, work with Kafka and Kubernetes, and partner with product teams in a fast moving environment where you
own critical infrastructure that moves money for millions of people."""


def ctx(**kw):
    base = dict(company="Plaid", jd=JD, record=RECORD,
                skills=rt.find_skills(RECORD), others=["Stripe", "Ramp Business Corporation", "Example Labs", "Plaid Inc."])
    base.update(kw)
    return ac.Context(**base)


GOOD = ("I built billing APIs in Python at Example Labs, and the part I liked most was making failures easy to "
        "trace. Plaid's work on payments is the same kind of problem at a much bigger scale, which is why I applied.")


class CompanyTests(unittest.TestCase):
    def test_a_plain_answer_for_this_company_passes(self):
        self.assertEqual(ac.problems("Why Plaid?", GOOD, ctx()), [])

    def test_another_company_named_fails(self):
        got = ac.problems("Why Plaid?", GOOD.replace("Plaid's work", "Stripe's work"), ctx())
        self.assertIn("mentions Stripe, another company you applied to", got)

    def test_suffixes_and_case(self):
        self.assertTrue(ac.company_problems("I loved using Ramp for expenses.", ctx()), "Ramp Business Corporation -> Ramp")
        self.assertEqual(ac.company_problems("We ramp up quickly.", ctx()), [], "a lowercase word isn't the company")
        self.assertEqual(ac.company_problems("Plaid Inc. builds payment rails.", ctx()), [], "the same company, any suffix")

    def test_the_applicants_own_employer_is_theirs_to_name(self):
        self.assertEqual(ac.company_problems("At Example Labs I built APIs.", ctx()), [])

    def test_short_answers_and_choices_get_only_the_company_check(self):
        self.assertEqual(ac.problems("Start date", "June 2026", ctx()), [])
        self.assertTrue(ac.problems("Referred by?", "Someone at Stripe", ctx(), choice=True))


class JargonTests(unittest.TestCase):
    def test_buzzwords(self):
        got = ac.jargon_problems("I am a results-driven engineer with a proven track record of shipping APIs for teams.", ctx())
        self.assertTrue(any("results-driven" in p for p in got))
        self.assertTrue(any("proven track record" in p for p in got))

    def test_wording_lifted_from_the_posting(self):
        got = ac.jargon_problems("I want to own critical infrastructure that moves money for millions of people.", ctx())
        self.assertTrue(any("copies the posting's wording" in p for p in got))

    def test_keyword_lists(self):
        got = ac.jargon_problems("I know Go, Python, Kafka, Kubernetes and AWS well and use them daily at work now.",
                                 ctx(jd=JD + " AWS"))
        self.assertTrue(any("lists the posting's keywords" in p for p in got))

    def test_long_sentences(self):
        long = " ".join(["word"] * 45) + "."
        self.assertIn("has a sentence over 40 words", ac.jargon_problems(long, ctx()))


class HonestyTests(unittest.TestCase):
    def test_skills_the_record_doesnt_back(self):
        got = ac.honesty_problems("I run Kubernetes clusters with Kafka every day at Example Labs for billing.", "Why?", ctx())
        self.assertTrue(any("Kafka" in p for p in got))

    def test_numbers_the_record_doesnt_have(self):
        self.assertTrue(ac.honesty_problems("I cut latency by 45% across 12 services in my internship.", "Why?", ctx()))
        self.assertEqual(ac.honesty_problems("I cut report time by 60% with Redis caching at the lab.", "Why?", ctx()), [])

    def test_digits_in_a_name_arent_numbers(self):
        # 42dot's motivation answer was held for "42" before this.
        self.assertEqual(ac.honesty_problems("I'd like to build reliable internal tools at 42dot for the people who use them.",
                                             "Motivation", ctx(company="42dot")), [])
        self.assertTrue(ac.honesty_problems("I cut costs by 42% for 300 users.", "Why?", ctx(company="42dot")),
                        "a real figure still counts")

    def test_a_skill_the_question_names_isnt_a_claim(self):
        self.assertEqual(ac.honesty_problems("I haven't used Kafka yet, but I learn new tools quickly on the job.",
                                             "Have you used Kafka?", ctx()), [])


class GateTests(unittest.TestCase):
    def ask(self, reviews=None, rewrites=None):
        calls = []

        def fake(backend, rules, material, schema, purpose, **kw):
            calls.append(purpose)
            if purpose == "review":
                return {"reviews": reviews or []}, "m", None
            return {"answers": rewrites or []}, "m", None
        fake.calls = calls
        return fake

    def test_a_failing_answer_is_rewritten_and_rechecked(self):
        bad = GOOD.replace("Plaid's work", "Stripe's work")
        ask = self.ask(rewrites=[{"id": "1", "answer": GOOD}])
        got = ac.gate([{"id": "1", "question": "Why Plaid?", "answer": bad}], ctx(), "chatgpt", ask)
        self.assertEqual((got[0]["answer"], got[0]["problems"], got[0]["rewritten"]), (GOOD, [], True))
        self.assertEqual(ask.calls, ["review", "rewrite"])

    def test_still_failing_after_the_rewrite_holds(self):
        bad = GOOD.replace("Plaid's work", "Stripe's work")
        got = ac.gate([{"id": "1", "question": "Why Plaid?", "answer": bad}], ctx(), "chatgpt",
                      self.ask(rewrites=[{"id": "1", "answer": bad}]))
        self.assertTrue(got[0]["problems"])

    def test_the_recruiters_read_flags_what_rules_dont(self):
        ask = self.ask(reviews=[{"id": "1", "ok": False, "problems": ["generic: fits any company"]}])
        got = ac.gate([{"id": "1", "question": "Why Plaid?", "answer": GOOD}], ctx(), "chatgpt", ask)
        self.assertEqual(got[0]["problems"], ["generic: fits any company"], "no rewrite came back, so it stays flagged")

    def test_clean_answers_cost_one_review_and_no_rewrite(self):
        ask = self.ask()
        got = ac.gate([{"id": "1", "question": "Why Plaid?", "answer": GOOD},
                       {"id": "2", "question": "Sponsorship?", "answer": "No", "choice": True}], ctx(), "chatgpt", ask)
        self.assertEqual([g["problems"] for g in got], [[], []])
        self.assertEqual(ask.calls, ["review"])


class RoleRaisingTests(unittest.TestCase):
    def check(self, old, new):
        return rt.check_honesty(old, new, rt.find_skills(old), rt.words(old), "")

    def test_helped_becomes_led(self):
        self.assertIn("led", self.check("Helped build the billing API in Python.", "Led the billing API build in Python.") or "")
        self.assertIn("owned", self.check("Worked on the payments service.", "Owned the payments service.") or "")

    def test_not_a_role(self):
        self.assertIsNone(self.check("Cut report time with caching.", "Caching led to faster reports."))
        self.assertIsNone(self.check("Led a team of three on the billing API.", "Led three engineers on the billing API."))


if __name__ == "__main__":
    unittest.main()
