import { useState } from "react";
import { api } from "../api";

const money = paise => (paise/100).toLocaleString("en-IN", {style:"currency", currency:"INR"});

function download(report) {
  const blob = new Blob([JSON.stringify(report,null,2)], {type:"application/json"});
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = "sentinel-audit-" + report.position.request_id + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href),1000);
}

export default function FinanceAudit({scan}) {
  const [id,setId] = useState("");
  const [busy,setBusy] = useState(false);
  const [error,setError] = useState("");
  const [report,setReport] = useState(null);

  async function inspect(event) {
    event.preventDefault();
    setBusy(true);
    setError("");
    setReport(null);
    try { setReport(await api.financeAudit(id.trim())); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  const position = report?.position;
  return <section className="space-y-3 border-t border-border pt-5 text-sm text-textmuted">
    <h3 className="font-semibold text-text">Financial reconciliation</h3>
    <p>Test payments in INR. Refunds are recorded separately and do not restore spending limits.</p>
    {scan ? <div className="space-y-1">
      <p>Automatic scan {scan.in_progress ? "in progress" : "complete"} · {scan.checked} checked · {scan.flagged} flagged</p>
      <p>Last check {new Date(scan.checked_at).toLocaleString()} · Last full scan {scan.completed_at ? new Date(scan.completed_at).toLocaleString() : "pending"}</p>
      {scan.stalled && <p role="alert" className="text-block">Scan stalled. Check the operations monitor.</p>}
      {scan.overdue && <p role="alert" className="text-block">No full scan completed in 24 hours.</p>}
    </div> : <p>Awaiting the first automatic check.</p>}
    <form onSubmit={inspect} className="flex flex-wrap items-end gap-3">
      <label>Payment request ID<input className="input" maxLength={128} required disabled={busy}
        value={id} onChange={e=>{ setId(e.target.value); setReport(null); setError(""); }}/></label>
      <button className="text-accent" disabled={busy || !id.trim()}>{busy ? "Checking…" : "Inspect payment"}</button>
    </form>
    {error && <p role="alert" className="text-block">{error}</p>}
    {position && <>
      <p>{position.state} · Gross {money(position.gross_paise)} · {new Date(report.as_of).toLocaleString()}</p>
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        {["reserved","captured","refunded","mock"].map(name =>
          <div key={name} className="rounded-lg border border-border p-3">
            {name==="captured" ? "Net captured" : name}
            <p className="font-mono text-text">{money(position.balances[name])}</p>
          </div>)}
      </div>
      {position.issues.map(issue=><p className="text-hold" key={issue}>{issue.replaceAll("_"," ")}</p>)}
      <h4>Delivery evidence</h4>
      <p>{(position.fulfillment || "unknown").replaceAll("_"," ")}</p>
      {report.receipt && <ReceiptEvidence key={report.receipt.receipt_id} receipt={report.receipt}/>}
      <h4>Journal entries</h4>
      <ol>{report.transfers.map(t=><li className="break-words" key={t.id}>
        #{t.id} · {t.kind} · Debit {t.debit} · Credit {t.credit} · {money(t.amount_paise)}
      </li>)}</ol>
      <h4>Statement history</h4>
      {!report.statements.length && <p>No statement lines recorded.</p>}
      {report.statements.map(s=><p key={s.line_id} className={s.status==="matched"?"":"text-hold"}>
        {s.line_id} · {s.status} · Refund posted {money(s.refund_delta)}
      </p>)}
      <button className="text-accent" onClick={()=>download(report)}>Download audit JSON</button>
    </>}
  </section>;
}

function ReceiptEvidence({receipt}) {
  const [message,setMessage] = useState("");
  const [busy,setBusy] = useState(false);

  async function compare(event) {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    if (!file.size || file.size > 10*1024*1024) {
      setMessage("Choose a nonempty file up to 10 MiB.");
      return;
    }
    setBusy(true);
    setMessage("Checking receipt…");
    try {
      const digest = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
      const hex = Array.from(new Uint8Array(digest),b=>b.toString(16).padStart(2,"0")).join("");
      setMessage(hex===receipt.evidence_sha256 ? "File matches the recorded fingerprint." : "File mismatch. Review the original evidence.");
    } catch {
      setMessage("Unable to check this file. Use a secure browser connection and readable file.");
    } finally {
      setBusy(false);
    }
  }

  return <div className="space-y-2 break-words">
    <p>Receipt {receipt.receipt_id} · Merchant {receipt.merchant_id}</p>
    <p>Attested by {receipt.actor} · {new Date(receipt.created_at).toLocaleString()}</p>
    <p className="font-mono break-all">SHA-256 {receipt.evidence_sha256}</p>
    <label>Compare receipt file locally
      <input type="file" className="block max-w-full" disabled={busy} onChange={compare}/>
    </label>
    <p>Files stay in your browser. A match confirms file identity only.</p>
    {message && <p role="status">{message}</p>}
  </div>;
}
