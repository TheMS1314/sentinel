import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import LiveFeed from "../components/LiveFeed";

afterEach(cleanup);

it("limits second approvals to the assigned role and disables expired approvals", () => {
  const submit = vi.fn();
  const feed = (role, expired=false) => <LiveFeed canReview reviewerRole={role}
    onResolveHold={submit} search="" verdictFilter="all" scenarioFilter="all"
    transactions={[{
      request_id:"one", merchant_name:"Shop", verdict:"HOLD", amount:200,
      approval:{required:2, approved:1, next_role:"owner", expired, expires_at:"2030-01-01T00:00:00Z"}
    }]} />;
  const { rerender } = render(feed("reviewer"));
  expect(screen.getByText(/Waiting for owner/)).toBeTruthy();
  fireEvent.click(screen.getByText("Approve"));
  expect(submit).not.toHaveBeenCalled();
  rerender(feed("owner"));
  fireEvent.click(screen.getByText("Approve"));
  expect(submit).toHaveBeenCalledWith("one","APPROVE");
  rerender(feed("owner",true));
  expect(screen.getByText(/Expired/)).toBeTruthy();
  expect(screen.getByText("Approve").disabled).toBe(true);
  expect(screen.getByText("Block").disabled).toBe(false);
});
