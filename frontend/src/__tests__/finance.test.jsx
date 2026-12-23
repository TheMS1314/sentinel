import {afterEach,expect,it,vi} from "vitest";
import {cleanup,fireEvent,render,screen} from "@testing-library/react";
import FinanceAudit from "../components/FinanceAudit";
import {api} from "../api";

vi.mock("../api",()=>({api:{financeAudit:vi.fn()}}));
afterEach(()=>{cleanup();vi.resetAllMocks();});

it("shows reconciliation issues and discards the previous audit on ID changes",async()=>{
  api.financeAudit.mockResolvedValueOnce({
    as_of:"2026-12-22T00:00:00Z",
    position:{request_id:"req1",gross_paise:2500,state:"captured",
      balances:{reserved:0,captured:2500,mock:0,refunded:0},issues:["statement_missing"]},
    transfers:[{id:1,kind:"captured",debit:"captured",credit:"reserved",amount_paise:2500}],
    statements:[{line_id:"l1",status:"order_mismatch",refund_delta:0}]
  }).mockRejectedValueOnce(new Error("No payment reservation"));
  render(<FinanceAudit/>);
  const input=screen.getByLabelText("Payment request ID");
  fireEvent.change(input,{target:{value:"req1"}});
  fireEvent.click(screen.getByText("Inspect payment"));
  await screen.findByText("statement missing");
  expect(screen.getByText(/order_mismatch/)).toBeTruthy();
  expect(screen.getByText(/Credit reserved/)).toBeTruthy();
  fireEvent.change(input,{target:{value:"req2"}});
  expect(screen.queryByText("Download audit JSON")).toBeNull();
  fireEvent.click(screen.getByText("Inspect payment"));
  await screen.findByText("No payment reservation");
});

it("shows incomplete coverage and alerts when automatic checks stall",()=>{
  const scan={in_progress:true, checked:200, flagged:3, checked_at:"2026-12-20T00:00:00Z",
    completed_at:null, stalled:true, overdue:true};
  render(<FinanceAudit scan={scan}/>);
  expect(screen.getByText(/200 checked · 3 flagged/)).toBeTruthy();
  expect(screen.getByText(/Last full scan pending/)).toBeTruthy();
  expect(screen.getAllByRole("alert")).toHaveLength(2);
});
