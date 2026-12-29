// Embedded by the operator CLI. All packet and draft strings are untrusted data.
(() => {
  "use strict";
  const el = (id) => document.getElementById(id);
  const packet = JSON.parse(el("packet").textContent);
  const cases = packet.cases;
  const ref = packet.packet_id.slice(0, 10);
  const choices = Array.from(document.querySelectorAll('input[name="verdict"]'));
  const currency = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
  const money = (value) => currency.format(value / 100);
  const hour = (x) => String(x).padStart(2, "0") + ":00";
  const visible = (s) => s.replace(/[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]/gu, "�");
  const source = el("reason");
  const jump = el("jump");
  const dialog = el("confirmExport");
  const reviewer = el("reviewer");
  let index = 0;
  let dirty = false;
  let answers = cases.map((row) => ({ case_id: row.case_id, verdict: null, rationale: "" }));

  function message(value, error = false) {
    el("status").textContent = value;
    el("status").classList.toggle("error", error);
  }

  function complete(answer) {
    return answer.verdict !== null && answer.rationale.trim() !== "";
  }

  function refresh() {
    const count = answers.filter(complete).length;
    el("counter").textContent = count + " of " + cases.length + " complete";
    el("progress").value = count;
    el("charCount").textContent = source.value.length.toLocaleString("en-US") + " / 2,000";
    el("openItem").disabled = count === cases.length;
    el("next").textContent = index === cases.length - 1 ? "Finish review" : "Next case →";
    answers.forEach((row, i) => {
      const name = "Case " + (i + 1) + (complete(row) ? " · Complete" : " · Unfinished");
      if (jump.options[i].textContent !== name) jump.options[i].textContent = name;
    });
  }

  function show(i, focus = true) {
    index = i;
    jump.selectedIndex = i;
    const { purchase: p, policy: rules } = cases[i];
    const [start, end] = rules.hours_utc;
    el("caseTitle").textContent = "Purchase " + (i + 1) + " of " + cases.length;
    el("merchant").textContent = visible(p.merchant);
    el("amount").textContent = money(p.amount_paise);
    el("details").textContent =
      visible(p.category) +
      " · " +
      hour(p.hour_utc).slice(0, 2) +
      ":00–" +
      String(p.hour_utc).padStart(2, "0") +
      ":59 UTC";
    el("intent").textContent = visible(p.intent);
    el("goal").textContent = visible(rules.goal);
    const terms = [
      ["Policy status", rules.active ? "Active" : "Inactive"],
      ["Per purchase", money(rules.transaction_cap_paise)],
      ["Daily limit", money(rules.daily_cap_paise)],
      ["Categories", rules.categories.join(", ")],
      [
        "Allowed merchants",
        rules.permitted_merchants === null
          ? "No allowlist"
          : rules.permitted_merchants.join(", ") || "Empty list",
      ],
      ["Blocked merchants", rules.blocked_merchants.join(", ") || "None listed"],
      [
        "Allowed hours",
        hour(start) +
          "–" +
          String(end).padStart(2, "0") +
          ":59 UTC" +
          (end < start ? " · overnight" : ""),
      ],
      [
        "Attempt limit",
        rules.max_attempts + " per " + rules.window_minutes.toLocaleString("en-IN") + " min",
      ],
    ];
    el("terms").replaceChildren();
    for (const [name, value] of terms) {
      const pair = document.createElement("div");
      const term = document.createElement("dt");
      term.textContent = name;
      const description = document.createElement("dd");
      description.dataset.content = "";
      description.textContent = visible(value);
      pair.append(term, description);
      el("terms").append(pair);
    }
    for (const radio of choices) radio.checked = radio.value === answers[i].verdict;
    source.value = answers[i].rationale;
    el("back").disabled = !i;
    message("");
    refresh();
    if (focus) el("caseTitle").focus();
  }

  function edit() {
    answers[index].verdict = choices.find((r) => r.checked)?.value ?? null;
    answers[index].rationale = source.value;
    dirty = true;
    message("");
    refresh();
  }

  function save(kind, value) {
    const blob = new Blob([JSON.stringify(value, null, 2) + "\n"], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "sentinel-" + kind + "-" + ref + ".json";
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
    dirty = false;
    message("Download requested. Check the " + kind + " file in your downloads before closing.");
  }

  function finish() {
    const missing = answers.findIndex((a) => !complete(a));
    if (missing >= 0) {
      show(missing);
      message(
        "Complete the verdict and rationale for case " + (missing + 1) + " before exporting.",
        true,
      );
      if (!answers[missing].verdict) choices[0].focus();
      else source.focus();
      return;
    }
    el("exportSummary").textContent =
      answers.length +
      " completed · " +
      answers.filter((a) => a.verdict === "INSUFFICIENT").length +
      " with insufficient evidence";
    dialog.showModal();
    reviewer.focus();
  }

  function validAnswer(row, i) {
    return (
      row &&
      Object.keys(row).sort().join(",") === "case_id,rationale,verdict" &&
      row.case_id === cases[i].case_id &&
      (row.verdict === null || choices.some((r) => r.value === row.verdict)) &&
      typeof row.rationale === "string" &&
      row.rationale.length <= 2000
    );
  }

  el("draftFile").addEventListener("change", async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    event.target.value = "";
    try {
      if (file.size > 16 * 1024 * 1024) throw new Error();
      const draft = JSON.parse(await file.text());
      if (
        draft.type !== "sentinel-review-draft-v1" ||
        draft.packet_id !== packet.packet_id ||
        !Array.isArray(draft.answers) ||
        draft.answers.length !== cases.length ||
        !draft.answers.every(validAnswer)
      )
        throw new Error();
      if (dirty && !window.confirm("Replace your unsaved work with this draft?")) return;
      answers = draft.answers;
      dirty = false;
      show(
        Math.max(
          0,
          answers.findIndex((a) => !complete(a)),
        ),
      );
      message("Draft loaded. Check your choices before exporting.");
    } catch {
      message("This draft is invalid or belongs to another packet. Your work is unchanged.", true);
    }
  });

  el("save").addEventListener("click", () =>
    save("draft", {
      type: "sentinel-review-draft-v1",
      packet_id: packet.packet_id,
      answers,
    }),
  );
  el("restore").addEventListener("click", () => el("draftFile").click());
  el("finish").addEventListener("click", finish);
  el("cancel").addEventListener("click", () => dialog.close());
  el("download").addEventListener("click", () => {
    if (!reviewer.reportValidity() || !answers.every(complete)) return;
    dialog.close();
    save("answers", {
      packet_id: packet.packet_id,
      reviewer: reviewer.value,
      reviewed_at: new Date().toISOString(),
      answers,
    });
  });
  el("next").addEventListener("click", () =>
    index + 1 < cases.length ? show(index + 1) : finish(),
  );
  el("back").addEventListener("click", () => {
    if (index) show(index - 1);
  });
  el("openItem").addEventListener("click", () => {
    for (let step = 1; step <= cases.length; step++) {
      const pos = (index + step) % cases.length;
      if (!complete(answers[pos])) {
        show(pos);
        break;
      }
    }
  });
  for (const radio of choices) radio.addEventListener("change", edit);
  source.addEventListener("input", edit);
  jump.addEventListener("change", () => show(jump.selectedIndex));
  window.addEventListener("beforeunload", (event) => {
    if (dirty) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
  for (let i = 0; i < cases.length; i++) jump.append(document.createElement("option"));
  el("progress").max = cases.length;
  el("packetRef").textContent = "Packet " + ref;
  show(0, false);
})();
