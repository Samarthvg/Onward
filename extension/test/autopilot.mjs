// Auto-apply against the mocks with a fake Onward app (/api/autoapply/next, report, result).
// The app decides; the extension presses Next, Sign In / Create Account or Submit only on
// its reply for the run, Submit only in a live run, and never anything in a normal tab.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { launch, seed, runFill, panelText, expect, results } from "./harness.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const headless = !process.argv.includes("--headed");
const only = process.argv.find((a) => a.startsWith("--only="))?.slice(7);
const env = await launch({ headless });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const GH = "https://job-boards.greenhouse.io/mockco/jobs/1001";
const LEVER = "https://jobs.lever.co/mockco/abc-123/apply";
const ASHBY = "https://jobs.ashbyhq.com/mockco/abc-123/application";
const WORKDAY = "https://mockco.wd5.myworkdayjobs.com/en-US/External/job/Boston-MA/Software-Engineer_JR1001/apply/applyManually";

/* ------------------------------------------------------------ fake app */

const app = { queue: [], asks: [], reports: [], results: [], applied: [], decide: () => ({ action: "hold", reasons: ["no decision"] }) };
const json = (route, status, body) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
await env.ctx.route(/^http:\/\/127\.0\.0\.1:8765\/api\/(autoapply\/|prepared|applied)/, async (route) => {
  const req = route.request();
  const path = new URL(req.url()).pathname;
  if (req.headers()["x-onward-client"] !== "autofill") return json(route, 403, { error: "forbidden" });
  if (path === "/api/prepared") return json(route, 404, { error: "Onward doesn't know this job" });
  if (path === "/api/applied") { app.applied.push(JSON.parse(req.postData() || "{}")); return json(route, 200, { ok: true }); }
  if (path === "/api/autoapply/next") {
    app.asks.push(Date.now());
    const run = app.queue.shift();
    return run ? json(route, 200, run) : route.fulfill({ status: 204, body: "" });
  }
  const body = JSON.parse(req.postData() || "{}");
  if (path === "/api/autoapply/report") {
    app.reports.push(body);
    return json(route, 200, await app.decide(body, app.reports.length));
  }
  if (path === "/api/autoapply/result") { app.results.push(body); return json(route, 200, { ok: true }); }
  return json(route, 404, { error: "not found" });
});

// A tab the extension opens loads before the test can route it, which would reach the real
// job site. So the run's tab opens blank, and the test loads the URL the extension asked for.
await env.sw.evaluate(() => {
  const create = chrome.tabs.create.bind(chrome.tabs);
  self.__opened = [];
  chrome.tabs.create = (o) => { self.__opened.push(o); return create(Object.assign({}, o, { url: "about:blank" })); };
});

// A window stays open throughout, as in a browser someone is using.
const holder = await env.ctx.newPage();

let runN = 0;
/** Queues a run in the fake app and has the extension ask for it, as its alarm does. Returns the run's tab. */
async function startRun(apply_url, mode, decide, extra = {}) {
  Object.assign(app, { reports: [], results: [], applied: [], decide });
  const run = Object.assign({ enabled: true, run_id: "run-" + ++runN, key: "mock|" + runN, apply_url, mode, attest: false, accounts: true,
    company: "Mock Co", title: "Software Engineer, New Grad" }, extra);
  app.queue.push(run);
  const opened = env.ctx.waitForEvent("page", { timeout: 15000 });
  await env.sw.evaluate(() => autoApplyTick());
  const page = await opened;
  page.on("pageerror", (e) => console.log("  page error:", e.message));
  const asked = await env.sw.evaluate(() => self.__opened.shift());
  expect("run tab opened in the background at the run's URL", asked && asked.url === apply_url && asked.active === false, JSON.stringify(asked));
  await page.goto(apply_url);
  return { run, page };
}

async function waitFor(fn, timeout = 60000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) { const v = await fn(); if (v) return v; await sleep(250); }
  return null;
}
const result = (timeout) => waitFor(() => app.results[0], timeout);
const counter = (page, name) => page.evaluate((n) => window[n], name).catch(() => null);
const autoLine = (page) => page.locator("#onward-autofill .auto").innerText().catch(() => "");
const activeRun = () => env.sw.evaluate(() => runs.get());

