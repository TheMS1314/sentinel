import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import ShadowReplay from "../components/ShadowReplay";
import { api } from "../api";

vi.mock("../api", () => ({ api: { replay: vi.fn() } }));
const policy = { agent_id: "a", policy_id: "p", version: 3, max_daily_total: 800, max_amount_per_txn: 400, velocity: {window_minutes: 30} };
const summary = { transaction_minor: 100, daily_minor: 1000, counts:{}, amount_minor:{}, estimated_review_minutes:5 };
const pass = {verdict:"APPROVE",reason:"rules_passed"};
const block = {verdict:"BLOCK",reason:"max_amount_per_txn"};
const report = { schema:"sentinel.shadow.v1", advisory_only:true, dataset_sha256:"a".repeat(64), baseline:summary, candidate:summary, records:16, changed:1,
  rows: Array.from({length:16}, (_,i)=>({record:i+2,amount_minor:100,observed:"APPROVE",baseline:pass,candidate:i===15?block:pass,changed:i===15})) };
async function setup(data="test"){
  render(<ShadowReplay policy={policy} onRefresh={vi.fn()}/>);
  await userEvent.upload(screen.getByLabelText("Historical requests"), new File([data],"test.csv",{type:"text/csv"}));
}
const submit = () => fireEvent.submit(screen.getByText("Compare limits").closest("form"));
afterEach(()=>{cleanup();vi.resetAllMocks();});

it("pins scope and sends exact paise, then filters decisions and invalidates stale results",async()=>{
  await setup();
  api.replay.mockResolvedValue(report);
  fireEvent.change(screen.getByLabelText(/Per purchase/),{target:{value:"123.01"}});
  submit();
  await screen.findByText("1 of 16 decisions changed");
  expect(api.replay).toHaveBeenCalledWith({agent_id:"a",policy_id:"p",version:3,transaction_minor:12301,daily_minor:80000,minutes:5,mode:"observed",dataset:btoa("test")});
  fireEvent.click(screen.getByText("Next"));
  screen.getByText("Purchase limit exceeded");
  fireEvent.change(screen.getByLabelText("Filter decisions"),{target:{value:"changed"}});
  expect(screen.getAllByRole("row")).toHaveLength(2);
  fireEvent.change(screen.getByLabelText("Budget history"),{target:{value:"sequence"}});
  expect(screen.queryByText("Export full report")).toBeNull();
});

it("shows worker errors without offering export",async()=>{
  await setup();
  api.replay.mockRejectedValue(new Error("Policy changed"));
  submit();
  await screen.findByRole("alert");
  expect(screen.queryByText("Export full report")).toBeNull();
});

it("rejects oversized input locally",async()=>{
  await setup("x".repeat(360*1024+1));
  submit();
  await screen.findByRole("alert");
  expect(api.replay).not.toHaveBeenCalled();
});

it("rejects fractional paise",async()=>{
  await setup();
  fireEvent.change(screen.getByLabelText(/Per purchase/),{target:{value:"0.009"}});
  submit();
  await screen.findByRole("alert");
  expect(api.replay).not.toHaveBeenCalled();
});

it("rejects non-advisory responses",async()=>{
  await setup();
  api.replay.mockResolvedValue({...report,advisory_only:false});
  submit();
  await waitFor(()=>screen.getByText(/Unexpected replay/));
  expect(screen.queryByText("Export full report")).toBeNull();
});
