/* Background: the toolbar button and shortcut, and the only code that talks
 * to the local Onward helper (server.py on 127.0.0.1:8765). Content
 * scripts can't reach it themselves because of the page's CORS rules.
 *
 * The app holds what forms are filled with (the Apply kit, the standard
 * answers, the master resume); this keeps the last copy it sent, for when
 * the app isn't running. Saved answers live here and the app keeps a backup. */
"use strict";

const api = globalThis.browser || globalThis.chrome;
const HELPER = "http://127.0.0.1:8765";
const SUPPORTED = /^https:\/\/([a-z0-9-]+\.)*(greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|myworkdaysite\.com)\//i;

async function helper(path, body) {
  // The custom header makes a browser preflight any cross-site attempt to
  // send the same request, and the helper never answers preflights.
  const init = { headers: { "X-Onward-Client": "autofill", "X-Onward-Version": api.runtime.getManifest().version } };
  if (body !== undefined) {
    init.method = "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(HELPER + path, init);
  } catch (e) {
    throw new Error("Onward isn't running. Open the Onward app.");
  }
  let data = null;
  try { data = await res.json(); } catch (e) {}
  if (!res.ok) throw new Error((data && data.error) || `The helper answered ${res.status}.`);
  return data;
}

// The job (from Onward) that each tab's form belongs to, so the "application
// received" page can be tied to it even when its URL is different
// (Workday, embedded forms). Session storage survives the service worker
// being stopped; it is cleared when the browser closes.
const tabJobs = {
  async get(tabId) {
    try { return (await api.storage.session.get("tab:" + tabId))["tab:" + tabId] || null; } catch (e) { return null; }
  },
  async set(tabId, job) {
    try { await api.storage.session.set({ ["tab:" + tabId]: Object.assign({ at: Date.now() }, job) }); } catch (e) {}
  },
  async del(tabId) {
    try { await api.storage.session.remove("tab:" + tabId); } catch (e) {}
  },
};
if (api.tabs && api.tabs.onRemoved) api.tabs.onRemoved.addListener((tabId) => { tabJobs.del(tabId); });

function clip(s, n) {
  return String(s == null ? "" : s).slice(0, n);
}

/* ----------------------------------------------------------- auto-apply
 * Off unless the user turns it on in the Onward app, which decides
 * everything: which job, dry run or live, and after each step whether to go
 * on, submit, stop or hold. This side opens the job in a background tab, ties
 * the run to that tab, and passes the page's reports and the app's replies
 * between them. One run at a time. */

const AUTO = {
  every: 2,                        // minutes between asks for the next run
  stale: 10 * 60 * 1000,           // no progress this long: timed out
  noStart: 3 * 60 * 1000,          // the page never started the run: no form there
  confirmWait: 30 * 1000,          // after Submit, how long the page waits for "application received"
  afterSubmit: 2 * 60 * 1000,      // after Submit, how long before the run ends without a word from the page
};
const RUN_KEY = "autoapply:run";
const ACTIONS = new Set(["next", "submit", "stop", "hold", "revise"]);
const OUTCOMES = new Set(["submitted", "confirmed", "unconfirmed", "held", "stopped", "error"]);
// Outcomes that leave nothing for the user in the tab. A held, stopped or failed run keeps its tab open.
const CLOSE_AFTER = new Set(["submitted", "confirmed", "timeout"]);

const runs = {
  async get() {
    try { return (await api.storage.session.get(RUN_KEY))[RUN_KEY] || null; } catch (e) { return null; }
  },
  async set(run) {
    try { await api.storage.session.set({ [RUN_KEY]: run }); } catch (e) {}
  },
  async del() {
    try { await api.storage.session.remove(RUN_KEY); } catch (e) {}
  },
};

/** The active run, when the message came from its tab. */
async function runFor(sender) {
  const run = await runs.get();
  return run && run.tabId != null && sender && sender.tab && sender.tab.id === run.tabId ? run : null;
}

let autoTick = null;
/** Every couple of minutes: checks on the active run, or asks the app for the next one. */
function autoApplyTick() {
  if (!autoTick) {
    autoTick = (async () => {
      const run = await runs.get();
      if (run) return checkRun(run);
      let got;
      try { got = await helper("/api/autoapply/next"); } catch (e) { return null; }
      if (!got || got.enabled === false || !got.run_id) return null;
      return startRun(got);
    })().finally(() => { autoTick = null; });
  }
  return autoTick;
}