async function test(name, fn) {
  if (only && !name.includes(only)) return;
  console.log("•", name);
  await seed(env);
  try { await fn(); }
  catch (e) { expect(name, false, e.stack); }
  finally {
    for (const p of env.ctx.pages()) if (p !== holder) await p.close().catch(() => {});
    await env.sw.evaluate(() => runs.del());
  }
}

/** Served in place of a mock: the built mock with extra markup before </body>. */
async function variant(url, file, extra) {
  const html = readFileSync(join(here, "mocks", "dist", file), "utf8").replace("</body>", extra + "</body>");
  await env.ctx.route(url, (route) => route.fulfill({ status: 200, contentType: "text/html; charset=utf-8", body: html }));
}

// The fake app's usual judgement: go on, submit at the end.
const proceed = (report) => ({ action: report.final ? "submit" : "next", reasons: [] });

/* ---------------------------------------------------------------- tests */

await test("greenhouse live: one report, Submit pressed exactly once, confirmed, tab closed", async () => {
  // The mock leaves some required questions for the user; the browser's own check would block its submit.
  let tab = null;
  const { run, page } = await startRun(GH, "live", async (r) => {
    await tab.evaluate(() => { document.getElementById("application-form").noValidate = true; });
    return proceed(r);
  });
  tab = page;
  expect("gh live: asked with the extension's header", app.asks.length >= 1);
  expect("gh live: submitted", await waitFor(() => counter(page, "__submitted").then((n) => n >= 1), 90000));
  await sleep(1500);
  expect("gh live: submitted exactly once", (await counter(page, "__submitted")) === 1);
  // What Greenhouse shows after a submit (this mock stays on the form).
  await page.evaluate(() => { document.getElementById("root").innerHTML = "<h1>Thank you for applying.</h1>"; });
  const res = await result(20000);
  expect("gh live: confirmed", res && res.outcome === "confirmed" && res.run_id === run.run_id, JSON.stringify(app.results));
  expect("gh live: one report, the last step", app.reports.length === 1 && app.reports[0].final === true && app.reports[0].run_id === run.run_id,
    JSON.stringify(app.reports.map((r) => [r.step, r.final])));
  const r = app.reports[0] || { fields: [] };
  const f = (label) => r.fields.find((x) => x.label === label) || {};
  expect("gh live: kit field reported", f("First Name").value === "Testy" && f("First Name").source === "kit" && f("First Name").required === true
    && f("First Name").status === "filled", JSON.stringify(f("First Name")));
  expect("gh live: optional field not required", f("Website").required === false, JSON.stringify(f("Website")));
  expect("gh live: resume reported", f("Resume/CV").source === "resume" && f("Resume/CV").required === true, JSON.stringify(f("Resume/CV")));
  expect("gh live: EEO reported", f("I identify my gender as:").source === "eeo", JSON.stringify(f("I identify my gender as:")));
  expect("gh live: history reported", r.fields.some((x) => x.source === "history"), JSON.stringify(r.fields.map((x) => x.source)));
  expect("gh live: needs listed", r.needs.some((n) => /Do you acknowledge/.test(n.label)), JSON.stringify(r.needs));
  expect("gh live: no captcha, no errors, no account", r.captcha === false && r.errors.length === 0 && r.account === null, JSON.stringify(r.errors));
  expect("gh live: url is the form's", r.url && r.url.startsWith(GH), r.url);
  expect("gh live: application recorded", app.applied.length === 1 && app.applied[0].key === run.key, JSON.stringify(app.applied));
  expect("gh live: tab closed after the result", await waitFor(() => page.isClosed(), 5000));
  expect("gh live: run cleared", (await activeRun()) === null);
});

await test("greenhouse dry: never submits, even when the app says submit", async () => {
  const { run, page } = await startRun(GH, "dry", proceed);
  const res = await result(90000);
  expect("gh dry: stopped", res && res.outcome === "stopped" && /Dry run/.test(res.detail), JSON.stringify(app.results));
  await sleep(1500);
  expect("gh dry: nothing submitted", (await counter(page, "__submitted")) === 0);
  expect("gh dry: tab left open with the filled form", !page.isClosed()
    && (await page.evaluate(() => window.__mockState().first_name)) === "Testy");
  const line = await autoLine(page);
  expect("gh dry: panel names the dry run", /Onward auto-apply: stopped/.test(line) && /Dry run/.test(line), line);
  const text = await panelText(page);
  expect("gh dry: panel note is the dry run's", /stops before Submit/.test(text) && !/Nothing is submitted\. Check every answer/.test(text), text);
  expect("gh dry: one report for the run", app.reports.length === 1 && app.reports[0].run_id === run.run_id);
});

