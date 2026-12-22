import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import BudgetEditor from "../components/BudgetEditor";
import { api } from "../api";
vi.mock("../api",()=>({api:{budget:vi.fn(),publishBudget:vi.fn()}}));
afterEach(()=>{cleanup();vi.resetAllMocks();});
const team={department:"research",limit:30000,per_agent:20000};
const org={organization_id:"org1",name:"Company",teams:[{team_id:"a",name:"A"},{team_id:"b",name:"B"}]};
const saved={month_utc:"2026-12",version:4,limits:{organization:50000,departments:{research:45000},teams:{a:team,b:team}},
  committed:{organization:10000,departments:{research:10000},teams:{a:10000}}};

async function editor() {
  api.budget.mockResolvedValue(saved);
  render(<BudgetEditor org={org}/>);
  fireEvent.click(screen.getByText("Open budget"));
  await screen.findByText(/Version 4/);
  fireEvent.click(screen.getByRole("checkbox"));
}
it("publishes exact paise with the last saved version and locks department assignment", async()=>{
  await editor();
  expect(screen.getAllByLabelText("Department ID")[0].readOnly).toBe(true);
  api.publishBudget.mockResolvedValue({...saved,version:5});
  fireEvent.change(screen.getByLabelText("Organization limit (₹)"),{target:{value:"450.09"}});
  fireEvent.click(screen.getByText("Publish budget"));
  await screen.findByText(/Published version 5/);
  expect(api.publishBudget).toHaveBeenCalledWith("org1",{...saved.limits,organization:45009,expected_version:4});
  expect(screen.getByRole("checkbox").checked).toBe(false);
});
it("prevents conflicting limits inside one department", async()=>{
  await editor();
  fireEvent.change(screen.getAllByLabelText(/Department limit/)[0],{target:{value:"1"}});
  fireEvent.click(screen.getByText("Publish budget"));
  await screen.findByText(/same department must/);
  expect(api.publishBudget).not.toHaveBeenCalled();
});
it("preserves the draft on a stale version and lets the administrator refresh",async()=>{
  await editor();
  api.publishBudget.mockRejectedValue(new Error("Refresh before publishing"));
  fireEvent.change(screen.getByLabelText("Organization limit (₹)"),{target:{value:"0"}});
  fireEvent.click(screen.getByText("Publish budget"));
  await screen.findByRole("alert");
  expect(screen.getByLabelText("Organization limit (₹)").value).toBe("0");
  fireEvent.click(screen.getByText("Reload saved limits"));
  await screen.findByDisplayValue("500.00");
});

it("publishes team approval rules in paise and rejects escalation after expiry", async()=>{
  await editor();
  api.publishBudget.mockResolvedValue({...saved,version:5});
  fireEvent.change(screen.getAllByRole("combobox")[0],{target:{value:"on"}});
  fireEvent.change(screen.getByLabelText("Review from (₹)"),{target:{value:"50.01"}});
  fireEvent.change(screen.getByLabelText("Two approvals from (₹)"),{target:{value:"100"}});
  fireEvent.change(screen.getByLabelText("Expire after (minutes)"),{target:{value:"20"}});
  fireEvent.click(screen.getByText("Publish budget"));
  await screen.findByText(/escalation before expiry/);
  expect(api.publishBudget).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("Expire after (minutes)"),{target:{value:"90"}});
  fireEvent.click(screen.getByText("Publish budget"));
  await screen.findByText(/Published version 5/);
  expect(api.publishBudget.mock.calls[0][1].teams.a.approvals).toEqual({
    review_from:5001,dual_from:10000,escalate_minutes:30,expire_minutes:90
  });
});
