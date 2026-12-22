import { useState } from "react";
import { Download, Play, ShieldCheck } from "lucide-react";
import { api } from "../api";

const header = "schema,request_id,agent_id,occurred_at,merchant_id,merchant_name,category,amount_minor,currency,intent,prior_reserved_minor,prior_attempts,window_minutes,evidence,observed";
const card = "rounded-xl border border-border bg-surface p-5 shadow-card";
const button = "inline-flex items-center justify-center gap-2 rounded-lg border border-borderlight px-3 py-2 text-sm hover:bg-surface3 disabled:opacity-50";
const colors = { APPROVE: "text-approve", HOLD: "text-hold", BLOCK: "text-block", UNKNOWN: "text-textmuted" };
const reasons = {
  rules_passed: "Within limits",
  max_daily_total: "Daily limit exceeded",
  max_amount_per_txn: "Purchase limit exceeded",
  missing_history: "Missing budget or attempts",
  missing_evidence: "Evidence unavailable",
  semantic_review: "Intent needs review",
  evidence_review: "Evidence needs review",
  intent_drift_heuristic: "Intent conflict",
  time_window: "Outside allowed hours",
  velocity_limit: "Too many attempts",
  merchant_allowlist: "Merchant outside allowlist",
  merchant_blocklist: "Blocked merchant",
  category_allowlist: "Category outside allowlist",
};
const rupees = minor => (minor / 100).toLocaleString("en-IN", { style: "currency", currency: "INR" });

function minor(value) {
  if (!/^\d{1,10}(\.\d{1,2})?$/.test(value)) throw new Error("Enter rupee amounts with at most two decimal places.");
  const [whole, fraction = ""] = value.split(".");
  const result = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
  if (result < 1 || result > 100000000000) throw new Error("Enter limits between ₹0.01 and ₹1 billion.");
  return result;
}

function download(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function readCsv(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.onerror = () => reject(new Error("Could not read this file."));
    reader.readAsDataURL(file);
  });
}

