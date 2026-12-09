// Picks a posting that is open today for each live check (fixtures/live-boards.json), from the
// job boards' public APIs, so the live checks don't break when a posting closes.
// firefox_mocks.py does the same in Python.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const ENGINEERING = /engineer|developer/i;

const BOARDS = {
  greenhouse: {
    api: (b) => `https://boards-api.greenhouse.io/v1/boards/${b}/jobs`,
    jobs: (d) => (d.jobs || []).map((j) => ({ id: String(j.id), title: j.title || "" })),
    url: (b, id) => `https://job-boards.greenhouse.io/${b}/jobs/${id}`,
  },
  lever: {
    api: (b) => `https://api.lever.co/v0/postings/${b}?mode=json`,
    jobs: (d) => (Array.isArray(d) ? d : []).map((j) => ({ id: j.id, title: j.text || "" })),
    url: (b, id) => `https://jobs.lever.co/${b}/${id}/apply`,
  },
  ashby: {
    api: (b) => `https://api.ashbyhq.com/posting-api/job-board/${b}`,
    jobs: (d) => (d.jobs || []).filter((j) => j.isListed !== false).map((j) => ({ id: j.id, title: j.title || "" })),
    url: (b, id) => `https://jobs.ashbyhq.com/${b}/${id}/application`,
  },
};
BOARDS["greenhouse-embed"] = Object.assign({}, BOARDS.greenhouse, {
  url: (b, id) => `https://job-boards.greenhouse.io/embed/job_app?for=${b}&token=${id}`,
});

/** The first open posting on the entry's boards, an engineering one when there is one; throws when none has any. */
export async function openPosting(entry) {
  const ats = BOARDS[entry.ats];
  const tried = [];
  for (const board of entry.boards) {
    try {
      const res = await fetch(ats.api(board), { headers: { accept: "application/json" } });
      if (!res.ok) { tried.push(`${board}: ${res.status}`); continue; }
      const jobs = ats.jobs(await res.json()).filter((j) => j.id);
      if (!jobs.length) { tried.push(`${board}: no open postings`); continue; }
      const job = jobs.find((j) => ENGINEERING.test(j.title)) || jobs[0];
      return { url: ats.url(board, job.id), title: job.title, board };
    } catch (e) {
      tried.push(`${board}: ${e.message}`);
    }
  }
  throw new Error(`No open posting for ${entry.name} (${tried.join("; ")})`);
}

export function livePages() {
  return JSON.parse(readFileSync(join(here, "fixtures", "live-boards.json"), "utf8")).pages;
}