async function startRun(got) {
  const run = {
    run_id: clip(got.run_id, 100), key: clip(got.key, 500), mode: got.mode === "live" ? "live" : "dry",
    apply_url: clip(got.apply_url, 2000), attest: got.attest === true, accounts: got.accounts !== false,
    company: clip(got.company, 200), title: clip(got.title, 300), tabId: null, started: Date.now(), progress: Date.now(),
    started_page: false, steps: 0, lastAction: "", submittedAt: 0,
  };
  // Only the job sites the extension knows; never any other address.
  if (!SUPPORTED.test(run.apply_url)) {
    await postResult(run, "error", "Not a job site the extension fills: " + run.apply_url);
    return null;
  }
  await runs.set(run);
  let tab;
  try {
    tab = await api.tabs.create({ url: run.apply_url, active: false });
  } catch (e) {
    // No browser window open: a new one, kept out of the way.
    try {
      const win = await api.windows.create({ url: run.apply_url, focused: false });
      tab = win && win.tabs && win.tabs[0];
    } catch (e2) {}
    if (!tab) {
      await finishRun(run, "error", "Couldn't open a tab: " + e.message);
      return null;
    }
  }
  run.tabId = tab.id;
  await runs.set(run);
  // So the "application received" page counts for this job (Ashby and Workday show no URL for it).
  await tabJobs.set(tab.id, { key: run.key, company: run.company, title: run.title });
  return run;
}

async function checkRun(run) {
  const now = Date.now();
  if (run.tabId != null) {
    try { await api.tabs.get(run.tabId); } catch (e) { return finishRun(run, "stopped", "The tab was closed before the run finished."); }
  }
  if (run.submittedAt && now - run.submittedAt > AUTO.afterSubmit) {
    return finishRun(run, "submitted", "Submit was pressed; the page never showed whether the application went through.");
  }
  if (!run.started_page && now - run.started > AUTO.noStart) return finishRun(run, "error", "No application form showed up on the page.");
  if (now - run.progress > AUTO.stale) return finishRun(run, "timeout", "No progress for 10 minutes.");
  return run;
}

async function postResult(run, outcome, detail) {
  try { await helper("/api/autoapply/result", { run_id: run.run_id, outcome, detail: clip(detail, 2000) }); } catch (e) {}
}

/** Ends the run: the app gets the outcome, and the tab closes unless something in it is left for the user. */
async function finishRun(run, outcome, detail) {
  const live = await runs.get();
  if (!live || live.run_id !== run.run_id) return null;   // already ended
  await runs.del();
  await postResult(run, outcome, detail);
  if (CLOSE_AFTER.has(outcome) && run.tabId != null) api.tabs.remove(run.tabId).catch(() => {});
  return null;
}

function cleanReport(r, run, sender) {
  const list = (x, n) => (Array.isArray(x) ? x.slice(0, n) : []);
  return {
    run_id: run.run_id,
    url: clip((sender && sender.url) || r.url, 2000),
    step: clip(r.step, 200),
    index: run.steps,
    final: !!r.final,
    fields: list(r.fields, 300).map((f) => Object.assign({
      label: clip(f && f.label, 500), kind: clip(f && f.kind, 30), required: !!(f && f.required),
      value: clip(f && f.value, 5000), source: f && f.source ? clip(f.source, 20) : null, status: clip(f && f.status, 20),
    }, f && Number(f.max_chars) > 0 ? { max_chars: Math.min(Math.floor(Number(f.max_chars)), 100000) } : {})),
    needs: list(r.needs, 100).map((n) => ({ label: clip(n && n.label, 500), why: clip(n && n.why, 500), required: !!(n && n.required) })),
    captcha: !!r.captcha,
    errors: list(r.errors, 30).map((e) => clip(e, 500)),
    account: ["signin", "create", "verify"].includes(r.account) ? r.account : null,
  };
}

if (api.alarms) {
  api.alarms.get("autoapply").then((a) => {
    if (!a) api.alarms.create("autoapply", { delayInMinutes: 1, periodInMinutes: AUTO.every });
  }).catch(() => {});
  api.alarms.onAlarm.addListener((a) => { if (a.name === "autoapply") autoApplyTick().catch(() => {}); });
}
if (api.tabs && api.tabs.onRemoved) {
  api.tabs.onRemoved.addListener(async (tabId) => {
    const run = await runs.get();
    if (run && run.tabId === tabId) finishRun(run, "stopped", "The tab was closed before the run finished.");
  });
}

/* ------------------------------------------------------------------ kit */

const KIT_FRESH = 60 * 1000;
let kitAsk = null;

