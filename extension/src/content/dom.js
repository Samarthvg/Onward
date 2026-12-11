/* DOM helpers for the content scripts: visibility, labels, and setting
 * values in a way React-controlled forms notice. */
(function (root) {
  "use strict";
  const JR = (root.JR = root.JR || {});

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function waitFor(fn, timeout = 2000, every = 50) {
    const end = Date.now() + timeout;
    for (;;) {
      const v = fn();
      if (v) return v;
      if (Date.now() > end) return null;
      await sleep(every);
    }
  }

  function visible(el) {
    if (!el || !el.isConnected) return false;
    if (!el.getClientRects().length) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none";
  }

  /** Visible text of a node, without required markers or screen-reader-only extras. */
  function textOf(node) {
    if (!node) return "";
    const c = node.cloneNode(true);
    c.querySelectorAll("svg, style, script, [aria-hidden='true'], .required, .asterisk, abbr[title='required'], input, select, textarea, button")
      .forEach((n) => n.remove());
    return JR.rules.clean(c.textContent);
  }

  function nativeSetter(el) {
    const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
      : el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    return Object.getOwnPropertyDescriptor(proto, "value").set;
  }

  function fire(el, type, init) {
    el.dispatchEvent(new Event(type, Object.assign({ bubbles: true, cancelable: true }, init)));
  }

  /* React keeps its own copy of an input's value; setting it through the
     native setter and firing input is what makes React (Greenhouse, Ashby,
     Workday) see the change. Workday validates when focus leaves a field, and
     a window without OS focus fires no focus events, so stand in for them. */
  function focusIn(el) {
    let got = false;
    const mark = () => { got = true; };
    el.addEventListener("focus", mark, { once: true });
    try { el.focus({ preventScroll: true }); } catch (e) {}
    el.removeEventListener("focus", mark);
    if (!got) {
      el.dispatchEvent(new FocusEvent("focus", { bubbles: false }));
      el.dispatchEvent(new FocusEvent("focusin", { bubbles: true }));
    }
  }

  function focusOut(el) {
    let left = false;
    const mark = () => { left = true; };
    el.addEventListener("focusout", mark, { once: true });
    if (el.ownerDocument.activeElement === el) el.blur();
    el.removeEventListener("focusout", mark);
    if (!left) {
      el.dispatchEvent(new FocusEvent("blur", { bubbles: false }));
      el.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
    }
  }

  function typeInto(el, v, { blur = true } = {}) {
    focusIn(el);
    nativeSetter(el).call(el, v);
    fire(el, "input");
    fire(el, "change");
    if (blur) focusOut(el);
    return sameValue(el.value, v);
  }

  /* Whether a box holds what was typed. Phone and money boxes reformat as you
     type, "6175550100" showing as "(617) 555-0100" or "115000" as "115,000";
     the same digits count, give or take a country code the box added or dropped. */
  function sameValue(got, want) {
    got = String(got == null ? "" : got);
    want = String(want == null ? "" : want);
    if (got === want) return true;
    const NUMERIC = /^[\d\s()+.,$\-]+$/;
    if (!NUMERIC.test(want) || !NUMERIC.test(got)) return false;
    const a = got.replace(/\D/g, ""), b = want.replace(/\D/g, "");
    if (!a || !b) return false;
    if (a === b) return true;
    const [long, short] = a.length > b.length ? [a, b] : [b, a];
    return short.length >= 7 && long.length - short.length <= 3 && long.endsWith(short);
  }

  /* Workday lays a click filter over its buttons, and only the filter reacts
     to a press. Its label varies ("Sign In" on some sites, "Submit" on
     others), so it's found by where it sits: beside the button, or on top of it. */
  function coverOf(b) {
    const isCover = (el) => !!el && el !== b && el.getAttribute("data-automation-id") === "click_filter" && el.getClientRects().length > 0;
    for (let p = b.parentElement, i = 0; p && i < 2; p = p.parentElement, i++) {
      const c = [...p.querySelectorAll("[data-automation-id='click_filter']")].find((el) => isCover(el) && overlaps(el, b));
      if (c) return c;
    }
    const r = b.getBoundingClientRect();
    const top = b.ownerDocument.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    const c = top && top.closest("[data-automation-id='click_filter']");
    return isCover(c) ? c : null;
  }

  function overlaps(a, b) {
    const x = a.getBoundingClientRect(), y = b.getBoundingClientRect();
    return x.width > 0 && x.height > 0 && x.left < y.right && y.left < x.right && x.top < y.bottom && y.top < x.bottom;
  }

  /** The full sequence a real click produces; some widgets listen to mouseup or pointerdown only. */
  function clickSeq(el) {
    const r = el.getBoundingClientRect();
    const o = { bubbles: true, cancelable: true, composed: true, button: 0, buttons: 1, view: el.ownerDocument.defaultView,
      clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 };
    const P = typeof PointerEvent === "function" ? PointerEvent : MouseEvent;
    el.dispatchEvent(new P("pointerover", o));
    el.dispatchEvent(new MouseEvent("mouseover", o));
    el.dispatchEvent(new P("pointerdown", Object.assign({ pointerType: "mouse", isPrimary: true }, o)));
    el.dispatchEvent(new MouseEvent("mousedown", o));
    el.dispatchEvent(new P("pointerup", Object.assign({ pointerType: "mouse", isPrimary: true }, o, { buttons: 0 })));
    el.dispatchEvent(new MouseEvent("mouseup", Object.assign({}, o, { buttons: 0 })));
    el.dispatchEvent(new MouseEvent("click", Object.assign({}, o, { buttons: 0 })));
  }

  function key(el, k) {
    const codes = { Enter: 13, Escape: 27, ArrowDown: 40, ArrowUp: 38, Tab: 9 };
    const o = { key: k, code: k, keyCode: codes[k] || 0, which: codes[k] || 0, bubbles: true, cancelable: true };
    el.dispatchEvent(new KeyboardEvent("keydown", o));
    el.dispatchEvent(new KeyboardEvent("keyup", o));
  }

  /** Key events for a typed character: some autocompletes search on keyup, not input. */
  function keyChar(el, ch) {
    const o = { key: ch, bubbles: true, cancelable: true };
    for (const t of ["keydown", "keypress", "keyup"]) el.dispatchEvent(new KeyboardEvent(t, o));
  }

  function labelFor(el) {
    const doc = el.ownerDocument;
    const nodes = new Set();
    if (el.id) for (const l of doc.querySelectorAll('label[for="' + CSS.escape(el.id) + '"]')) nodes.add(l);
    const lb = el.getAttribute("aria-labelledby");
    if (lb) for (const id of lb.split(/\s+/)) { const n = doc.getElementById(id); if (n && !n.contains(el)) nodes.add(n); }
    return [...nodes].map(textOf).filter(Boolean).join(" ");
  }

  function wrappingLabel(el) {
    const l = el.closest("label");
    return l ? textOf(l) : "";
  }

  JR.dom = { sleep, waitFor, visible, textOf, typeInto, sameValue, coverOf, clickSeq, key, keyChar, fire, nativeSetter, focusIn, focusOut, labelFor, wrappingLabel };
})(globalThis);