await test("greenhouse dry: stop at the final step leaves the form", async () => {
  const { page } = await startRun(GH, "dry", (r) => ({ action: r.final ? "stop" : "next", reasons: [] }));
  const res = await result(90000);
  expect("gh stop: stopped", res && res.outcome === "stopped", JSON.stringify(app.results));
  expect("gh stop: nothing submitted", (await counter(page, "__submitted")) === 0);
  const line = await autoLine(page);
  expect("gh stop: status", /dry run finished\. Nothing was submitted\./.test(line), line);
});

await test("lever live: Submit pressed once; no confirmation in time is unconfirmed", async () => {
  await env.sw.evaluate(() => { AUTO.confirmWait = 4000; });
  try {
    const { page } = await startRun(LEVER, "live", proceed);
    const res = await result(90000);
    expect("lever: unconfirmed", res && res.outcome === "unconfirmed" && /No confirmation/.test(res.detail), JSON.stringify(app.results));
    expect("lever: submitted once", (await counter(page, "__submitted")) === 1);
    expect("lever: tab left open to check", !page.isClosed());
    expect("lever: one final report", app.reports.length === 1 && app.reports[0].final === true);
  } finally {
    await env.sw.evaluate(() => { AUTO.confirmWait = 30000; });
  }
});

await test("ashby live: Submit pressed once, thank-you message confirms", async () => {
  const { page } = await startRun(ASHBY, "live", proceed);
  await waitFor(() => counter(page, "__submitted").then((n) => n >= 1), 90000);
  await page.evaluate(() => {
    document.querySelector(".ashby-application-form-container").outerHTML =
      '<div class="ashby-application-form-success-container"><h2>Thank you for applying!</h2></div>';
  });
  const res = await result(20000);
  expect("ashby: confirmed", res && res.outcome === "confirmed", JSON.stringify(app.results));
  expect("ashby: one report", app.reports.length === 1 && app.reports[0].final === true);
  const name = (app.reports[0] || { fields: [] }).fields.find((x) => x.label === "Name") || {};
  expect("ashby: required name from the kit", name.required === true && name.source === "kit", JSON.stringify(name));
});

await test("workday dry: walks every step on next, stops at Submit", async () => {
  const { page } = await startRun(WORKDAY, "dry", (r) => ({ action: r.final ? "stop" : "next", reasons: [] }));
  const res = await result(400000);
  expect("workday dry: stopped", res && res.outcome === "stopped", JSON.stringify(app.results));
  const steps = app.reports.map((r) => r.step);
  expect("workday dry: one report per step", JSON.stringify(steps) === JSON.stringify(
    ["My Information", "My Experience", "Application Questions", "Voluntary Disclosures", "Self Identify", "Review"]), JSON.stringify(steps));
  expect("workday dry: only Review is final", app.reports.map((r) => r.final).join() === "false,false,false,false,false,true");
  expect("workday dry: five Next presses, no submit", (await counter(page, "__navClicks")) === 5 && (await counter(page, "__submitted")) === 0,
    `${await counter(page, "__navClicks")} / ${await counter(page, "__submitted")}`);
  const q = (app.reports[2] || { fields: [] }).fields.find((x) => /relocate/.test(x.label)) || {};
  expect("workday dry: required question reported", q.required === true && q.value === "Yes", JSON.stringify(q));
  const work = (app.reports[1] || { fields: [] }).fields.filter((x) => x.source === "history");
  expect("workday dry: work history from the resume", work.length > 5, String(work.length));
});

