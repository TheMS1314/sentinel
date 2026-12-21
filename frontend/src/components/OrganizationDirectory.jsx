import BudgetEditor from "./BudgetEditor";
import {useEffect, useState} from "react";
import {api} from "../api";

const button = "rounded-lg border border-borderlight px-3 py-2 text-sm text-text hover:bg-surface3 disabled:opacity-50";

export default function OrganizationDirectory({onAssign, disabled}) {
  const [orgs, setOrgs] = useState([]);
  const [selected, setSelected] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);
  const org = orgs.find(o => o.organization_id === selected);

  useEffect(() => {
    let active = true;
    api.organizations().then(data => {
      if (!active) return;
      setOrgs(data);
      setSelected(data[0]?.organization_id || "");
    }).catch(e => { if(active) setError(e.message); })
      .finally(() => { if(active) setBusy(false); });
    return () => { active = false; };
  }, []);

  async function create(event, isTeam) {
    event.preventDefault();
    const form = event.currentTarget;
    const name = form.elements.title.value.trim();
    if (!name) return;
    setBusy(true);
    setError("");
    try {
      if (isTeam) {
        const team = await api.createTeam(selected, name);
        setOrgs(old => old.map(o => o.organization_id === selected ? {...o, teams: [...o.teams, team]} : o));
      } else {
        const created = await api.createOrganization(name);
        setOrgs(old => [...old, {...created, teams: []}]);
        setSelected(created.organization_id);
      }
      form.reset();
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  return <section className="bg-surface border border-border rounded-xl p-5 space-y-4 text-sm text-textmuted">
    <h3 className="font-semibold text-text">Organizations and teams</h3>
    <p>Each team has a separate owner scope. Start with a team owner, create an agent policy, then issue a credential for that agent. Administrators have platform-wide access.</p>
    <fieldset disabled={busy || disabled} className="space-y-4">
      <div className="grid gap-4 md:grid-cols-2">
        <form className="flex items-end gap-2" onSubmit={e => create(e,false)}>
          <label className="grow">New organization<input className="input mt-1" name="title" maxLength={100} required/></label>
          <button className={button}>Create organization</button>
        </form>
        <label>Organization<select className="input mt-1" value={selected} onChange={e => setSelected(e.target.value)}>
          {!orgs.length && <option value="">No organizations</option>}
          {orgs.map(o => <option key={o.organization_id} value={o.organization_id}>{o.name}</option>)}
        </select></label>
      </div>
      {org && <>
        <form key={selected} className="flex items-end gap-2" onSubmit={e => create(e,true)}>
          <label className="grow">New team in {org.name}<input className="input mt-1" name="title" maxLength={100} required/></label>
          <button className={button}>Create team</button>
        </form>
        {org.teams.map(t => <div key={t.team_id} className="flex flex-wrap items-center gap-3 justify-between border-t border-border pt-3">
          <div className="min-w-0"><strong className="text-text">{t.name}</strong>
            <p className="break-all font-mono text-xs">{t.team_id}</p></div>
          <button className={button} onClick={() => onAssign(t.team_id, org.name + " / " + t.name)}>Add member</button>
        </div>)}
      {org.teams.length > 0 && <BudgetEditor key={selected + ":" + org.teams.length} org={org}/> }
      </>}
    </fieldset>
    {error && <p className="text-block" role="alert">{error}</p>}
  </section>;
}
