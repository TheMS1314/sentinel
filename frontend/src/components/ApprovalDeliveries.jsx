import { useEffect, useState } from "react";
import { api } from "../api";

export default function ApprovalDeliveries() {
  const [data, setData] = useState(null);
  const [filter, setFilter] = useState("");
  const [selected, setSelected] = useState(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    api.approvalEvents("").then(result => {
      if (active) setData(result);
    }).catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, []);

  async function run(action) {
    setBusy(true);
    setError("");
    try { await action(); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function refresh(state) {
    const result = await api.approvalEvents(state);
    setFilter(state);
    setData(result);
    setSelected(null);
    setReason("");
  }

  return <section className="space-y-3 border-t border-border pt-5 text-sm text-textmuted">
    <h3 className="font-semibold text-text">Approval notifications</h3>
    {error && <p role="alert" className="text-block">{error}</p>}
    {data && <>
      <p>{data.channels.length ? data.channels.join(" · ") : "No destinations configured"} · {data.counts.pending || 0} pending or scheduled · {data.counts.failed || 0} failed</p>
      <div className="flex flex-wrap gap-4">
        <select aria-label="Filter approval deliveries" value={filter} disabled={busy}
          className="input" onChange={e => run(() => refresh(e.target.value))}>
          <option value="">Latest 100 events</option>
          {["failed","pending","processing","delivered","cancelled"].map(s => <option key={s}>{s}</option>)}
        </select>
        <button disabled={busy} className="text-accent" onClick={() => run(() => refresh(filter))}>Refresh deliveries</button>
      </div>
      {data.items.map(row => <article className="rounded-lg border border-border p-3 space-y-2 break-words" key={row.event_id}>
        <p className="text-text">{row.kind} · {row.channel} · {row.state}</p>
        <p>Request {row.request_id} · {row.attempts} attempts {row.last_error && "· " + row.last_error}</p>
        {row.next_attempt_at && <p>Next attempt {new Date(row.next_attempt_at).toLocaleString()}</p>}
        <button className="text-accent" disabled={busy} onClick={() => run(async () => {
          setReason("");
          setSelected(await api.approvalEvent(row.event_id));
        })}>History {row.event_id}</button>
        {selected?.event_id === row.event_id && <>
          <ol>{selected.history.map((entry,i) => <li key={i}>
            {new Date(entry.at).toLocaleString()} · {entry.actor} · {entry.result.reason || entry.result.error || "Delivered"}
          </li>)}</ol>
          {selected.state === "failed" && selected.channel !== "disconnected" && <>
            <label>Reason for redelivery<input className="input" value={reason} maxLength={2000} onChange={e=>setReason(e.target.value)}/></label>
            <button disabled={busy || !reason.trim()} className="text-accent" onClick={() => run(async () => {
              await api.retryApprovalEvent(row.event_id, reason.trim());
              setSelected(null);
              await refresh(filter);
            })}>Retry delivery</button>
          </>}
        </>}
      </article>)}
    </>}
  </section>;
}