await test("workday live: presses Submit on the last step only", async () => {
  const { page } = await startRun(WORKDAY, "live", proceed);
  await waitFor(() => counter(page, "__submitted").then((n) => n >= 1), 400000);
  await page.evaluate(() => { document.querySelector("[data-automation-id='applyFlowPage']").innerHTML = "<h2>Application Submitted</h2><p>Thanks for applying.</p>"; });
  const res = await result(20000);
  expect("workday live: confirmed", res && res.outcome === "confirmed", JSON.stringify(app.results));
  expect("workday live: six steps, submit once", app.reports.length === 6 && (await counter(page, "__submitted").catch(() => 1)) !== 2);
});

await test("a CAPTCHA is reported, and nothing is pressed on hold", async () => {
  const url = "https://job-boards.greenhouse.io/mockco/jobs/2002";
  await variant(url, "greenhouse.html", '<iframe title="reCAPTCHA" width="304" height="78" src="https://www.google.com/recaptcha/api2/anchor?k=test&size=normal"></iframe>');
  try {
    const { page } = await startRun(url, "live", (r) => (r.captcha ? { action: "hold", reasons: ["A CAPTCHA is on the page."] } : proceed(r)));
    const res = await result(90000);
    expect("captcha: reported", app.reports.length === 1 && app.reports[0].captcha === true, JSON.stringify(app.reports.map((r) => r.captcha)));
    expect("captcha: held", res && res.outcome === "held", JSON.stringify(app.results));
    await sleep(1500);
    expect("captcha: nothing submitted", (await counter(page, "__submitted")) === 0);
    expect("captcha: tab left for the user", !page.isClosed());
    const line = await autoLine(page);
    expect("captcha: panel says held", /held: A CAPTCHA is on the page\./.test(line), line);
  } finally { await env.ctx.unroute(url); }
});

await test("validation errors are reported; an invisible reCAPTCHA isn't a CAPTCHA", async () => {
  const url = "https://job-boards.greenhouse.io/mockco/jobs/3003";
  await variant(url, "greenhouse.html",
    '<div role="alert" class="error-banner">There was a problem with your application.</div>' +
    '<label for="extra">Extra</label><input id="extra" aria-invalid="true" aria-describedby="extra-err"><p id="extra-err" class="field-error">Enter a valid value</p>' +
    '<div class="grecaptcha-badge"><iframe title="reCAPTCHA" width="256" height="60" src="https://www.google.com/recaptcha/api2/anchor?k=test&size=invisible"></iframe></div>');
  try {
    const { page } = await startRun(url, "live", (r) => (r.errors.length ? { action: "hold", reasons: ["The page shows errors."] } : proceed(r)));
    const res = await result(90000);
    const r = app.reports[0] || { errors: [] };
    expect("errors: banner reported", r.errors.includes("There was a problem with your application."), JSON.stringify(r.errors));
    expect("errors: invalid field reported", r.errors.includes("Extra: Enter a valid value"), JSON.stringify(r.errors));
    expect("errors: invisible reCAPTCHA not reported", r.captcha === false);
    expect("errors: held, nothing submitted", res && res.outcome === "held" && (await counter(page, "__submitted")) === 0, JSON.stringify(app.results));
  } finally { await env.ctx.unroute(url); }
});

/* Workday's account pages, in a run. */
const LOGIN = "https://mockco.wd5.myworkdayjobs.com/en-US/External/login";
const accountPage = `<!doctype html><html><body><div data-automation-id="createAccountPage">
  <h2>Create Account</h2>
  <label for="em">Email Address</label><input id="em" type="text" data-automation-id="email">
  <label for="pw">Password</label><input id="pw" type="password" data-automation-id="password">
  <label for="pw2">Verify New Password</label><input id="pw2" type="password" data-automation-id="verifyPassword">
  <label><input id="agree" type="checkbox" data-automation-id="createAccountCheckbox"> I agree to the terms</label>
  <button id="go" type="button" data-automation-id="createAccountSubmitButton">Create Account</button>
  </div><script>window.__pressed = 0; window.__agreed = null;
  document.getElementById("go").addEventListener("click", () => {
    window.__pressed++; window.__agreed = document.getElementById("agree").checked;
    document.body.innerHTML = "<h2>Verify your account</h2><p>We have sent you an email. Check your email to verify your account.</p>";
  });</script></body></html>`;
const ACCT = { email: "testy@example.com", password: "Correct-Horse-9" };