/** What forms are filled with, from the app; its last copy when the app isn't running. */
async function getKit(fresh = false) {
  const { kit } = await api.storage.local.get("kit");
  if (!fresh && kit && Date.now() - (kit.fetched || 0) < KIT_FRESH) return kit;
  if (!kitAsk) {
    kitAsk = (async () => {
      await migrate();
      const got = await helper("/api/kit");
      const next = Object.assign({}, got, { fetched: Date.now() });
      await api.storage.local.set({ kit: next });
      await restoreMemory(got.memory);
      return next;
    })().finally(() => { kitAsk = null; });
  }
  try {
    return await kitAsk;
  } catch (e) {
    if (kit) return Object.assign({}, kit, { offline: true });
    throw e;
  }
}

/* Before 0.3 the extension kept its own copy of the profile, the standard
 * answers, a resume and work history. The profile and answers go to the app
 * where it has nothing for a field; the rest the app has itself. */
const LEGACY = ["profile", "answers", "resume", "history"];
async function migrate() {
  const old = await api.storage.local.get(LEGACY);
  if (!old.profile && !old.answers && !old.resume && !old.history) return;
  const remote = await helper("/api/state");
  for (const key of ["profile", "answers"]) {
    const mine = old[key] && typeof old[key] === "object" ? old[key] : {};
    const theirs = (remote[key] && remote[key].value) || {};
    const merged = Object.assign({}, theirs);
    let added = 0;
    for (const [k, v] of Object.entries(mine)) {
      if (typeof v === "string" && v.trim() && !String(theirs[k] || "").trim()) { merged[k] = v.trim(); added++; }
    }
    if (added) await helper("/api/state", { key, value: merged, at: Date.now() });
  }
  await api.storage.local.remove(LEGACY);
}

/* Saved answers: a copy goes to the app whenever they change, and a fresh
 * install (or a new browser) gets them back from it. */
let memTimer = 0;
async function backupMemory() {
  // Not before this browser has what the app kept, or the backup would lose it.
  if (!(await api.storage.local.get("memorySynced")).memorySynced) await getKit(true);
  const all = await api.storage.local.get(null);
  const value = Object.fromEntries(Object.entries(all).filter(([k]) => k.startsWith("mem:") || k.startsWith("use:")));
  await helper("/api/state", { key: "memory", value, at: Date.now() });
  await api.storage.local.set({ memorySynced: true });
}
async function restoreMemory(remote) {
  const { memorySynced } = await api.storage.local.get("memorySynced");
  if (memorySynced) return;
  const saved = remote && remote.value && typeof remote.value === "object" ? remote.value : {};
  const items = Object.fromEntries(Object.entries(saved).filter(([k]) => k.startsWith("mem:") || k.startsWith("use:")));
  const all = await api.storage.local.get(null);
  const fresh = Object.fromEntries(Object.entries(items).filter(([k]) => !(k in all)));
  await api.storage.local.set(Object.assign(fresh, { memorySynced: true }));
}
api.storage.onChanged.addListener((changes, area) => {
  if (area !== "local" || !Object.keys(changes).some((k) => k.startsWith("mem:") || k.startsWith("use:"))) return;
  clearTimeout(memTimer);
  memTimer = setTimeout(() => { backupMemory().catch(() => {}); }, 3000);
});

async function fillTab(tab) {
  if (!tab || tab.id == null) return;
  let res;
  try {
    res = await api.tabs.sendMessage(tab.id, { type: "jr:fill" });
  } catch (e) {
    res = undefined;
  }
  if (res) return;
  if (SUPPORTED.test(tab.url || "")) {
    // A supported site, but no form yet (a job description or sign-in page).
    await api.action.setBadgeBackgroundColor({ tabId: tab.id, color: "#8a5a00" });
    await api.action.setBadgeText({ tabId: tab.id, text: "?" });
    await api.action.setTitle({ tabId: tab.id, title: "No application form on this page yet. Open the application, then try again." });
    setTimeout(() => {
      api.action.setBadgeText({ tabId: tab.id, text: "" }).catch(() => {});
      api.action.setTitle({ tabId: tab.id, title: "Autofill this application" }).catch(() => {});
    }, 4000);
    return;
  }
  api.tabs.create({ url: api.runtime.getURL("src/options/options.html#unsupported") });
}

api.action.onClicked.addListener(fillTab);

