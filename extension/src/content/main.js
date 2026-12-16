/* Content-script entry point: finds the application form, fills what the
 * Apply kit, the standard answers and the resume in the Onward app cover,
 * remembers answers the user types into custom questions, and reports the
 * rest in the panel. A form for a job the apply queue prepared fills itself.
 *
 * It never clicks Submit, Next, Apply or any other control that sends or
 * advances the form. On a job site's sign-in or create-account page it
 * types the saved email and password (account.js), and the user presses the button.
 *
 * The one exception is auto-apply (the end of this file): in a tab the
 * background opened for a run the user turned on in the Onward app, each
 * step is reported to the app and moved on only as its reply says.
 */
(function (root) {
  "use strict";
  const JR = root.JR;
  const api = root.browser || root.chrome;
  const R = JR.rules;
  const { classify, answerFor, alternatives, asText, normQ, DECLINE } = R;
  const { textOf, typeInto, sleep, visible, labelFor, clickSeq } = JR.dom;
  const W = JR.widgets;
  const inFrame = window !== window.top;

  let site = JR.sites.detect(document);
  let store = null;
  let running = false;
  const filledByUs = new WeakMap();   // element -> value we put there
  const lastSaved = new Map();        // memory key -> value last written
  const stepsFilled = new Set();
  let stepSig = "";
  let sections = [];                  // Work Experience / Education sections that differ from the resume
  let lastItems = [];                 // what the last fill found, for auto-apply's report
  let auto = null;                    // this tab's auto-apply run, when the background opened it for one

  /** Work-history and education fields are the resume's to answer, never the AI's. */
  const notForAI = (q) => !!(q.history || R.historyField(q.label, q.attrs));

  /** A question's answer options, where reading them needs no clicking. */
  const optionTexts = (q) => (q.kind === "radio" || q.kind === "checkbox") ? q.options
    : q.kind === "select" ? [...q.el.options].map((o) => o.text.trim()).filter(Boolean) : null;

  /* ------------------------------------------------------------- storage */

  async function load() {
    const [s, kit] = await Promise.all([api.storage.local.get("settings"),
      api.runtime.sendMessage({ type: "jr:kit" }).catch(() => null)]);
    const k = kit && !kit.error ? kit : {};
    store = {
      profile: Object.assign({}, R.DEFAULT_PROFILE, k.profile && k.profile.value),
      answers: Object.assign({}, R.DEFAULT_ANSWERS, k.answers && k.answers.value),
      settings: Object.assign({}, R.DEFAULT_SETTINGS, s.settings),
      draftBackend: k.draft_backend || "chatgpt",
      resume: k.resume && k.resume.data ? { name: k.resume.name, type: "application/pdf", data: k.resume.data } : null,
      history: k.history || null,
      // Never reached the app: nothing to fill with yet.
      empty: !kit || !!kit.error,
    };
    return store;
  }

  /** Work history, education, skills and projects from the master resume behind this job
   * (the app's copy of the default master when it doesn't know the job or isn't running). */
  let historyAsk = null;
  function resumeHistory() {
    if (!historyAsk) {
      historyAsk = api.runtime.sendMessage({ type: "jr:history", url: location.href })
        .then((r) => (r && !r.error ? r : store.history), () => store.history);
    }
    return historyAsk;
  }

  const memKey = (label) => {
    const k = normQ(label);
    return k.length >= 3 ? "mem:" + k : null;
  };

  /* ---------------------------------------------------------------- fill */

  function mark(q, state) {
    const n = q.kind === "file" || q.kind === "radio" || q.kind === "checkbox" || q.kind === "yesno" ? (q.container || q.el.parentElement) : q.el;
    if (!n) return;
    n.setAttribute("data-jr-state", state);
    n.addEventListener("focusin", () => n.removeAttribute("data-jr-state"), { once: true });
  }

  function ensureStyle() {
    if (document.getElementById("onward-autofill-style")) return;
    const st = document.createElement("style");
    st.id = "onward-autofill-style";
    st.textContent = '[data-jr-state="filled"]{outline:2px solid rgba(47,107,58,.55)!important;outline-offset:1px}' +
      '[data-jr-state="review"]{outline:2px solid rgba(200,140,0,.8)!important;outline-offset:1px}';
    (document.head || document.documentElement).append(st);
  }

  // Questions the Apply kit can answer but that are asked as custom questions on most forms:
  // without a kit answer they're answered like any custom one (a saved answer, a prepared or AI one).
  const KIT_OPTIONAL = new Set(["textOptIn", "nonCompete", "otherEmployment", "accommodations", "accommodationsText", "clearance", "clearanceEligible"]);
  function withoutKitAnswer(cls, q, ctx) {
    if (cls.cat !== "std") return cls;
    if (cls.key === "salary") {
      return ctx.salary || R.fallbackSalary(store.answers) ? cls : { cat: "never", why: "set a desired salary in the Apply kit in Onward" };
    }
    if (KIT_OPTIONAL.has(cls.key) && !answerFor(cls, store.profile, store.answers)) return { cat: "custom", writing: q.kind === "textarea" };
    return cls;
  }

  const AUTH_KEYS = new Set(["workAuth", "authUnrestricted", "sponsorNow", "sponsorFuture", "sponsorAny"]);

  async function answerOne(q, cls, mem, ctx) {
    const base = { q, label: q.label || q.attrs, kind: q.kind };
    const cur = W.get(q);
    if (cur) {
      const ours = filledByUs.get(q.el);
      return ours != null ? Object.assign(base, { status: "filled", value: cur, source: ours.source })
        : Object.assign(base, { status: "had", value: cur });
    }
    if (cls.cat === "never") return Object.assign(base, { status: "needs", why: cls.why });

    if (cls.cat === "file") {
      const r = await W.set(q, [], cls, ctx);
      return r.ok ? Object.assign(base, { status: "filled", value: r.chosen, source: ctx.resume && ctx.resume.tailored ? "tailored" : "resume" })
        : Object.assign(base, { status: "needs", why: r.why });
    }

    if (cls.cat === "profile" || cls.cat === "std" || cls.cat === "eeo") {
      // Salary comes from this job's pay range (the app works it out); the rest from the kit.
      const v = cls.key === "salary" ? String(ctx.salary || R.fallbackSalary(store.answers)) : answerFor(cls, store.profile, store.answers);
      if (!v) {
        const where = cls.cat === "profile" ? "add it to the Apply kit in Onward" : "no saved answer; set one in the Apply kit in Onward";
        return Object.assign(base, { status: "needs", why: where });
      }
      const textual = R.TEXT_KINDS.has(q.kind) || q.kind === "textarea";
      if (textual && cls.cat === "eeo") return Object.assign(base, { status: "needs", why: "answer this yourself" });
      // A search box is searched by the answer's own words, then matched against its other names
      // ("United States" finds "United States of America (+1)").
      // One option answering authorization and sponsorship together ("Yes, but I may require sponsorship in the future").
      const both = !textual && cls.cat === "std" && AUTH_KEYS.has(cls.key) ? R.combinedAuth(optionTexts(q), store.answers) : "";
      const values = both ? [both] : q.kind === "prompt" ? [...new Set([asText(cls, v), ...alternatives(cls, v)])]
        : textual ? [asText(cls, v)] : alternatives(cls, v);
      if (!values[0]) return Object.assign(base, { status: "needs", why: "answer this yourself" });
      if (q.kind === "checkbox" && q.multi && cls.key === "languages") {
        // Check all that apply: tick every language that's listed.
        const ticked = [];
        for (const lang of values) { const r = await W.set(q, [lang], cls, ctx); if (r.ok) ticked.push(r.chosen); }
        return ticked.length ? Object.assign(base, { status: "filled", value: ticked.join(", "), source: "profile" })
          : Object.assign(base, { status: "needs", why: "none of your languages are listed" });
      }
      // Lists that only show their options when opened choose a combined answer there.
      const how = !textual && !both && cls.cat === "std" && AUTH_KEYS.has(cls.key)
        ? Object.assign({}, cls, { pick: (texts) => R.combinedAuth(texts, store.answers) }) : cls;
      const r = await W.set(q, values, how, ctx);
      if (r.ok) return Object.assign(base, { status: "filled", value: r.chosen, source: cls.cat });
      return Object.assign(base, { status: "needs", why: r.why + (v === DECLINE ? " (no decline option here)" : ""), options: r.options });
    }

    // Custom question: offer what the user answered last time.
    const k = memKey(q.label);
    const m = k && mem[k];
    const canDraft = !!(cls.writing && store.settings.helper && (q.kind === "textarea" || q.kind === "text") && !notForAI(q));
    if (m && m.a) {
      // An answer written for another company that names it stays behind a warning.
      const use = R.savedAnswerUse(m, ctx.company);
      const offerWarn = use.use === "warn" ? { company: use.company, names: use.names } : null;
      if (cls.writing || q.kind === "textarea") {
        return Object.assign(base, { status: "needs", why: offerWarn ? "write this one" : "write this one, or reuse a saved answer",
          offer: m, offerKey: k, offerWarn, canDraft });
      }
      if (store.settings.fillRemembered && !offerWarn) {
        const r = await W.set(q, [m.a], cls, ctx);
        if (r.ok) {
          logUse(k, m);
          return Object.assign(base, { status: "filled", value: r.chosen, source: "remembered" });
        }
      }
      return Object.assign(base, { status: "needs", why: offerWarn ? "answer this yourself" : "your saved answer didn't fit; answer it here",
        offer: q.kind === "text" || offerWarn ? m : null, offerKey: k, offerWarn });
    }
    return Object.assign(base, { status: "needs", why: cls.writing ? "write this one" : "answer this yourself", canDraft });
  }

  async function fill() {
    if (running) return summary();
    if (!site) site = JR.sites.detect(document);
    if (!site || !JR.sites.formRoot(document, site)) return null;
    running = true;
    markEngaged();
    JR.panel.update({ open: true, busy: true, status: "Filling…" });
    try {
      await load();
      if (store.empty) {
        JR.panel.update({ busy: false, items: [], status: "Onward isn't running, so there's nothing to fill with yet. Open the Onward app, then press Fill again." });
        return summary();
      }
      ensureStyle();
      sections = [];
      let qs = JR.sites.collect(document, site);

      // Work Experience, Education, Skills and Languages come straight from the
      // master resume and the profile, never from the AI.
      const items = [];
      let hist = null;
      const H = JR.history;
      const recollect = () => JR.sites.collect(document, site);
      const workday = !!site.workday;
      // Workday shows an empty section as a heading and an Add button, with no fields yet.
      const wantsHistory = H.rows(qs).some((r) => r.type === "work" || r.type === "edu")
        || (workday && !!(H.addButton("work", document) || H.addButton("edu", document)));
      const skillsQ = H.skillsQuestion(qs);
      const projectsQ = H.projectsQuestion(qs) || H.rows(qs).some((r) => r.type === "proj") || (workday && !!H.addButton("proj", document));
      if (wantsHistory || skillsQ || projectsQ) {
        JR.panel.update({ status: "Filling work history and education from your resume…" });
        const fromResume = await resumeHistory();
        const pick = (k) => (fromResume && Array.isArray(fromResume[k]) ? fromResume[k] : []);
        hist = fromResume
          ? { work: pick("work"), education: pick("education"), skills: pick("skills"), certifications: pick("certifications"),
            projects: pick("projects") }
          : null;
        if (hist && !hist.work.length && !hist.education.length && !hist.skills.length && !hist.projects.length) hist = null;
      }
      if (hist && wantsHistory) {
        const r = await H.fill(qs, hist, { recollect, allowAdd: workday, ours: filledByUs });
        qs = r.qs;
        for (const it of r.items) { if (it.status === "filled") mark(it.q, "filled"); items.push(it); }
        sections = Object.entries(r.diffs).filter(([, d]) => d.some((x) => x.canReplace))
          .map(([type, d]) => ({ type, label: H.SECTION_NAME[type], diffs: d, undo: null }));
        for (const [type, n] of Object.entries(r.extra)) {
          if (n > 0) items.push({ q: qs[0], label: H.SECTION_NAME[type], status: "needs", history: type,
            why: `your resume has ${n} more ${type === "work" ? "job" : "school"}${n === 1 ? "" : "s"} than this form shows; add ${n === 1 ? "a row" : "rows"} and press Fill again` });
        }
      }
      const extraTypes = ["lang", "web", "cert", "proj"];
      if (H.skillsQuestion(qs) || H.projectsQuestion(qs) || H.rows(qs).some((r) => extraTypes.includes(r.type))
          || (workday && extraTypes.some((t) => H.addButton(t, document)))) {
        // Links already asked for on their own (a LinkedIn field) aren't repeated as websites.
        const own = (re) => qs.some((q) => !q.history && re.test(q.label + " " + q.attrs));
        const p = store.profile;
        const websites = [p.portfolio, p.github, own(/linked ?in/i) ? "" : p.linkedin].filter(Boolean);
        const skills = hist ? hist.skills || [] : [];
        const fit = skills.length && store.settings.fitSkills ? await fitSkills(skills) : { keep: skills, left: [] };
        const r = await H.fillExtras(qs, { skills: fit.keep, skillsLeft: fit.left, languages: p.languages, websites,
          certifications: hist ? hist.certifications || [] : [], projects: hist ? hist.projects || [] : [],
          recollect, allowAdd: workday, ours: filledByUs, progress: (status) => JR.panel.update({ status }) });
        qs = r.qs;
        for (const it of r.items) { if (it.status === "filled") mark(it.q, "filled"); items.push(it); }
      }
      // Those rows are answered above; mark them so the loop below and the AI leave them alone.
      H.rows(qs);
      const skillsNow = H.skillsQuestion(qs);
      if (skillsNow) skillsNow.history = { type: "skills", field: "skills" };
      const projectsNow = hist && hist.projects.length ? H.projectsQuestion(qs) : null;
      if (projectsNow) projectsNow.history = { type: "proj", field: "list" };
      const histTouched = !!hist || items.length > 0;

      const keys = qs.map((q) => memKey(q.label)).filter(Boolean);
      const mem = keys.length ? await api.storage.local.get(keys) : {};
      const ctx = { company: JR.sites.jobInfo(document).company || "" };
      const prep = await getPrepared();
      if (qs.some((q) => q.kind === "file")) ctx.resume = resumeFor(prep, store.resume);
      if (prep && prep.salary) ctx.salary = prep.salary;

      for (const q of qs) {
        if (histTouched && q.history) continue;   // filled above
        let cls = classify(q.label, q.kind, q.attrs, q.section, optionTexts(q));
        cls = withoutKitAnswer(cls, q, ctx);
        q.cls = cls;
        const it = await answerOne(q, cls, mem, ctx);
        if (it.status === "filled" && !filledByUs.has(q.el)) {
          filledByUs.set(q.el, { value: it.value, source: it.source });
          mark(q, it.source === "remembered" ? "review" : "filled");
        }
        items.push(it);
      }
      if (prep && prep.answers && prep.answers.length) await usePrepared(items, prep.answers);
      if (store.settings.aiFill && store.settings.helper) {
        await aiFill(items);
      }
      const n = items.filter((i) => i.status === "filled").length;
      const left = items.filter((i) => i.status === "needs").length;
      stepsFilled.add(stepSig);
      lastItems = items;
      JR.panel.update({ busy: false, step: "", items, sections, prepared: preparedLine(prep, items),
        status: `Filled ${n} field${n === 1 ? "" : "s"}.` + (left ? ` ${left} need${left === 1 ? "s" : ""} you.` : auto ? "" : " Review, then submit yourself.") });
      return summary();
    } finally {
      running = false;
    }
  }

  /* ----------------------------------------------- prepared by the helper */

  // The Onward helper prepares good matches ahead of time: a resume
  // tailored to the job (or a note to use the master) and drafts for the
  // form's own questions. Asked once per page; null when the helper doesn't
  // know this job or isn't running.
  let prepared = null;
  function getPrepared() {
    if (!prepared) {
      prepared = api.runtime.sendMessage({ type: "jr:prepared", url: location.href })
        .then((r) => (r && r.found ? r : null), () => null);
    }
    return prepared;
  }

  /** The resume the app picked for this job (tailored when one was prepared and chosen, else the
   * master), under the name it gives it (Firstname_Lastname_Company_Resume.pdf); for a job the app
   * doesn't know, its master. */
  function resumeFor(prep, master) {
    if (!prep || !prep.resume || !prep.resume.data) return master;
    const name = /^[\w.-]{1,150}\.pdf$/i.test(prep.resume.name || "") ? prep.resume.name : "Resume.pdf";
    return { name, type: "application/pdf", data: prep.resume.data, updated: Date.now(), tailored: prep.choice === "tailored" };
  }

  function preparedLine(prep, items) {
    if (!prep || !prep.state) return null;
    const res = items.find((i) => i.kind === "file" && i.status === "filled" && (i.source === "tailored" || i.source === "resume"));
    const parts = [];
    if (res) parts.push(res.source === "tailored" ? "attached the resume tailored for this job" : "attached your master resume");
    const n = items.filter((i) => i.source === "ai" && i.prepared).length;
    if (n) parts.push(`filled ${n} answer${n === 1 ? "" : "s"} drafted ahead`);
    return parts.length ? "Onward " + parts.join(" and ") + "." : null;
  }

  /** Fills custom questions with the answers the helper drafted ahead, marked for review like any AI answer. */
  async function usePrepared(items, answers) {
    const byQ = new Map(answers.filter((a) => a && a.question).map((a) => [normQ(a.question), a]));
    const find = (label) => {
      const k = normQ(label);
      if (byQ.has(k)) return byQ.get(k);
      // Labels on the page can carry a description after the question itself.
      for (const [q, a] of byQ) if (q.length >= 12 && k.length >= 12 && (k.startsWith(q) || q.startsWith(k))) return a;
      return null;
    };
    for (const it of items) {
      const q = it.q;
      if (it.status !== "needs" || !q.cls || q.cls.cat !== "custom" || (it.offer && !it.offerWarn) || q.single || q.kind === "file" || notForAI(q)) continue;
      const a = find(it.label);
      if (!a || W.get(q)) continue;
      const picks = a.choices && a.choices.length ? a.choices : a.answer ? [a.answer] : [];
      const typed = q.kind === "textarea" || (AI_TEXT.has(q.kind) && q.kind !== "rselect" && q.kind !== "prompt");
      const done = [];
      for (const p of q.kind === "checkbox" ? picks : picks.slice(0, 1)) {
        const r = typed ? (typeInto(q.el, p) ? { ok: true, chosen: p } : { ok: false }) : await W.set(q, [p], q.cls, {});
        if (r.ok) done.push(r.chosen);
      }
      if (!done.length || !W.get(q)) continue;
      const value = done.join(", ");
      filledByUs.set(q.el, { value: W.get(q) || value, source: "ai" });
      mark(q, "review");
      Object.assign(it, { status: "filled", value, source: "ai", prepared: true, why: "", canDraft: false });
    }
  }

  /* ------------------------------------------- application received page */

  // Greenhouse and Lever move to their own confirmation URL; Ashby and
  // Workday replace the form with a message, which only counts in a tab
  // that showed the form of a job from Onward (the background checks that).
  const CONFIRM_URL = /\/jobs\/\d+\/confirmation\b|\/job_app\/confirmation\b|^\/[^/]+\/[0-9a-f-]{36}\/thanks\b/;
  const CONFIRM_TEXT = /thanks? (you )?for (applying|your application|submitting)|application (was |has been )?(successfully )?(submitted|received)|(we've|we have) received your application|your application (was|has been) (successfully )?(submitted|received|sent)/i;
  const CONFIRM_SPOTS = "h1, h2, h3, h4, [role=alert], [role=status], [role=dialog], [class*='success'], [class*='confirmation'], [class*='thank'], [data-automation-id*='onfirm']";
  let confirmed = null;   // the "applied" message, once sent

  function confirmationShown() {
    if (CONFIRM_URL.test(location.pathname)) return "url";
    for (const n of document.querySelectorAll(CONFIRM_SPOTS)) {
      if (n.closest("#onward-autofill")) continue;
      const t = textOf(n);
      if (t.length <= 400 && CONFIRM_TEXT.test(t)) return "text";
    }
    return null;
  }

  function checkConfirmation() {
    if (confirmed) return confirmed;
    const how = confirmationShown();
    if (!how) return null;
    confirmed = recordApplied(how);
    return confirmed;
  }

  async function recordApplied(how) {
    let res;
    try {
      res = await api.runtime.sendMessage({ type: "jr:applied", url: location.href, byUrl: how === "url" });
    } catch (e) {
      res = { error: e.message };
    }
    if (!res || (!res.recorded && !res.error)) return;   // not a job from the radar
    if (!JR.panel.mount(handlers)) return;
    if (inFrame) JR.panel.update({ frame: true });
    JR.panel.update({ open: true, done: { company: res.company || "", title: res.title || "", next: res.next || null,
      error: res.error ? "Couldn't mark this application in Onward: " + res.error : "" } });
  }

  /* ------------------------------------------------------- AI answers */

  const BACKEND_NAMES = { chatgpt: "ChatGPT", "claude-code": "Claude", "openai-api": "OpenAI API", "claude-api": "Anthropic API" };
  const AI_TEXT = new Set(["text", "email", "url", "number", "search", "date", "combo", "prompt", "textarea"]);

  async function helperJob(start) {
    if (!start || start.error) throw new Error((start && start.error) || "The Onward helper didn't answer.");
    const end = Date.now() + 15 * 60 * 1000;
    for (;;) {
      await sleep(2000);
      const st = await api.runtime.sendMessage({ type: "jr:draftStatus", id: start.id });
      if (st && st.state === "done") return st.result;
      if (!st || st.state === "error") throw new Error((st && st.error) || "The helper couldn't answer.");
      if (Date.now() > end) throw new Error("The helper took too long.");
    }
  }

  /**
   * Sends the questions nothing saved could answer to the helper in one
   * batch and fills in what comes back, marked for review. Only custom
   * questions go: sponsorship, demographic, legal and consent questions
   * never do, and nothing already typed is replaced.
   */
  async function aiFill(items) {
    const cands = [];
    for (const it of items) {
      const q = it.q;
      if (it.status !== "needs" || !q.cls || q.cls.cat !== "custom" || (it.offer && !it.offerWarn) || q.single || q.kind === "file" || notForAI(q)) continue;
      let kind = q.kind === "textarea" ? "textarea" : AI_TEXT.has(q.kind) ? "text" : q.kind === "checkbox" ? "multi" : "choice";
      let opts = [];
      if (kind === "choice" || kind === "multi") {
        opts = (await W.options(q)).filter(Boolean);
        // A searchable dropdown with nothing listed yet takes a typed answer.
        if (!opts.length) { if (q.kind !== "rselect") continue; kind = "text"; }
      }
      cands.push({ it, kind, opts });
    }
    if (!cands.length) return;
    const who = BACKEND_NAMES[store.draftBackend] || store.draftBackend;
    JR.panel.update({ items, status: `Asking ${who} about ${cands.length} more question${cands.length === 1 ? "" : "s"}…` });
    const info = JR.sites.jobInfo(document);
    const payload = {
      questions: cands.map((c, i) => ({ id: String(i), question: c.it.label, kind: c.kind, options: c.opts,
        max_chars: c.it.q.el.maxLength > 0 ? c.it.q.el.maxLength : 0,
        context: c.it.q.container ? textOf(c.it.q.container).slice(0, 800) : "" })),
      company: info.company, title: info.title, url: location.href,
      jd: JR.sites.jobDescription(document), entries: await jobEntries(),
    };
    let result;
    try {
      result = await helperJob(await api.runtime.sendMessage({ type: "jr:answersStart", payload }));
    } catch (e) {
      for (const c of cands) c.it.why += ` (${who} couldn't help: ${e.message})`;
      return;
    }
    const got = new Map((result.answers || []).map((a) => [a.id, a]));
    for (const [i, c] of cands.entries()) {
      const a = got.get(String(i));
      const q = c.it.q;
      if (!a || W.get(q)) { if (!a) c.it.why = `${who} left this for you`; continue; }
      const picks = a.choices && a.choices.length ? a.choices : a.answer ? [a.answer] : [];
      const done = [];
      for (const p of c.kind === "multi" ? picks : picks.slice(0, 1)) {
        const r = c.kind === "textarea" || (c.kind === "text" && q.kind !== "rselect" && q.kind !== "prompt")
          ? (typeInto(q.el, p) ? { ok: true, chosen: p } : { ok: false })
          : await W.set(q, [p], q.cls, {});
        if (r.ok) done.push(r.chosen);
      }
      if (!done.length || !W.get(q)) { c.it.why = `${who}'s answer didn't fit; answer it here`; continue; }
      const value = done.join(", ");
      filledByUs.set(q.el, { value: W.get(q) || value, source: "ai" });
      mark(q, "review");
      Object.assign(c.it, { status: "filled", value, source: "ai", why: "", canDraft: false });
    }
  }

  function summary() {
    const items = JR.panel.view.items;
    return { site: site && site.name, filled: items.filter((i) => i.status === "filled").map((i) => i.label),
      needs: items.filter((i) => i.status === "needs").map((i) => i.label) };
  }

  /* ------------------------------------------------------------- memory */

  async function snapshot() {
    if (!store) await load();
    if (!store.settings.remember || !site) return;
    const qs = JR.sites.collect(document, site);
    const info = JR.sites.jobInfo(document);
    let posting = null;
    const writes = {};
    for (const q of qs) {
      if (q.kind === "file") continue;
      // Profile, sponsorship and EEO answers live in the Apply kit; so do the kit's optional ones once set there.
      const cls = withoutKitAnswer(classify(q.label, q.kind, q.attrs, q.section, optionTexts(q)), q, {});
      if (cls.cat !== "custom") continue;
      const k = memKey(q.label);
      const v = W.get(q);
      if (!k || !v || v.length > 5000) continue;
      const ours = filledByUs.get(q.el);
      if (ours && JR.dom.sameValue(v, ours.value)) continue;   // still what we put there
      if (lastSaved.get(k) === v) continue;
      lastSaved.set(k, v);
      if (posting === null) posting = JR.sites.jobDescription(document);
      // An answer tied to this company (it, or its question, names the company
      // or its products) is only good here, so it isn't kept.
      const names = R.namesIn(v, info.company, info.title, posting);
      if (names.length || R.mentions(q.label, R.companyNames(info.company)).length) continue;
      writes[k] = { q: q.label, a: v, kind: q.kind, writing: !!cls.writing, company: info.company || "", title: info.title || "",
        names, host: location.hostname, updated: Date.now() };
    }
    if (Object.keys(writes).length) await api.storage.local.set(writes);
  }

  /**
   * The resume skills that fit this job: judged by the keywords Onward scores it by when the
   * app knows the job, and by the posting's own text (from the page or the ATS) either way.
   */
  async function fitSkills(skills) {
    let keywords = [];
    const r = await api.runtime.sendMessage({ type: "jr:jobKeywords", url: location.href }).catch(() => null);
    if (r && !r.error && r.found && Array.isArray(r.keywords)) keywords = r.keywords;
    return R.skillsForPosting(skills, await JR.sites.postingText(document), JR.sites.jobInfo(document).title, { keywords });
  }

  /** The resume's jobs and projects that relate to this posting, for the AI; the rest aren't sent. */
  async function jobEntries() {
    try {
      const info = JR.sites.jobInfo(document);
      return R.relevantEntries(await resumeHistory(), await JR.sites.postingText(document), info.title);
    } catch (e) {
      return "";
    }
  }

  /** Where saved answers went: kept under use:<key>, so editing the answer keeps its history. */
  async function logUse(key, saved) {
    if (!key) return;
    const info = JR.sites.jobInfo(document);
    const uk = "use:" + key.slice(4);
    try {
      const got = await api.storage.local.get([uk, "useLogSince"]);
      const list = Array.isArray(got[uk]) ? got[uk] : [];
      list.push({ company: info.company || "", title: info.title || "", host: location.hostname, date: Date.now(),
        q: saved && saved.q ? saved.q : "" });
      const out = { [uk]: list.slice(-100) };
      if (!got.useLogSince) out.useLogSince = Date.now();
      await api.storage.local.set(out);
    } catch (e) {}
  }

  let snapTimer = 0;
  function onEdit(e) {
    // Only the user's own typing and clicking count; the events this script
    // fires while filling are untrusted.
    if (!e.isTrusted || running) return;
    if (e.target && e.target.closest && e.target.closest("[data-jr-ignore]")) return;
    clearTimeout(snapTimer);
    snapTimer = setTimeout(() => snapshot().catch(() => {}), 800);
  }

  /* -------------------------------------------------------------- drafts */

  /** An answer the model wrote may be written again with a note ("use my Y project, not X"). */
  function canRedraft(it) {
    return !!(store.settings.helper && (it.source === "draft" || it.source === "ai") && it.q
      && (it.q.kind === "textarea" || it.q.kind === "text") && !notForAI(it.q));
  }

  /** A draft for `it`; with `note`, a rewrite of the answer now in the field, as the note asks. */
  async function draft(it, note = "") {
    it.drafting = true;
    it.prompt = "";
    const b = store.draftBackend;
    const verb = note ? "Redrafting" : "Drafting";
    it.why = b === "chatgpt" || b === "claude-code" ? verb + " with your " + BACKEND_NAMES[b] + " login…"
      : verb + " with your " + (BACKEND_NAMES[b] || b) + " key…";
    JR.panel.render();
    const info = JR.sites.jobInfo(document);
    const before = note ? W.get(it.q) || "" : "";
    const payload = {
      question: it.label, context: it.q.container ? textOf(it.q.container).slice(0, 1500) : "",
      company: info.company, title: info.title, url: location.href,
      jd: JR.sites.jobDescription(document), max_chars: it.q.el.maxLength > 0 ? it.q.el.maxLength : 0,
      note, previous: before, entries: await jobEntries(),
    };
    try {
      const start = await api.runtime.sendMessage({ type: "jr:draftStart", payload });
      if (!start || start.error) throw new Error((start && start.error) || "The Onward helper didn't answer.");
      if (start.estimate != null) {
        it.why = "Drafting with your " + (BACKEND_NAMES[b] || b) + " key, about " + (start.estimate < 0.01 ? "under 1¢" : "$" + start.estimate.toFixed(2)) + "…";
        JR.panel.render();
      }
      const end = Date.now() + 15 * 60 * 1000;
      for (;;) {
        await sleep(2000);
        const st = await api.runtime.sendMessage({ type: "jr:draftStatus", id: start.id });
        if (st && st.state === "done") {
          const answer = String(st.result && st.result.answer || "").trim();
          if (!answer) throw new Error("The draft came back empty.");
          // Never over what the user typed: an empty field, or (for a redraft) the answer as it was asked about.
          if ((W.get(it.q) || "") !== before) {
            it.why = note ? "You changed the answer meanwhile, so the new draft wasn't put in. Here it is to copy:"
              : "You started typing, so the draft wasn't inserted.";
            it.prompt = answer;
            return;
          }
          typeInto(it.q.el, answer);
          filledByUs.set(it.q.el, { value: answer, source: "draft" });
          mark(it.q, "review");
          Object.assign(it, { status: "filled", value: answer, source: "draft", why: "", noteOpen: false, note: "" });
          return;
        }
        if (!st || st.state === "error") throw new Error((st && st.error) || "Drafting failed.");
        if (Date.now() > end) throw new Error("Drafting took too long.");
      }
    } catch (e) {
      it.why = e.message;
    } finally {
      it.drafting = false;
      JR.panel.render();
    }
  }

  /* ---------------------------------------------------------------- panel */

  const handlers = {
    fill: () => fill(),
    focus(it) {
      const n = it.q.container || it.q.el;
      n.scrollIntoView({ block: "center", behavior: "smooth" });
      if (typeof it.q.el.focus === "function" && it.q.kind !== "file") try { it.q.el.focus({ preventScroll: true }); } catch (e) {}
    },
    revealSaved(it) {
      it.revealed = true;
      JR.panel.render();
    },
    async useSaved(it) {
      if (it.offerWarn && !it.revealed) return;   // a second, deliberate click is needed
      const r = await W.set(it.q, [it.offer.a], it.q.cls, {});
      if (r.ok) {
        logUse(it.offerKey, it.offer);
        filledByUs.set(it.q.el, { value: r.chosen, source: "remembered" });
        mark(it.q, "review");
        Object.assign(it, { status: "filled", value: r.chosen, source: "remembered", why: "" });
      } else it.why = r.why;
      JR.panel.render();
    },
    draft,
    canRedraft,
    /** "Replace with my resume": overwrite what the page put in this section, keeping Undo. */
    async replaceSection(sec) {
      if (running || sec.undo) return;
      running = true;
      sec.busy = true;
      JR.panel.render();
      try {
        sec.undo = await JR.history.replace(sec.diffs, filledByUs);
        for (const u of sec.undo) mark(u.d.q, "filled");
      } finally {
        sec.busy = false;
        running = false;
        JR.panel.render();
      }
    },
    async undoSection(sec) {
      if (running || !sec.undo) return;
      running = true;
      sec.busy = true;
      JR.panel.render();
      try {
        await JR.history.restore(sec.undo, filledByUs);
        sec.undo = null;
      } finally {
        sec.busy = false;
        running = false;
        JR.panel.render();
      }
    },
    async copy(text, btn) {
      try { await navigator.clipboard.writeText(text); btn.textContent = "Copied"; }
      catch (e) { btn.textContent = "Select the text and press Ctrl+C"; }
    },
    options: () => api.runtime.sendMessage({ type: "jr:openOptions" }),
  };

  /* ------------------------------------------------------------- watching */

  function stepSignature() {
    const t = document.querySelector("[data-automation-id='applyFlowPage'] h2, [data-automation-id='pageHeaderText'], [data-automation-id='progressBarActiveStep']");
    return location.pathname + "|" + (t ? textOf(t) : "");
  }

  // "Go to next job" in the panel, so moving on never needs a trip back to
  // the dashboard: the next job in the list the user was applying from, else
  // the next ready one in the apply queue. Asked once per page.
  let nextAsked = false;
  function askNext() {
    if (nextAsked) return;
    nextAsked = true;
    api.runtime.sendMessage({ type: "jr:nextJob", url: location.href }).then((r) => {
      if (r && r.next && r.next.apply_url && r.next.apply_url !== location.href) JR.panel.update({ next: r.next });
    }).catch(() => {});
  }

  // A sign-in or create-account page before the form: the Apply kit's email
  // and account password go in, once per password box. The button stays the user's.
  const accountTried = new WeakSet();
  async function checkAccount() {
    const form = JR.account.find(document);
    if (!form || accountTried.has(form.password)) return;
    accountTried.add(form.password);
    const acct = await api.runtime.sendMessage({ type: "jr:account" }).catch(() => null);
    JR.panel.mount(handlers);
    if (!acct || acct.error) {
      JR.panel.update({ open: true, items: [], status: (acct && acct.error ? acct.error + ". " : "") +
        "Save one in Onward's Apply kit, under Job site accounts, and this page fills itself next time." });
      return;
    }
    const done = JR.account.fill(form, acct);
    const button = form.kind === "create" ? "Create Account" : "Sign In";
    JR.panel.update({ open: true, items: [], status: done.length
      ? `Filled your email and account password. Tick any agreement yourself, then press ${button}.`
      : `Your account details are already in. Press ${button} when you're ready.` });
  }

  let checkTimer = 0;
  function check() {
    checkConfirmation();
    if (!site) site = JR.sites.detect(document);
    if (auto) { autoCheck(); return; }
    if (site && site.workday) checkAccount();
    const form = site && JR.sites.formRoot(document, site);
    if (!form) return;
    // Ties this tab to the job, so its confirmation page is recognized later.
    getPrepared();
    JR.panel.mount(handlers);
    if (inFrame) JR.panel.update({ frame: true });
    askNext();
    const sig = stepSignature();
    if (sig !== stepSig) {
      const first = !stepSig;
      stepSig = sig;
      Promise.all([load(), getPrepared()]).then(async ([, prep]) => {
        // After the user has filled this form once, every next step fills itself, and a job the
        // apply queue prepared fills from the start: opening it is the go-ahead.
        const keepGoing = store.settings.fillSteps && engaged();
        const queued = !!(prep && prep.state === "ready");
        if ((store.settings.autoRun || keepGoing || queued) && !stepsFilled.has(sig)) {
          if (!first) JR.panel.update({ open: true, step: "", items: [], status: "New step. Filling…" });
          await sleep(500);   // the step's fields can still be arriving
          if (stepSignature() === sig) fill();
        } else if (!first && JR.panel.view.open) {
          JR.panel.update({ step: "new", items: [], status: "New step. Press Fill this step when you're ready." });
        }
      });
    }
  }

  // Whether the user has pressed Autofill on this form, kept for the tab's
  // session so a step that reloads the page (some Workday sites) keeps going.
  const ENGAGED = "onward-autofill:filled:" + location.host;
  function engaged() {
    try { return sessionStorage.getItem(ENGAGED) === "1"; } catch (e) { return !!engagedHere; }
  }
  let engagedHere = false;
  function markEngaged() {
    engagedHere = true;
    try { sessionStorage.setItem(ENGAGED, "1"); } catch (e) {}
  }

  /* Greenhouse (Remix) and other server-rendered React apps hydrate the
     whole document. Anything added to the DOM before hydration finishes
     makes React discard and re-render the page, which breaks its handlers,
     so nothing is added until the page has loaded and gone quiet. */
  function settled() {
    return new Promise((resolve) => {
      const start = () => {
        let quiet = 0;
        const done = () => { clearTimeout(quiet); clearTimeout(cap); mo.disconnect(); resolve(); };
        const mo = new MutationObserver(() => { clearTimeout(quiet); quiet = setTimeout(done, 700); });
        mo.observe(document.documentElement, { childList: true, subtree: true });
        quiet = setTimeout(done, 700);
        const cap = setTimeout(done, 6000);
      };
      if (document.readyState === "complete") start();
      else window.addEventListener("load", start, { once: true });
    }).then(pageLive);
  }

  /* Whether the page's own scripts have taken over the form (src/page/live.js
     answers from the page's world). No answer means there's nothing to wait for. */
  function askLive() {
    return new Promise((resolve) => {
      const done = (v) => { clearTimeout(t); window.removeEventListener("message", on); resolve(v); };
      const on = (e) => { if (e.data && typeof e.data.onwardLive === "boolean") done(e.data.onwardLive); };
      const t = setTimeout(() => done(true), 1500);
      window.addEventListener("message", on);
      window.postMessage({ onwardAsk: "live" }, location.origin);
    });
  }

  /* A tab in the background runs the page's scripts late, so a server-rendered
     form can sit there for a while before it works. */
  async function pageLive() {
    const end = Date.now() + 120000;
    while (!(await askLive()) && Date.now() < end) await sleep(500);
  }

  for (const t of ["input", "change", "click", "keyup"]) document.addEventListener(t, onEdit, true);
  settled().then(async () => {
    await startAuto();
    const obs = new MutationObserver(() => {
      clearTimeout(checkTimer);
      checkTimer = setTimeout(check, 600);
    });
    obs.observe(document.documentElement, { childList: true, subtree: true });
    check();
  });

  api.runtime.onMessage.addListener((msg, sender, respond) => {
    if (!msg || msg.type !== "jr:fill") return false;
    if (!site) site = JR.sites.detect(document);
    if (!site || !JR.sites.formRoot(document, site)) return false;   // let a frame with the form answer
    JR.panel.mount(handlers);
    fill().then(respond, (e) => respond({ error: e.message }));
    return true;
  });

  api.storage.onChanged.addListener((changes, area) => {
    if (area === "local" && (changes.profile || changes.answers || changes.settings)) store = null;
  });

  /* ----------------------------------------------------------- auto-apply
   * Only in a tab the background opened for an auto-apply run. Each step is
   * filled as usual, then reported to the Onward app with what was filled
   * from where, what is still missing, any CAPTCHA and any error on the
   * page. The app replies: "next" (press the step's Next, or Sign In /
   * Create Account), "submit" (press Submit: only on the last step, and only
   * in a live run), "stop" (leave the filled form) or "hold" (leave the tab
   * to the user). Nothing is pressed without that reply. */

  let autoBusy = false, autoAgain = false;
  const autoHandled = new Set();          // step signatures already reported
  const autoTries = new Map();            // step signature -> times reported
  const autoAccounts = new WeakSet();     // account forms already reported, by password box

  async function startAuto() {
    const r = await api.runtime.sendMessage({ type: "jr:autoRun" }).catch(() => null);
    if (r && r.run && r.run.run_id) auto = Object.assign({ done: false }, r.run);
  }

  const runName = () => (auto.mode === "live" ? "live run" : "dry run");

  function autoStatus(text) {
    if (!JR.panel.mount(handlers)) return;
    if (inFrame) JR.panel.update({ frame: true });
    JR.panel.update({ open: true, auto: { mode: auto.mode, text: "Onward auto-apply: " + text } });
  }

  function autoCheck() {
    if (!auto || auto.done) return;
    if (autoBusy) { autoAgain = true; return; }
    autoBusy = true;
    autoStep().catch((e) => autoEnd("error", "The page script failed: " + e.message)).finally(() => {
      autoBusy = false;
      if (autoAgain) { autoAgain = false; setTimeout(autoCheck, 300); }
    });
  }

  const progress = () => api.runtime.sendMessage({ type: "jr:autoProgress" }).catch(() => null);

  async function autoEnd(outcome, detail) {
    if (!auto || auto.done) return;
    auto.done = true;
    await api.runtime.sendMessage({ type: "jr:autoResult", outcome, detail: detail || "" }).catch(() => null);
  }

  async function send(report) {
    const reply = await api.runtime.sendMessage({ type: "jr:autoReport", report }).catch((e) => ({ error: e.message }));
    if (!reply || reply.error) return { action: "hold", reasons: ["Couldn't reach the extension's background: " + ((reply && reply.error) || "no answer")], run_id: auto.run_id };
    return reply;
  }

  /** Presses a button for the run. Never called outside one. */
  async function press(b) {
    if (!auto || auto.done || !b) return false;
    b.scrollIntoView({ block: "center" });
    await sleep(300);
    clickSeq(JR.dom.coverOf(b) || b);    // Workday's click filter, when one lies over the button
    return true;
  }

  const emailChoicePressed = new Set();

  async function autoStep() {
    if (!site) site = JR.sites.detect(document);
    if (auto.submittedAt) return afterSubmit();
    if (site && site.workday) {
      const acct = JR.account.find(document);
      if (acct) return autoAccount(acct);
      if (JR.account.verifyPage(document)) return reportPage("verify:" + location.pathname, { step: "Verify email", account: "verify" });
      // Sign-in pages that lead with Google and Apple show the email and password boxes only after
      // "Sign in with email". Pressing it only shows them; nothing is signed in or created.
      const viaEmail = JR.account.emailChoice(document);
      if (viaEmail && !emailChoicePressed.has(location.pathname)) {
        emailChoicePressed.add(location.pathname);
        autoStatus(`${runName()}, choosing to sign in with email`);
        await press(viaEmail);
        return;
      }
    }
    const form = site && JR.sites.formRoot(document, site);
    const next = site && JR.sites.nextButton(document, site);
    const submit = site && JR.sites.submitButton(document, site);
    if (!form && !next && !submit) {
      if (captchaShown(document)) return reportPage("captcha:" + location.pathname, { step: "Bot check" });
      return;   // nothing to work on yet
    }
    const sig = stepSignature();
    if (autoHandled.has(sig)) return;
    autoHandled.add(sig);
    const tries = (autoTries.get(sig) || 0) + 1;
    autoTries.set(sig, tries);
    stepSig = sig;
    progress();
    autoStatus(`${runName()}, filling`);
    lastItems = [];
    if (form) {
      await fill();
      if (auto.attest) await attestBoxes(lastItems);
      await sleep(500);   // fields commit on blur
    }
    const final = !!JR.sites.submitButton(document, site) && !JR.sites.nextButton(document, site);
    const report = () => Object.assign(itemsReport(lastItems), { step: stepName(), final, captcha: captchaShown(document),
      errors: pageErrors(document), account: null, url: location.href });
    autoStatus(`${runName()}, checking with Onward`);
    let reply = await send(report());
    // "revise": Onward rewrote some answers; they go into their fields and the step is reported again.
    for (let n = 0; reply.action === "revise" && n < 3 && !auto.done; n++) {
      autoStatus(`${runName()}, putting in Onward's revised answers`);
      await revise(reply.answers);
      await sleep(500);
      reply = await send(report());
    }
    if (auto.done) return;
    if (reply.action === "revise") {
      autoStatus("held: Onward's revised answers still didn't pass.");
      return autoEnd("held", "Answers were revised three times and still didn't pass.");
    }
    if (reply.action === "next") {
      if (final) return autoEnd("error", "Onward said next on the last step.");
      const b = JR.sites.nextButton(document, site);
      if (!b) return autoEnd("error", "Couldn't find the button to the next step.");
      autoStatus(`${runName()}, going to the next step`);
      await press(b);
      if (await moved(() => stepSignature() !== sig || !!JR.account.find(document) || !!confirmationShown())) return;
      // Still here: report the step again with whatever the page now says is wrong.
      if (tries >= 2) return autoEnd("error", "The page didn't go on after Next." + errorsLine());
      autoHandled.delete(sig);
      autoAgain = true;
      return;
    }
    if (reply.action === "submit") return autoSubmit(reply, final);
    return settle(reply);
  }

  /** "stop" or "hold" (or anything else): the run ends with the form left as it is. */
  function settle(reply) {
    const reasons = (reply.reasons || []).filter(Boolean).join(" ");
    if (reply.action === "stop") {
      autoStatus(auto.mode === "dry" && !reasons ? "dry run finished. Nothing was submitted." : `stopped. ${reasons || "Nothing was submitted."}`);
      return autoEnd("stopped", reasons);
    }
    if (reply.action === "hold") {
      autoStatus(`held: ${reasons || "Onward left this one for you."}`);
      return autoEnd("held", reasons);
    }
    if (reply.action === "revise") {
      autoStatus("held: nothing on this page to revise.");
      return autoEnd("held", "Onward sent revised answers for a page without those questions.");
    }
    autoStatus("stopped: Onward's answer wasn't understood.");
    return autoEnd("error", "Unknown reply: " + String(reply.action));
  }

  async function autoSubmit(reply, final) {
    const b = JR.sites.submitButton(document, site);
    // Every condition again, on this side too.
    if (auto.mode !== "live" || reply.mode !== "live" || reply.run_id !== auto.run_id || !final || !b) {
      autoStatus("stopped before Submit. Nothing was submitted.");
      return autoEnd("stopped", auto.mode !== "live" ? "Dry run: Submit is never pressed." : !b ? "Couldn't find the Submit button." : "Submit wasn't allowed on this step.");
    }
    const ok = await api.runtime.sendMessage({ type: "jr:autoSubmitted" }).catch(() => null);
    if (!ok || !ok.ok) {
      autoStatus("stopped before Submit. Nothing was submitted.");
      return autoEnd("stopped", "The run's Submit wasn't confirmed.");
    }
    auto.submittedAt = Date.now();
    autoStatus("live run, submitted. Waiting for the site to confirm.");
    await press(b);
    return afterSubmit();
  }

  /** After Submit, on this page or the one it led to: confirmed, held for a CAPTCHA, or unconfirmed. */
  async function afterSubmit() {
    const end = auto.submittedAt + (auto.confirm_wait || 30000);
    while (auto && !auto.done) {
      if (confirmationShown()) {
        await checkConfirmation();   // the application is recorded before the run ends and its tab closes
        autoStatus("live run, submitted and confirmed.");
        return autoEnd("confirmed", "");
      }
      if (captchaShown(document)) {
        autoStatus("held: a bot check appeared after Submit. Finish it yourself.");
        return autoEnd("held", "A CAPTCHA or bot check appeared after Submit.");
      }
      const errs = Date.now() - auto.submittedAt > 2000 ? pageErrors(document) : [];
      if (errs.length) {
        autoStatus("submitted, but the page shows errors. Check it yourself.");
        return autoEnd("unconfirmed", "The page showed errors after Submit:" + errorsLine(errs));
      }
      if (Date.now() > end) {
        autoStatus("submitted, but the site didn't confirm it. Check it yourself.");
        return autoEnd("unconfirmed", `No confirmation within ${Math.round((auto.confirm_wait || 30000) / 1000)} seconds.`);
      }
      await sleep(1000);
    }
  }

  /** Waits for the page to move on after a press. */
  async function moved(test, timeout = 20000) {
    const end = Date.now() + timeout;
    while (Date.now() < end) {
      await sleep(500);
      if (test()) return true;
    }
    return false;
  }

  /** A page with nothing to fill (an email check, a bot check): reported once, never pressed. */
  async function reportPage(key, extra) {
    if (autoHandled.has(key)) return;
    autoHandled.add(key);
    progress();
    autoStatus(`${runName()}, checking with Onward`);
    const reply = await send(Object.assign({ fields: [], needs: [], final: false, captcha: captchaShown(document),
      errors: pageErrors(document), account: null, url: location.href }, extra));
    if (auto.done) return;
    if (reply.action === "next" || reply.action === "submit") {
      autoStatus("held: nothing on this page to go on with.");
      return autoEnd("held", "Onward said " + reply.action + " on a page with nothing to press: " + extra.step + ".");
    }
    return settle(reply);
  }

  /** A Workday sign-in or create-account page: filled as always, then pressed only on "next". */
  async function autoAccount(form) {
    if (autoAccounts.has(form.password)) return;
    autoAccounts.add(form.password);
    progress();
    const step = form.kind === "create" ? "Create Account" : "Sign In";
    autoStatus(`${runName()}, filling ${step}`);
    const acct = await api.runtime.sendMessage({ type: "jr:account" }).catch((e) => ({ error: e.message }));
    const needs = [];
    if (!acct || acct.error) needs.push({ label: "Job site account", why: (acct && acct.error) || "Onward didn't answer." });
    else JR.account.fill(form, acct);
    await sleep(300);
    const agree = JR.account.agreement(form);
    const box = (label, el, kind) => ({ label, kind, required: true, value: kind === "password" ? "" : el.value,
      source: el.value ? "kit" : null, status: el.value ? "filled" : "needs" });
    const fields = [box("Email", form.email, "email"), box("Password", form.password, "password")];
    if (form.verify) fields.push(box("Verify password", form.verify, "password"));
    for (const f of fields) if (f.status === "needs" && !needs.length) needs.push({ label: f.label, why: "no saved account details" });
    const agreeLabel = agree ? (textOf(agree.closest("label")) || labelFor(agree) || "Agreement") : "";
    if (agree) fields.push({ label: agreeLabel, kind: "checkbox", required: true, value: agree.checked ? "checked" : "",
      source: agree.checked ? "page" : null, status: agree.checked ? "had" : "needs" });
    const reply = await send({ step, final: false, fields, needs, captcha: captchaShown(document), errors: pageErrors(document),
      account: form.kind, url: location.href });
    if (auto.done) return;
    if (reply.action === "next" && !auto.accounts) {
      autoStatus(`held: press ${step} yourself.`);
      return autoEnd("held", "Onward isn't allowed to sign in or create accounts.");
    }
    if (reply.action !== "next") {
      if (reply.action === "submit") { autoStatus("held: Submit on an account page."); return autoEnd("held", "Onward said submit on an account page."); }
      return settle(reply);
    }
    if (!form.password.value || !form.email.value) {
      autoStatus("held: the account details aren't filled in.");
      return autoEnd("held", "The email or password box is empty.");
    }
    if (agree && !agree.checked) {
      // Only when the user let Onward agree for them (the reply's "attest", else the run's).
      const attest = typeof reply.attest === "boolean" ? reply.attest : auto.attest;
      if (!attest) {
        autoStatus(`held: tick "${agreeLabel}" yourself.`);
        return autoEnd("held", "The agreement needs ticking and Onward may not agree for you.");
      }
      agree.click();
      if (!agree.checked) return autoEnd("held", "Couldn't tick the agreement.");
    }
    const b = JR.account.button(form);
    if (!b) { autoStatus(`held: press ${step} yourself.`); return autoEnd("held", `Couldn't find the ${step} button.`); }
    autoStatus(`${runName()}, pressing ${step}`);
    await press(b);
    if (await moved(() => !form.password.isConnected || !visible(form.password))) return;
    // Each company's Workday keeps its own accounts: a sign-in the site says is wrong usually means
    // there's no account here yet. Create one, once per run; that form is reported and pressed the same way.
    const create = form.kind === "signin" && !auto.createTried && JR.account.createLink(document, pageErrors(document));
    if (create) {
      auto.createTried = true;
      autoStatus(`${runName()}, no account on this site yet; creating one`);
      await press(create);
      return;
    }
    autoStatus(`held: ${step} didn't go through.`);
    return autoEnd("held", `${step} didn't go through.` + errorsLine());
  }

  /* Consent and "I certify my answers are true" boxes: ticked only in a run where the user allowed it. */
  const ATTEST = /\b(i (hereby )?(certify|attest|confirm|acknowledge|agree|consent)|by (checking|ticking|selecting) this box|i have read and (agree|consent|accept|acknowledge)|terms (and|&) conditions|privacy (policy|notice))\b/i;
  // What agreeing reads like in a list ("Please confirm you have read our privacy policy": "I agree").
  const AGREE = ["I agree", "I acknowledge", "I accept", "I confirm", "I understand", "Agree", "Acknowledge", "Accept", "Yes, I agree", "Yes"];
  const CHOICE = new Set(["select", "rselect", "listbutton", "radio"]);
  async function attestBoxes(items) {
    for (const it of items) {
      const q = it.q;
      // A question the Apply kit owns (text-message opt-ins) is never agreed to here.
      if (it.status !== "needs" || !q || (q.cls && q.cls.cat === "std") || !ATTEST.test(it.label || "")) continue;
      let value = "";
      if (q.kind === "checkbox" && q.single && !q.el.checked) {
        q.el.click();
        if (q.el.checked) value = "checked";
      } else if (CHOICE.has(q.kind)) {
        const r = await W.set(q, AGREE, { cat: "attest" }, {});
        if (r.ok) value = r.chosen;
      }
      if (!value) continue;
      filledByUs.set(q.el, { value, source: "attest" });
      mark(q, "filled");
      Object.assign(it, { status: "filled", value, source: "attest", why: "" });
    }
  }

  /** Puts Onward's revised answers into the fields with those exact labels. */
  async function revise(answers) {
    for (const a of Array.isArray(answers) ? answers : []) {
      const value = String((a && a.value) || "");
      const it = lastItems.find((x) => x.kind && x.q && x.label === String((a && a.label) || ""));
      if (!it || !value) continue;
      const q = it.q;
      const typed = q.kind === "textarea" || (AI_TEXT.has(q.kind) && q.kind !== "rselect" && q.kind !== "prompt");
      const r = typed ? (typeInto(q.el, value) ? { ok: true, chosen: value } : { ok: false }) : await W.set(q, [value], q.cls || {}, {});
      if (!r.ok) continue;
      const source = it.status === "filled" && it.source ? it.source : "ai";
      const now = W.get(q) || r.chosen;
      filledByUs.set(q.el, { value: now, source });
      mark(q, "review");
      Object.assign(it, { status: "filled", value: now, source, why: "" });
    }
  }

  /** A text field's character limit: its maxlength, or one its question states ("500 characters max"). */
  function maxChars(q) {
    if (!q || !q.el || !(q.kind === "textarea" || AI_TEXT.has(q.kind))) return 0;
    if (q.el.maxLength > 0) return q.el.maxLength;
    const t = (q.container ? q.container.textContent : q.label || "") || "";
    const m = t.match(/(?:max(?:imum)?|up to|limit(?:ed)? to|no more than|at most|under)\s*(?:of\s*)?(\d[\d,]*)\s*(?:characters|chars)\b/i)
      || t.match(/(\d[\d,]*)\s*(?:characters|chars)\s*(?:max(?:imum)?|or (?:less|fewer)|limit)\b/i);
    return m ? Number(m[1].replace(/,/g, "")) || 0 : 0;
  }

  /* What goes in a report. */

  // Where a filled value came from, in the app's words.
  const SOURCE = { profile: "kit", std: "std", eeo: "eeo", remembered: "saved", resume: "resume", tailored: "resume", draft: "ai", attest: "attest" };
  function sourceOf(it) {
    if (it.status === "had") return "page";   // already there: put in by the site or the user, not by Onward
    if (it.status !== "filled") return null;
    if (it.source === "ai") return it.prepared ? "prepared" : "ai";
    if (it.history && it.kind !== "file") return it.source === "profile" ? "kit" : "history";
    return SOURCE[it.source] || it.source || null;
  }

  const REQUIRED_MARK = ".required, .asterisk, abbr[title='required'], [class*='_required'], [class*='is-required'], [class*='required-mark']";
  /** Whether the form marks a question required: the attribute, aria-required, or an asterisk by its label. */
  function isRequired(q) {
    if (!q || !q.el) return false;
    const controls = q.controls && q.controls.length ? q.controls : [q.el];
    if (controls.some((c) => c.required || c.getAttribute("aria-required") === "true")) return true;
    if (q.el.getAttribute("aria-required") === "true") return true;
    const box = q.container || q.box;
    if (box) {
      if (box.querySelector("[required], [aria-required='true']")) return true;
      for (const l of box.querySelectorAll("label, legend, [id$='-label'], .label, .application-label, .ashby-application-form-question-title")) {
        if (l.closest("[data-jr-ignore]")) continue;
        if (l.matches(REQUIRED_MARK) || l.querySelector(REQUIRED_MARK) || /\*\s*$/.test(l.textContent || "")) return true;
      }
    }
    const own = q.el.labels && q.el.labels[0];
    return !!(own && (own.querySelector(REQUIRED_MARK) || /\*\s*$/.test(own.textContent || "")));
  }

  function itemsReport(items) {
    const fields = [], needs = [];
    for (const it of items) {
      const label = String(it.label || "");
      // Rows the resume has and the form lacks come without a field of their own (no kind).
      const required = it.kind ? isRequired(it.q) : false;
      const f = { label, kind: it.kind || "", required,
        value: it.status === "needs" ? "" : String(it.value == null ? "" : it.value), source: sourceOf(it), status: it.status };
      const max = it.kind ? maxChars(it.q) : 0;
      if (max) f.max_chars = max;
      fields.push(f);
      if (it.status === "needs") {
        const n = { label, why: String(it.why || ""), required };
        // What the form offered, so a choice nothing matched can be looked into later.
        if (Array.isArray(it.options) && it.options.length) n.options = it.options.slice(0, 30).map((o) => String(o).slice(0, 120));
        needs.push(n);
      }
    }
    return { fields, needs };
  }

  function stepName() {
    const t = document.querySelector("[data-automation-id='applyFlowPage'] h2, [data-automation-id='pageHeaderText'], [data-automation-id='progressBarActiveStep']");
    return (t && textOf(t)) || "Application";
  }

  const CAPTCHA_SRC = /recaptcha|hcaptcha|challenges\.cloudflare\.com|turnstile|arkoselabs|funcaptcha|captcha/i;
  const HUMAN_TEXT = /verify (that )?you('re| are) (a )?human|are you a robot|i'?m not a robot|confirm you('re| are) (a )?human|complete the security check|checking (if|that) (the site connection is secure|you are human)/i;
  /**
   * A CAPTCHA or bot check the user has to answer: a reCAPTCHA, hCaptcha or Turnstile challenge
   * shown on the page, or a "verify you are human" message. The invisible score-only reCAPTCHA
   * many forms load (no challenge shown) doesn't count, or every such form would stop.
   */
  function captchaShown(doc) {
    for (const f of doc.querySelectorAll("iframe")) {
      const src = f.getAttribute("src") || "";
      if (!CAPTCHA_SRC.test(src) && !/captcha|challenge|turnstile|verify you are human/i.test(f.title || "")) continue;
      if (/[?&]size=invisible\b/.test(src) || f.closest(".grecaptcha-badge")) continue;
      const r = f.getBoundingClientRect();
      if (visible(f) && r.width >= 30 && r.height >= 30) return true;
    }
    for (const n of doc.querySelectorAll(".g-recaptcha, .h-captcha, .cf-turnstile, #challenge-form, #cf-challenge-running, #challenge-stage")) {
      if (n.tagName === "BUTTON" || n.tagName === "INPUT" || n.getAttribute("data-size") === "invisible") continue;
      const r = n.getBoundingClientRect();
      if (visible(n) && r.width >= 30 && r.height >= 30) return true;
    }
    for (const n of doc.querySelectorAll("h1, h2, h3, h4, p, label, [role='alert'], [role='dialog'], [role='status']")) {
      if (n.closest("#onward-autofill")) continue;
      const t = n.textContent || "";
      if (t.length <= 300 && HUMAN_TEXT.test(t) && visible(n)) return true;
    }
    return false;
  }

  const ERROR_SPOTS = "[role='alert'], [data-automation-id='errorMessage'], [data-automation-id='errorBanner'], [data-automation-id='inputError'], " +
    ".error-message, .field-error, .error, .invalid-feedback, .helper-text--error, [class*='error-message'], [class*='errorMessage'], [class*='_error_']";
  /** What the page says is wrong: fields marked invalid and visible error messages. */
  function pageErrors(doc) {
    const out = [];
    const add = (t) => {
      t = String(t || "").replace(/\s+/g, " ").trim().slice(0, 300);
      if (t && !out.includes(t)) out.push(t);
    };
    for (const el of doc.querySelectorAll("[aria-invalid='true']")) {
      if (el.closest("#onward-autofill, [data-jr-ignore]") || !(visible(el) || visible(el.parentElement))) continue;
      const ids = (el.getAttribute("aria-errormessage") || el.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean);
      const msg = ids.map((id) => doc.getElementById(id)).filter((n) => n && visible(n)).map(textOf).join(" ");
      add(`${labelFor(el) || el.getAttribute("aria-label") || el.name || "A field"}: ${msg || "marked as not valid"}`);
    }
    for (const n of doc.querySelectorAll(ERROR_SPOTS)) {
      if (n.closest("#onward-autofill, [data-jr-ignore]") || !visible(n)) continue;
      const t = textOf(n);
      if (!t || t.length > 400 || CONFIRM_TEXT.test(t)) continue;
      add(t);
    }
    return out.slice(0, 20);
  }

  function errorsLine(errs = pageErrors(document)) {
    return errs.length ? " " + errs.join("; ") : "";
  }

  JR.main = { fill, snapshot, summary };
})(globalThis);