export default function ShadowReplay({ policy, onRefresh }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [report, setReport] = useState(null);
  const clear = () => { setReport(null); setError(""); };
  if (!policy) return <section className={card + " text-text"}>Select an agent with an active policy. <button className={button} onClick={onRefresh}>Refresh policy</button></section>;

  async function run(e) {
    e.preventDefault();
    const form = e.currentTarget;
    const file = form.elements.datasetFile.files[0];
    clear();
    setBusy(true);
    try {
      if (!file || !file.size || file.size > 360 * 1024) throw new Error("Choose a non-empty CSV up to 360 KiB.");
      const request = {
        agent_id: policy.agent_id, version: policy.version, policy_id: policy.policy_id,
        transaction_minor: minor(form.elements.transaction.value),
        daily_minor: minor(form.elements.daily.value),
        minutes: Number(form.elements.minutes.value),
        mode: form.elements.mode.value,
        dataset: await readCsv(file),
      };
      const result = await api.replay(request);
      if (result?.advisory_only !== true || result.schema !== "sentinel.shadow.v1") throw new Error("Unexpected replay response.");
      setReport(result);
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  return <section className="space-y-5 text-text text-sm">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div><h2 className="text-2xl font-semibold tracking-tight">Shadow replay</h2>
        <p className="mt-1 text-textmuted">Compare proposed limits with policy v{policy.version} for <strong>{policy.agent_id}</strong>.</p></div>
      <span className="inline-flex items-center gap-2 text-approve"><ShieldCheck size={16}/> Advisory only · No payments</span>
    </div>
    <form onSubmit={run} onChange={clear} className={card}>
      <fieldset disabled={busy} className="grid gap-6 md:grid-cols-2">
        <div className="space-y-3">
          <label className="font-semibold" htmlFor="history">Historical requests</label>
          <input id="history" name="datasetFile" type="file" required accept=".csv,text/csv" className="input file:bg-transparent file:text-accent file:border-0 file:mr-3"/>
          <p className="text-xs leading-5 text-textmuted">Upload a pseudonymized UTF-8 CSV for this agent in timestamp order. Up to 2,000 records or 360 KiB. Use a {policy.velocity.window_minutes}-minute window. SENTINEL processes the file without saving it.</p>
          <button type="button" className="text-accent inline-flex gap-2 items-center" onClick={() => download("shadow-template.csv", header+"\n", "text/csv")}><Download size={14}/> CSV template</button>
        </div>
        <div className="grid grid-cols-2 gap-3">
          <label>Per purchase (₹)<input name="transaction" className="input mt-1" required inputMode="decimal" defaultValue={policy.max_amount_per_txn}/></label>
          <label>Daily limit (₹)<input name="daily" className="input mt-1" required inputMode="decimal" defaultValue={policy.max_daily_total}/></label>
          <label>Budget history<select className="input mt-1" name="mode"><option value="observed">Recorded</option><option value="sequence">Simulated</option></select></label>
          <label>Minutes per hold<input name="minutes" className="input mt-1" type="number" min="1" max="120" defaultValue="5" required/></label>
        </div>
      </fieldset>
      <div className="mt-5 flex flex-wrap gap-4 items-center justify-between border-t border-border pt-4">
        <p className="max-w-2xl text-xs leading-5 text-textmuted">Recorded uses each historical balance. Simulated carries approvals forward until UTC midnight, without refunds or releases. Both keep observed attempt counts and route ambiguous intent to review.</p>
        <button disabled={busy} className="inline-flex gap-2 items-center bg-text text-bg px-4 py-2.5 rounded-lg font-semibold disabled:opacity-50"><Play size={15}/>{busy ? "Comparing…" : "Compare limits"}</button>
      </div>
      {error && <div role="alert" className="mt-4 text-block">{error} <button type="button" className="underline" onClick={onRefresh}>Refresh policy</button></div>}
    </form>
    {report && <Results report={report}/>}
  </section>;
}

function Results({ report }) {
  const [filter, setFilter] = useState("all");
  const [page, setPage] = useState(0);
  const rows = report.rows.filter(r => filter === "all" || (filter === "changed" ? r.changed : r.candidate.verdict === filter));
  const last = Math.max(0, Math.ceil(rows.length/15)-1);
  return <>
    <div className="flex items-center flex-wrap justify-between gap-3">
      <h3 className="font-semibold text-lg" role="status">{report.changed} of {report.records} decisions changed</h3>
      <button className={button} onClick={() => download("shadow-"+report.dataset_sha256.slice(0,12)+".json", JSON.stringify(report,null,2),"application/json")}><Download size={16}/> Export full report</button>
    </div>
    <div className="grid md:grid-cols-2 gap-4">
      {["baseline","candidate"].map(key => {
        const data=report[key];
        return <div key={key} className={card}>
          <div className="flex justify-between flex-wrap gap-2 mb-3"><h4 className="font-semibold">{key==="baseline" ? "Saved policy" : "Proposed limits"}</h4><span className="text-textmuted">{data.estimated_review_minutes} min estimated review</span></div>
          <div className="text-xs text-textmuted">{rupees(data.transaction_minor)} per purchase · {rupees(data.daily_minor)} daily</div>
          {Object.keys(colors).map(v => <div className="grid grid-cols-[1fr_auto_1fr] gap-2 mt-3 font-mono text-xs items-center" key={v}>
            <span className={colors[v]}>{v}</span><strong>{data.counts[v]}</strong><span className="text-right">{rupees(data.amount_minor[v])}</span>
          </div>)}
        </div>;
      })}
    </div>
    <div className={card}>
      <div className="flex flex-wrap justify-between items-center gap-3 mb-4">
        <h4 className="font-semibold">Request details · {rows.length}</h4>
        <select aria-label="Filter decisions" className="input max-w-52" onChange={e => {setFilter(e.target.value); setPage(0);}}>
          <option value="all">All records</option><option value="changed">Changed only</option>
          {Object.keys(colors).map(v => <option key={v} value={v}>Proposed · {v}</option>)}
        </select>
      </div>
      <div className="overflow-x-auto"><table className="w-full text-left text-xs whitespace-nowrap">
        <thead className="text-textmuted"><tr>{["CSV row","Amount","Observed","Saved policy","Proposed limits"].map(c => <th key={c} className="pb-3 pr-4">{c}</th>)}</tr></thead>
        <tbody>{rows.slice(page*15,page*15+15).map(r => <tr key={r.record} className="border-t border-border">
          <td className="py-3 pr-4">{r.record}{r.changed && <span className="text-accent"> · changed</span>}</td><td className="pr-4">{rupees(r.amount_minor)}</td><td className="pr-4">{r.observed}</td>
          {[r.baseline,r.candidate].map((d,i) => <td key={i} className="py-3 pr-4"><span className={colors[d.verdict]}>{d.verdict}</span><div className="text-textmuted">{reasons[d.reason] || d.reason}</div></td>)}
        </tr>)}</tbody>
      </table></div>
      {!rows.length && <p className="text-textmuted">No records match this filter.</p>}
      {last>0 && <div className="flex justify-end items-center gap-3"><button className={button} disabled={!page} onClick={()=>setPage(page-1)}>Previous</button>{page+1} / {last+1}<button className={button} disabled={page===last} onClick={()=>setPage(page+1)}>Next</button></div>}
      <p className="text-textmuted text-xs mt-4">Unknown means evidence or history was insufficient. Amounts reflect requests, not savings. The full export includes all rows and excludes merchant names, identifiers and intent.</p>
    </div>
  </>;
}