api.runtime.onInstalled.addListener(async () => {
  // Saved-answer uses are recorded from this version on; the options page says so.
  const { useLogSince } = await api.storage.local.get("useLogSince");
  if (!useLogSince) await api.storage.local.set({ useLogSince: Date.now() });
  // Reaching the app marks the extension connected in its setup steps.
  getKit(true).catch(() => {});
});
if (api.runtime.onStartup) api.runtime.onStartup.addListener(() => { getKit(true).catch(() => {}); });

if (api.commands && api.commands.onCommand) {
  api.commands.onCommand.addListener(async (cmd) => {
    if (cmd !== "fill-form") return;
    const [tab] = await api.tabs.query({ active: true, currentWindow: true });
    fillTab(tab);
  });
}

const HANDLERS = {
  /* What the form is filled with: the Apply kit, the answers, the master resume. */
  async "jr:kit"(msg) {
    return getKit(!!msg.fresh);
  },
  /* The email and password for a job site's sign-in or create-account page.
     Asked for the page the message came from, never a URL the page names,
     and never kept: the helper only answers for sites that have accounts. */
  async "jr:account"(msg, sender) {
    const url = (sender && (sender.url || (sender.tab && sender.tab.url))) || "";
    return helper("/api/account?url=" + encodeURIComponent(clip(url, 2000)));
  },
  /* The resume and answers the helper prepared for this form's job. */
  async "jr:history"(msg) {
    // Jobs and schools from the master resume, for Work Experience and Education sections.
    return helper("/api/resume/entries?url=" + encodeURIComponent(clip(msg.url, 2000)));
  },
  /* The keywords Onward scores this job by, read from its stored description. */
  async "jr:jobKeywords"(msg) {
    return helper("/api/job/keywords?url=" + encodeURIComponent(clip(msg.url, 2000)));
  },
  async "jr:prepared"(msg, sender) {
    const url = clip(msg.url, 2000);
    let data;
    try {
      data = await helper("/api/prepared?url=" + encodeURIComponent(url));
    } catch (e) {
      return { found: false, error: e.message };
    }
    if (sender.tab && sender.tab.id != null && data.job) await tabJobs.set(sender.tab.id, data.job);
    return Object.assign({ found: true }, data);
  },
  /* The ATS showed its "application received" page. */
  async "jr:nextJob"(msg, sender) {
    // The job after this tab's one: next in the dashboard list being worked through, else the queue.
    const tabId = sender.tab && sender.tab.id;
    const known = tabId != null ? await tabJobs.get(tabId) : null;
    const q = known ? "key=" + encodeURIComponent(clip(known.key, 500)) : "url=" + encodeURIComponent(clip(msg.url, 2000));
    return helper("/api/apply/next?" + q);
  },
  async "jr:applied"(msg, sender) {
    const tabId = sender.tab && sender.tab.id;
    const known = tabId != null ? await tabJobs.get(tabId) : null;
    // Pages without a URL pattern (Ashby, Workday) only count for a tab that showed a known job's form.
    if (!known && !msg.byUrl) return { recorded: false };
    const res = await helper("/api/applied", { key: known ? clip(known.key, 500) : "", url: clip(msg.url, 2000) });
    if (tabId != null) await tabJobs.del(tabId);
    return Object.assign({ recorded: true, company: known ? known.company : "", title: known ? known.title : "" }, res);
  },
  async "jr:draftStart"(msg) {
    const p = msg.payload || {};
    return helper("/api/draft", {
      question: clip(p.question, 2000), context: clip(p.context, 2000), company: clip(p.company, 200),
      title: clip(p.title, 300), url: clip(p.url, 2000), jd: clip(p.jd, 30000),
      max_chars: Math.max(0, Math.min(Number(p.max_chars) || 0, 20000)),
      note: clip(p.note, 500), previous: clip(p.previous, 20000), entries: clip(p.entries, 6000),
    });
  },
  async "jr:answersStart"(msg) {
    const p = msg.payload || {};
    const questions = (Array.isArray(p.questions) ? p.questions : []).slice(0, 60).map((q) => ({
      id: clip(q.id, 20), question: clip(q.question, 1500), kind: clip(q.kind, 20), context: clip(q.context, 800),
      max_chars: Math.max(0, Math.min(Number(q.max_chars) || 0, 20000)),
      options: (Array.isArray(q.options) ? q.options : []).slice(0, 200).map((o) => clip(o, 300)),
    }));
    return helper("/api/answers", {
      questions, company: clip(p.company, 200), title: clip(p.title, 300), url: clip(p.url, 2000), jd: clip(p.jd, 30000),
      entries: clip(p.entries, 6000),
    });
  },
  async "jr:draftStatus"(msg) {
    if (!/^[a-f0-9]{6,32}$/.test(String(msg.id))) throw new Error("Bad draft id");
    return helper("/api/draft/" + msg.id);
  },
  async "jr:helperStatus"() {
    return helper("/api/status");
  },
  /* Auto-apply: whether this tab is the active run's, and the run's mode. */
  async "jr:autoRun"(msg, sender) {
    if (autoTick) await autoTick.catch(() => {});
    const run = await runFor(sender);
    if (!run) return { run: null };
    return { run: { run_id: run.run_id, mode: run.mode, attest: run.attest, accounts: run.accounts, submittedAt: run.submittedAt,
      confirm_wait: AUTO.confirmWait } };
  },
  async "jr:autoProgress"(msg, sender) {
    const run = await runFor(sender);
    if (!run) return { ok: false };
    Object.assign(run, { progress: Date.now(), started_page: true });
    await runs.set(run);
    return { ok: true };
  },
  /* A step's report goes to the app; its reply comes back, held to this run and its mode. */
  async "jr:autoReport"(msg, sender) {
    const run = await runFor(sender);
    if (!run) return { action: "stop", reasons: ["This auto-apply run has ended."] };
    run.steps += 1;
    const body = cleanReport(msg.report || {}, run, sender);
    Object.assign(run, { progress: Date.now(), started_page: true, lastAction: "" });
    await runs.set(run);
    let reply;
    try {
      reply = (await helper("/api/autoapply/report", body)) || {};
    } catch (e) {
      reply = { action: "hold", reasons: ["Couldn't reach Onward: " + e.message] };
    }
    let action = ACTIONS.has(reply.action) ? reply.action : "hold";
    const reasons = (Array.isArray(reply.reasons) ? reply.reasons : []).slice(0, 20).map((x) => clip(x, 500));
    if (!ACTIONS.has(reply.action)) reasons.push("Onward's answer wasn't understood.");
    if (reply.run_id && reply.run_id !== run.run_id) { action = "stop"; reasons.push("Onward answered for another run."); }
    if (action === "next" && body.account && body.account !== "verify" && !run.accounts) {
      action = "hold";
      reasons.push("Onward isn't allowed to sign in or create accounts.");
    }
    const answers = action === "revise" ? (Array.isArray(reply.answers) ? reply.answers : []).slice(0, 60)
      .map((a) => ({ label: clip(a && a.label, 500), value: clip(a && a.value, 20000) })) : undefined;
    if (action === "submit" && (run.mode !== "live" || !body.final)) {
      action = "stop";
      reasons.push(run.mode !== "live" ? "Dry run: stopped before Submit." : "Submit is only pressed on the last step.");
    }
    const now = await runs.get();
    if (!now || now.run_id !== run.run_id) return { action: "stop", reasons: ["This auto-apply run has ended."] };
    Object.assign(now, { progress: Date.now(), lastAction: action, steps: run.steps });
    await runs.set(now);
    const attest = typeof reply.attest === "boolean" ? reply.attest : run.attest;
    return { action, reasons, answers, attest, run_id: run.run_id, mode: run.mode };
  },
  /* Asked just before the page presses Submit: only after a "submit" reply in a live run. */
  async "jr:autoSubmitted"(msg, sender) {
    const run = await runFor(sender);
    if (!run || run.mode !== "live" || run.lastAction !== "submit" || run.submittedAt) return { ok: false };
    Object.assign(run, { submittedAt: Date.now(), progress: Date.now(), lastAction: "" });
    await runs.set(run);
    return { ok: true };
  },
  async "jr:autoResult"(msg, sender) {
    const run = await runFor(sender);
    if (!run) return { ok: false };
    let outcome = OUTCOMES.has(msg.outcome) ? msg.outcome : "error";
    let detail = clip(msg.detail, 2000);
    if ((outcome === "confirmed" || outcome === "unconfirmed" || outcome === "submitted") && !run.submittedAt) {
      detail = `The page reported "${outcome}" without Submit being pressed. ` + detail;
      outcome = "error";
    }
    await finishRun(run, outcome, detail);
    return { ok: true, closed: CLOSE_AFTER.has(outcome) };
  },
  async "jr:openOptions"() {
    await api.runtime.openOptionsPage();
    return { ok: true };
  },
};

api.runtime.onMessage.addListener((msg, sender, respond) => {
  if (sender.id !== api.runtime.id || !msg || !HANDLERS[msg.type]) return false;
  HANDLERS[msg.type](msg, sender).then(respond, (e) => respond({ error: e.message }));
  return true;
});
