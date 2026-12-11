/* Job sites' sign-in and create-account pages (Workday has one per
 * company): fills the email and the password saved in Onward's Apply kit.
 * It never presses Sign In or Create Account and never ticks an agreement,
 * except in an auto-apply run whose reply from the app says to, and it
 * leaves a CAPTCHA or an email check to the user.
 */
(function (root) {
  "use strict";
  const JR = root.JR = root.JR || {};
  const { typeInto } = JR.dom;

  const shown = (el) => !el.disabled && !el.readOnly && el.getClientRects().length > 0;

  /** The page's account form: its email box and password boxes (two when
   *  creating an account: the password and its confirmation), or null. */
  function find(doc) {
    const pw = [...doc.querySelectorAll("input[type='password']")].filter(shown);
    if (!pw.length || pw.length > 2) return null;
    // The email box in the same form, or the nearest wrapper holding both.
    let scope = pw[0].form || pw[0].parentElement;
    while (scope && scope !== doc.body && !emailIn(scope)) scope = scope.parentElement;
    const email = scope ? emailIn(scope) : null;
    if (!email) return null;
    return { email, password: pw[0], verify: pw[1] || null, kind: pw.length === 2 ? "create" : "signin" };
  }

  function emailIn(scope) {
    return [...scope.querySelectorAll("input[type='email'], input[type='text'], input:not([type])")].filter(shown)
      .find((i) => i.type === "email" || /e-?mail|user ?name/i.test([i.name, i.id, i.autocomplete,
        i.getAttribute("data-automation-id"), i.getAttribute("aria-label")].join(" "))) || null;
  }

  /** Types what's missing; boxes the user already typed in stay as they are.
   *  Returns which boxes were filled. */
  function fill(form, acct) {
    const done = [];
    const put = (el, v, what) => { if (el && !el.value && typeInto(el, v)) done.push(what); };
    put(form.email, acct.email, "email");
    put(form.password, acct.password, "password");
    put(form.verify, acct.password, "verify");
    return done;
  }

  /* ------------------------------------------------------- auto-apply
   * Only auto-apply uses these, in a tab Onward opened for a run, and only
   * when the app's reply for that run is "next". Elsewhere the agreement and
   * the button stay the user's. */

  const visibleEl = (el) => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";

  /** The form's wrapper: the nearest one holding the email and every password box. */
  function scopeOf(form) {
    let s = form.password.form || form.password.parentElement;
    while (s && s.parentElement && !(s.contains(form.email) && (!form.verify || s.contains(form.verify)))) s = s.parentElement;
    // Workday's page wrapper, when there is one, also holds the agreement and the button.
    const page = form.password.closest("[data-automation-id='createAccountPage'], [data-automation-id='signInPage'], [data-automation-id*='signIn'], [data-automation-id*='createAccount']");
    return page && page.contains(s) ? page : s;
  }

  /** The agreement checkbox on a create-account page ("I agree to the terms"), or null. */
  function agreement(form) {
    const scope = scopeOf(form);
    if (!scope) return null;
    return [...scope.querySelectorAll("input[type='checkbox']")].filter((c) => !c.disabled && (visibleEl(c) || visibleEl(c.closest("label"))))
      .find((c) => /createAccountCheckbox|agree|terms|consent|privacy/i.test([c.getAttribute("data-automation-id"), c.id, c.name,
        c.getAttribute("aria-label"), c.closest("label") ? c.closest("label").textContent : "",
        c.labels && c.labels[0] ? c.labels[0].textContent : ""].join(" "))) || null;
  }

  /** The Sign In or Create Account button. Workday lays a clickable cover over its button; that cover takes the click. */
  function button(form) {
    const scope = scopeOf(form);
    if (!scope) return null;
    const want = form.kind === "create" ? /^create account$/i : /^sign in$/i;
    const aid = form.kind === "create" ? "createAccountSubmitButton" : "signInSubmitButton";
    const name = (b) => (b.getAttribute("aria-label") || b.textContent || "").trim();
    const all = [...scope.querySelectorAll("button, [role='button'], input[type='submit']")].filter((b) => visibleEl(b) && !b.disabled);
    const named = all.find((b) => b.getAttribute("data-automation-id") === "click_filter" && want.test(name(b)));
    if (named) return named;
    const target = all.find((b) => b.getAttribute("data-automation-id") === aid)
      || all.find((b) => b.getAttribute("data-automation-id") !== "click_filter" && want.test(b.tagName === "INPUT" ? b.value.trim() : name(b))) || null;
    return target ? JR.dom.coverOf(target) || target : null;
  }


  /** The site said the email or password is wrong: usually no account on this site yet. */
  const WRONG_LOGIN = /wrong (e-?mail|email address|password|user ?name)|incorrect (e-?mail|password|user ?name)|invalid (e-?mail|password|user ?name|credentials|login)|(account|user) (does not|doesn't) exist|no account (was )?found/i;

  /** On a sign-in page that refused the details, the way to Create Account instead, or null. */
  function createLink(doc, errors) {
    if (!errors.some((e) => WRONG_LOGIN.test(e))) return null;
    const all = [...doc.querySelectorAll("button, [role='button'], a")].filter((b) => visibleEl(b) && !b.disabled && !b.closest("#onward-autofill"));
    return all.find((b) => b.getAttribute("data-automation-id") === "createAccountLink")
      || all.find((b) => /^create (an )?account$/i.test((b.getAttribute("aria-label") || b.textContent || "").trim())
        && b.getAttribute("data-automation-id") !== "createAccountSubmitButton") || null;
  }

  /** "Sign in with email" on a page that offers Google and Apple first, or null. */
  function emailChoice(doc) {
    if ([...doc.querySelectorAll("input[type='password']")].some(shown)) return null;
    const all = [...doc.querySelectorAll("button, [role='button'], a")].filter((b) => visibleEl(b) && !b.disabled && !b.closest("#onward-autofill"));
    return all.find((b) => /^(SignInWithEmailButton|signInWithEmailButton)$/.test(b.getAttribute("data-automation-id") || ""))
      || all.find((b) => /^(sign in|continue|log in) with (e-?mail|email and password)$/i.test((b.getAttribute("aria-label") || b.textContent || "").trim()))
      || null;
  }

  /** A page asking the user to confirm their email before going on. */
  function verifyPage(doc) {
    if ([...doc.querySelectorAll("input[type='password']")].some(shown)) return false;
    const VERIFY = /verify your (email|account|e-mail)|verification (email|e-mail|link|code)|(we've|we have) sent (you )?an? (email|e-mail|verification)|check your (email|e-mail|inbox)|confirm your (email|e-mail) address/i;
    for (const n of doc.querySelectorAll("h1, h2, h3, h4, p, [role='alert'], [role='status'], [role='dialog'], [data-automation-id]")) {
      if (n.closest("#onward-autofill") || !visibleEl(n)) continue;
      const t = (n.textContent || "").trim();
      if (t && t.length <= 400 && VERIFY.test(t)) return true;
    }
    return false;
  }

  JR.account = { find, fill, agreement, button, verifyPage, emailChoice, createLink };
})(globalThis);