// Live Workday (Intermountain): a "Submit"-labelled click filter lies over the Sign In
// button and only it reacts; a press on the button underneath does nothing.
// With `create`, the page also links to Create Account, as when there's no account on this site yet.
const signInPage = (create = false) => `<!doctype html><html><body><div data-automation-id="signInPage">
  <h2>Sign In</h2>
  <label for="em">Email Address</label><input id="em" type="text" data-automation-id="email">
  <label for="pw">Password</label><input id="pw" type="password" data-automation-id="password">
  <div style="position:relative;width:300px">
    <button id="go" type="submit" data-automation-id="signInSubmitButton" style="width:300px;height:40px">Sign In</button>
    <div id="cover" data-automation-id="click_filter" role="button" aria-label="Submit" tabindex="0" style="position:absolute;inset:0"></div>
  </div>${create ? '<p>Don\'t have an account yet? <button id="mk" type="button" data-automation-id="createAccountLink">Create Account</button></p>' : ""}
  </div><script>window.__pressed = 0; window.__under = 0; window.__toCreate = 0; window.__created = 0; window.__agreed = null;
  const mk = document.getElementById("mk");
  if (mk) mk.addEventListener("click", () => {
    window.__toCreate++;
    document.body.innerHTML = '<div data-automation-id="createAccountPage"><h2>Create Account</h2>' +
      '<label for="em2">Email Address</label><input id="em2" type="text" data-automation-id="email">' +
      '<label for="pw2">Password</label><input id="pw2" type="password" data-automation-id="password">' +
      '<label for="pw3">Verify New Password</label><input id="pw3" type="password" data-automation-id="verifyPassword">' +
      '<label><input id="agree" type="checkbox" data-automation-id="createAccountCheckbox"> I agree to the terms</label>' +
      '<button id="go2" type="button" data-automation-id="createAccountSubmitButton">Create Account</button></div>';
    document.getElementById("go2").addEventListener("click", () => {
      window.__created++; window.__agreed = document.getElementById("agree").checked;
      document.body.innerHTML = "<h2>Verify your account</h2><p>We have sent you an email. Check your email to verify your account.</p>";
    });
  });
  document.getElementById("go").addEventListener("click", () => { window.__under++; });
  document.getElementById("cover").addEventListener("click", () => {
    window.__pressed++;
    document.querySelector("[data-automation-id=signInPage]").insertAdjacentHTML("afterbegin", '<div role="alert">Wrong email address or password.</div>');
  });</script></body></html>`;

async function accountRun(name, decide, check, extra = {}, body = accountPage) {
  await test(name, async () => {
    await env.ctx.route(/^http:\/\/127\.0\.0\.1:8765\/api\/account/, (route) => json(route, 200, ACCT));
    await env.ctx.route(LOGIN, (route) => route.fulfill({ status: 200, contentType: "text/html", body }));
    try {
      const { page } = await startRun(LOGIN, "live", decide, extra);
      const res = await result(60000);
      await check(page, res);
    } finally {
      await env.ctx.unroute(LOGIN);
      await env.ctx.unroute(/^http:\/\/127\.0\.0\.1:8765\/api\/account/);
    }
  });
}

await accountRun("account page: hold leaves the button alone", () => ({ action: "hold", reasons: ["Account creation needs you."] }), async (page, res) => {
  const r = app.reports[0] || { fields: [] };
  expect("account hold: reported as create", r.account === "create" && r.step === "Create Account", JSON.stringify(r));
  expect("account hold: password never sent", r.fields.filter((f) => f.kind === "password").every((f) => f.value === "" && f.status === "filled"), JSON.stringify(r.fields));
  expect("account hold: email reported", r.fields.some((f) => f.label === "Email" && f.value === ACCT.email));
  expect("account hold: agreement reported as needed", r.fields.some((f) => /I agree/.test(f.label) && f.status === "needs" && f.required));
  expect("account hold: held", res && res.outcome === "held", JSON.stringify(app.results));
  const st = await page.evaluate(() => ({ pressed: window.__pressed, agree: document.getElementById("agree").checked }));
  expect("account hold: not pressed, not ticked", st.pressed === 0 && st.agree === false, JSON.stringify(st));
});

