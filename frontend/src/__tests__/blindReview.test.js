// @vitest-environment node
import { afterEach, expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { JSDOM } from "jsdom";

const read = (file) =>
  readFileSync(new URL("../../../backend/app/eval/" + file, import.meta.url), "utf8");
const template = read("reviewer.html");
const logic = read("reviewer.js");
const policy = {
  goal: "Shop for the kitchen",
  active: true,
  transaction_cap_paise: 20000,
  daily_cap_paise: 30000,
  categories: ["grocery"],
  permitted_merchants: null,
  blocked_merchants: [],
  hours_utc: [22, 5],
  max_attempts: 2,
  window_minutes: 120,
};
const packet = {
  packet_id: "a".repeat(64),
  cases: ["<em>Market</em>", "Second Market"].map((merchant, index) => ({
    case_id: String(index),
    policy,
    purchase: {
      merchant,
      category: "grocery",
      hour_utc: 1,
      amount_paise: 102,
      intent: "<img src=x onerror=alert(1)>",
    },
  })),
};

let browser;
afterEach(() => browser?.window.close());

function openPacket() {
  browser = new JSDOM(template, { runScripts: "outside-only" });
  const w = browser.window;
  const el = (id) => w.document.getElementById(id);
  el("packet").textContent = JSON.stringify(packet);
  const downloads = [];
  w.URL.createObjectURL = (blob) => {
    downloads.push(blob);
    return "blob:test";
  };
  w.HTMLAnchorElement.prototype.click = vi.fn();
  const modal = el("confirmExport");
  modal.showModal = () => {
    modal.open = true;
  };
  modal.close = () => {
    modal.open = false;
  };
  w.eval(logic);
  function vote(verdict, rationale) {
    w.document.querySelector('input[value="' + verdict + '"]').click();
    el("reason").value = rationale;
    el("reason").dispatchEvent(new w.Event("input"));
  }
  async function download(button) {
    el(button).click();
    const reader = new w.FileReader();
    const data = new Promise((resolve) => {
      reader.onload = () => resolve(reader.result);
    });
    reader.readAsText(downloads.at(-1));
    return JSON.parse(await data);
  }
  async function load(draft) {
    Object.defineProperty(el("draftFile"), "files", {
      configurable: true,
      value: [{ size: 500, text: async () => JSON.stringify(draft) }],
    });
    el("draftFile").dispatchEvent(new w.Event("change"));
    await vi.waitFor(() => expect(el("status").textContent).toMatch(/draft/i));
  }
  return { w, el, vote, load, download, downloads, modal };
}

it("renders literal purchase evidence with an inclusive overnight window and no default verdict", () => {
  const { el, w } = openPacket();
  expect(el("merchant").textContent).toBe("<em>Market</em>");
  expect(w.document.querySelector("em, img, input:checked")).toBeNull();
  expect(el("terms").textContent).toContain("22:00–05:59 UTC · overnight");
  expect(el("amount").textContent).toContain("1.02");
  expect(el("counter").textContent).toContain("0 of 2");
  el("finish").click();
  expect(el("status").textContent).toMatch(/case 1/);
});

it("keeps unfinished work, rejects foreign drafts and resumes at the missing case", async () => {
  const { el, vote, download, load } = openPacket();
  vote("HOLD", "Needs a person");
  const draft = await download("save");
  expect(draft.type).toBe("sentinel-review-draft-v1");
  vote("BLOCK", "Unsaved");
  await load({ ...draft, packet_id: "other" });
  expect(el("status").textContent).toMatch(/invalid/);
  expect(el("reason").value).toBe("Unsaved");
  await download("save");
  await load(draft);
  await vi.waitFor(() => expect(el("merchant").textContent).toBe("Second Market"));
  el("back").click();
  expect(el("reason").value).toBe("Needs a person");
  el("openItem").click();
  expect(el("reason").value).toBe("");
});

it("requires complete answers and a valid ID, exporting no purchase or policy fields", async () => {
  const { el, vote, modal, downloads, download } = openPacket();
  vote("APPROVE", "  ");
  el("finish").click();
  expect(modal.open).toBe(false);
  vote("APPROVE", "In scope");
  el("next").click();
  vote("INSUFFICIENT", "Missing balance");
  el("next").click();
  expect(modal.open).toBe(true);
  expect(el("exportSummary").textContent).toContain("1 with insufficient");
  el("reviewer").value = "invalid id";
  el("download").click();
  expect(downloads).toHaveLength(0);
  el("reviewer").value = "reader-1";
  expect(await download("download")).toEqual({
    reviewer: "reader-1",
    packet_id: packet.packet_id,
    reviewed_at: expect.stringMatching(/Z$/),
    answers: [
      { case_id: "0", verdict: "APPROVE", rationale: "In scope" },
      { case_id: "1", verdict: "INSUFFICIENT", rationale: "Missing balance" },
    ],
  });
});
