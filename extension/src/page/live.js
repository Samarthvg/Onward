/* Runs in the page's own world and only reads: tells the extension whether
 * the page's scripts have taken over its form yet. A server-rendered React
 * page (Greenhouse) shows its form before its scripts attach to it, and in a
 * background tab that can take a while. A form filled before then keeps
 * none of what was typed, and its dropdowns don't open. */
(function () {
  "use strict";
  // Set by Remix, React Router and Next.js on pages they render on the server.
  const serverRendered = () => !!(window.__remixContext || window.__reactRouterContext || window.__NEXT_DATA__);

  function attached(el) {
    return Object.keys(el).some((k) => k.startsWith("__reactFiber$") || k.startsWith("__reactProps$"));
  }

  function live() {
    const controls = [...document.querySelectorAll("input:not([type='hidden']), select, textarea")].slice(0, 40);
    if (controls.some(attached)) return true;
    return !serverRendered();
  }

  window.addEventListener("message", (e) => {
    if (e.source !== window || !e.data || e.data.onwardAsk !== "live") return;
    window.postMessage({ onwardLive: live() }, location.origin);
  });
})();