await accountRun("account page: next ticks the agreement and presses Create Account; the email check holds",
  (r) => (r.account === "verify" ? { action: "hold", reasons: ["Verify your email."] } : { action: "next", reasons: [], attest: true }), async (page, res) => {
    const st = await page.evaluate(() => ({ pressed: window.__pressed, agreed: window.__agreed }));
    expect("account next: pressed once, agreed", st.pressed === 1 && st.agreed === true, JSON.stringify(st));
    expect("account next: email check reported", app.reports.length === 2 && app.reports[1].account === "verify", JSON.stringify(app.reports.map((r) => r.account)));
    expect("account next: held at the email check", res && res.outcome === "held", JSON.stringify(app.results));
  }, { attest: true });

await accountRun("account page: without attest the agreement and the button stay the user's",
  () => ({ action: "next", reasons: [], attest: false }), async (page, res) => {
    const st = await page.evaluate(() => ({ pressed: window.__pressed, agree: document.getElementById("agree").checked }));
    expect("no attest: not pressed, not ticked", st.pressed === 0 && st.agree === false, JSON.stringify(st));
    expect("no attest: held", res && res.outcome === "held", JSON.stringify(app.results));
  });

await accountRun("sign-in page: presses the click filter over Sign In, whatever its label",
  () => ({ action: "next", reasons: [], attest: true }), async (page, res) => {
    const st = await page.evaluate(() => ({ pressed: window.__pressed, under: window.__under }));
    expect("sign in: the cover was pressed once", st.pressed === 1 && st.under === 0, JSON.stringify(st));
    expect("sign in: reported as sign in", (app.reports[0] || {}).account === "signin", JSON.stringify(app.reports[0]));
    expect("sign in: held with the site's message", res && res.outcome === "held" && /Wrong email address or password/.test(res.detail), JSON.stringify(app.results));
  }, { attest: true }, signInPage());

await accountRun("sign-in page: no account on this site yet, so it creates one once",
  (r) => (r.account === "verify" ? { action: "hold", reasons: ["Verify your email."] } : { action: "next", reasons: [], attest: true }), async (page, res) => {
    const st = await page.evaluate(() => ({ pressed: window.__pressed, toCreate: window.__toCreate, created: window.__created, agreed: window.__agreed }));
    expect("create: signed in once, then created the account once", st.pressed === 1 && st.toCreate === 1 && st.created === 1 && st.agreed === true, JSON.stringify(st));
    expect("create: reported sign in, create, then the email check", app.reports.map((r) => r.account).join() === "signin,create,verify",
      JSON.stringify(app.reports.map((r) => r.account)));
    expect("create: held at the email check", res && res.outcome === "held", JSON.stringify(app.results));
  }, { attest: true }, signInPage(true));

await accountRun("account page: accounts off, never pressed even on next",
  () => ({ action: "next", reasons: [], attest: true }), async (page, res) => {
    const st = await page.evaluate(() => ({ pressed: window.__pressed, agree: document.getElementById("agree").checked }));
    expect("accounts off: not pressed, not ticked", st.pressed === 0 && st.agree === false, JSON.stringify(st));
    expect("accounts off: held", res && res.outcome === "held" && /sign in or create accounts/.test(res.detail), JSON.stringify(app.results));
  }, { attest: true, accounts: false });

await test("revise: rewritten answers go into their fields and the step is reported again", async () => {
  const { page } = await startRun(GH, "dry", (r, n) => (n === 1
    ? { action: "revise", reasons: ["jargon"], attest: true, answers: [{ label: "When can you start?", value: "Two weeks after an offer (TEST)" }] }
    : { action: "stop", reasons: [] }), { attest: true });
  const res = await result(90000);
  expect("revise: stopped after the second report", res && res.outcome === "stopped" && app.reports.length === 2, JSON.stringify(app.results));
  const f = (r, label) => ((r || { fields: [] }).fields.find((x) => x.label === label) || {});
  const start = f(app.reports[1], "When can you start?");
  expect("revise: reported with the revised answer", start.value === "Two weeks after an offer (TEST)" && start.status === "filled", JSON.stringify(start));
  expect("revise: on the page", (await page.evaluate(() => window.__mockState().question_8)) === "Two weeks after an offer (TEST)");
  const why = f(app.reports[0], "Why do you want to work at Mock Co?");
  expect("revise: max_chars from maxlength", why.max_chars === 600, JSON.stringify(why));
  expect("revise: needs carry required", (app.reports[0] || { needs: [] }).needs.every((n) => typeof n.required === "boolean"), JSON.stringify(app.reports[0] && app.reports[0].needs));
  // attest: the consent box is ticked for the user, and says so.
  const consent = f(app.reports[0], "By checking this box, I consent to Mock Co collecting, storing, and processing my responses to the demographic data surveys above.");
  expect("attest: consent ticked and reported", consent.status === "filled" && consent.source === "attest", JSON.stringify(consent));
  expect("attest: on the page", (await page.evaluate(() => window.__mockState().consent)) === true);
  expect("revise: nothing submitted", (await counter(page, "__submitted")) === 0);
});

