import { useState } from "react";
import { api } from "../api";

const button = "rounded-lg border border-borderlight px-3 py-2 text-sm text-text hover:bg-surface3 disabled:opacity-50";
const money = value => ((value || 0) / 100).toLocaleString("en-IN", {style:"currency", currency:"INR"});
const initial = value => value === undefined ? "" : (value / 100).toFixed(2);

function paise(raw) {
  if (!/^\d{1,11}(\.\d{1,2})?$/.test(raw)) throw new Error("Use non-negative rupee amounts with up to two decimals.");
  const [whole, fraction = ""] = raw.split(".");
  const amount = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
  if (amount > 1000000000000) throw new Error("Each limit must be at most ₹10 billion.");
  return amount;
}

function ReviewSettings({ index, saved }) {
  const [enabled, setEnabled] = useState(Boolean(saved));
  return <div className="mt-3 space-y-2">
    <label>Independent approvals
      <select className="input mt-1" name={"reviewMode"+index} value={enabled ? "on" : "off"} onChange={e=>setEnabled(e.target.value==="on")}>
        <option value="off">Standard review</option>
        <option value="on">Reviewer and owner thresholds</option>
      </select>
    </label>
    {enabled && <>
      <p>At the first amount a reviewer must approve. At the second, a separate owner must also approve. Escalation transfers each remaining step to an independent admin. Expired requests cannot be approved.</p>
      <div className="grid sm:grid-cols-2 gap-3">
        <Limit name={"review"+index} label="Review from (₹)" value={saved?.review_from}/>
        <Limit name={"dual"+index} label="Two approvals from (₹)" value={saved?.dual_from}/>
        <label>Escalate after (minutes)<input className="input mt-1" type="number" min="1" max="10079" required name={"escalate"+index} defaultValue={saved?.escalate_minutes ?? 30}/></label>
        <label>Expire after (minutes)<input className="input mt-1" type="number" min="2" max="10080" required name={"expire"+index} defaultValue={saved?.expire_minutes ?? 60}/></label>
      </div>
    </>}
  </div>;
}

function Limit({ label, name, value, used }) {
  return <label className="block min-w-0">
    {label}
    <input name={name} className="input mt-1" inputMode="decimal" required defaultValue={initial(value)}/>
    {used !== undefined && <span className="text-xs block pt-1">{money(used)} committed</span>}
  </label>;
}

export default function BudgetEditor({ org }) {
  const [state, setState] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [revision, setRevision] = useState(0);

  async function load(body) {
    setBusy(true); setError(""); setNotice("");
    try {
      const result = body ? await api.publishBudget(org.organization_id, body) : await api.budget(org.organization_id);
      setState(result);
      setRevision(v => v+1);
      if (body) setNotice("Published version " + result.version + ". Existing commitments remain in place.");
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  function publish(e) {
    e.preventDefault();
    const data = new FormData(e.currentTarget);
    setNotice(""); setError("");
    try {
      const departments = new Map();
      const teams = org.teams.map(({team_id}, i) => {
        const department = data.get("department"+i).trim();
        if (!/^[a-zA-Z0-9_.:-]{1,128}$/.test(department)) throw new Error("Use a department ID with letters, numbers, underscores, dots, colons or hyphens.");
        const amount = paise(data.get("pool"+i));
        if (departments.has(department) && departments.get(department)!==amount)
          throw new Error("Teams in the same department must use the same department limit.");
        departments.set(department,amount);
        const allocation = {department,limit:paise(data.get("team"+i)),per_agent:paise(data.get("agent"+i))};
        if (data.get("reviewMode"+i)==="on") {
          const review_from=paise(data.get("review"+i));
          const dual_from=paise(data.get("dual"+i));
          const escalate_minutes=Number(data.get("escalate"+i));
          const expire_minutes=Number(data.get("expire"+i));
          if (review_from>dual_from || escalate_minutes>=expire_minutes)
            throw new Error("Check threshold order and set escalation before expiry.");
          allocation.approvals={review_from,dual_from,escalate_minutes,expire_minutes};
        } else if (state.limits?.teams[team_id]?.approvals) allocation.approvals=null;
        return [team_id,allocation];
      });
      load({expected_version:state.version,organization:paise(data.get("organization")),
        departments:Object.fromEntries(departments),teams:Object.fromEntries(teams)});
    } catch (err) { setError(err.message); }
  }

  return <div className="space-y-3 border-t border-border pt-4">
    <div className="flex items-center flex-wrap justify-between gap-2">
      <h4 className="font-semibold text-text">Monthly spending limits</h4>
      <button className={button} disabled={busy} onClick={()=>load()} type="button">
        {busy ? "Working…" : state ? "Reload saved limits" : "Open budget"}
      </button>
    </div>
    {!state && <p>Each team needs a published budget before it can spend.</p>}
    {state && <form key={revision} onSubmit={publish} onChange={()=>setNotice("")}>
      <fieldset disabled={busy} className="space-y-4">
        <div className="bg-surface2 rounded-lg p-4 grid sm:grid-cols-2 gap-4 items-center">
          <div>
            <p>{state.month_utc} UTC · {state.version ? "Version " + state.version : "Unpublished"}</p>
            <strong className="text-xl text-text">{money(state.committed.organization)} committed</strong>
            {state.limits && <p>{money(Math.max(0,state.limits.organization-state.committed.organization))} available across {org.name}</p>}
          </div>
          <Limit label="Organization limit (₹)" name="organization" value={state.limits?.organization}/>
        </div>
        <p>Use the same department ID and limit for teams sharing a pool. The assignment becomes permanent on publication. The per-agent limit applies separately to each agent on the team.</p>
        {org.teams.map(({team_id,name}, i) => {
          const saved=state.limits?.teams[team_id];
          return <fieldset key={team_id} className="border border-border rounded-lg p-3">
            <legend className="text-text px-2">{name} · {saved ? money(state.committed.teams[team_id])+" committed" : "Awaiting budget"}</legend>
            <div className="grid sm:grid-cols-2 lg:grid-cols-4 gap-3">
              <label>Department ID<input required maxLength={128} name={"department"+i} className="input mt-1" readOnly={!!saved} defaultValue={saved?.department || ""}/></label>
              <Limit name={"pool"+i} label="Department limit (₹)" value={saved && state.limits.departments[saved.department]} used={saved ? state.committed.departments[saved.department] || 0 : undefined}/>
              <Limit name={"team"+i} label="Team limit (₹)" value={saved?.limit}/>
              <Limit name={"agent"+i} label="Per-agent limit (₹)" value={saved?.per_agent}/>
            </div>
            <ReviewSettings index={i} saved={saved?.approvals}/>
          </fieldset>;
        })}
        <p>Zero stops new approvals. Open orders and uncertain payments carry forward. Lowering a limit does not cancel existing commitments.</p>
        <label className="flex items-center gap-2"><input type="checkbox" required/> I reviewed the limits and department assignments for {org.name}.</label>
        <button className="rounded-lg bg-text text-bg font-semibold px-4 py-2 disabled:opacity-50">Publish budget</button>
      </fieldset>
    </form>}
    {error && <p role="alert" className="text-block">{error}</p>}
    {notice && <p role="status" className="text-approve">{notice}</p>}
  </div>;
}