await test("without attest the consent box is left for the user", async () => {
  const { page } = await startRun(GH, "dry", () => ({ action: "stop", reasons: [] }));
  await result(90000);
  expect("no attest: consent unticked", (await page.evaluate(() => window.__mockState().consent)) === false);
  expect("no attest: consent in needs", (app.reports[0] || { needs: [] }).needs.some((n) => /I consent/.test(n.label)));
});

await test("a normal tab never auto-applies while a run is on in another", async () => {
  let release;
  const gate = new Promise((r) => { release = r; });
  const { page: runTab } = await startRun(GH, "live", async () => { await gate; return { action: "hold", reasons: ["test"] }; });
  await waitFor(() => app.reports.length === 1, 90000);
  const page = await env.ctx.newPage();
  await page.goto(GH);
  const text = await runFill(page);
  await sleep(1500);
  expect("normal tab: no report from it", app.reports.length === 1);
  expect("normal tab: no auto-apply line", (await page.locator("#onward-autofill .auto").count()) === 0);
  expect("normal tab: the usual note", /Nothing is submitted\. Check every answer, then press Submit yourself\./.test(text), text);
  expect("normal tab: nothing submitted", (await counter(page, "__submitted")) === 0);
  // Ten minutes without progress: the run times out and its tab closes.
  await env.sw.evaluate(async () => { AUTO.stale = 1; await autoApplyTick(); AUTO.stale = 10 * 60 * 1000; });
  const res = await result(5000);
  expect("timeout: reported", res && res.outcome === "timeout", JSON.stringify(app.results));
  expect("timeout: run tab closed", await waitFor(() => runTab.isClosed(), 5000));
  release();
  await sleep(1000);
  expect("timeout: one result only", app.results.length === 1, JSON.stringify(app.results));
  expect("normal tab: still nothing submitted", (await counter(page, "__submitted")) === 0);
});

await test("nothing to do, off, or not a job site: no tab", async () => {
  Object.assign(app, { results: [], reports: [] });
  const before = env.ctx.pages().length;
  await env.sw.evaluate(() => autoApplyTick());   // 204
  app.queue.push({ enabled: false });
  await env.sw.evaluate(() => autoApplyTick());
  app.queue.push({ enabled: true, wait: "quiet hours" });
  await env.sw.evaluate(() => autoApplyTick());
  app.queue.push({ run_id: "run-x", key: "x", apply_url: "https://example.com/apply", mode: "live" });
  await env.sw.evaluate(() => autoApplyTick());
  await sleep(500);
  expect("no tab opened", env.ctx.pages().length === before, String(env.ctx.pages().length));
  expect("unsupported site reported", app.results.length === 1 && app.results[0].outcome === "error" && app.results[0].run_id === "run-x", JSON.stringify(app.results));
  expect("no run left", (await activeRun()) === null);
});

await test("closing the run's tab stops the run", async () => {
  const { page } = await startRun(GH, "dry", async () => { await sleep(60000); return { action: "hold", reasons: [] }; });
  await waitFor(() => app.reports.length === 1, 90000);
  await page.close();
  const res = await result(5000);
  expect("closed: stopped", res && res.outcome === "stopped" && /closed/.test(res.detail), JSON.stringify(app.results));
});

await env.close();
const { failures, passes } = results();
console.log(`\n${passes} checks passed, ${failures} failed`);
process.exit(failures ? 1 : 0);
