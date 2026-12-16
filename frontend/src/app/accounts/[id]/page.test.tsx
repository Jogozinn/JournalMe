import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import AccountDetailPage from "./page";

const { api, refresh } = vi.hoisted(() => ({ api: vi.fn(), refresh: vi.fn(async () => {}) }));
vi.mock("next/navigation", () => ({ useParams: () => ({ id: "funded" }) }));
vi.mock("@/components/account-provider", () => ({ useAccount: () => ({ refresh }) }));
vi.mock("@/components/account-journey", () => ({ AccountJourney: () => null }));
vi.mock("@/lib/api", async (original) => ({ ...await original<typeof import("@/lib/api")>(), api }));
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe("account financial forms", () => {
  it("refreshes a saved payout and selector after asynchronous form submission", async () => {
    let saved = false;
    api.mockImplementation(async (path: string, options?: { method: string }) => {
      if (options) { saved = true; return { id: "payout" }; }
      if (path === "/accounts/funded") return {
        id: "funded", name: "Funded", provider: "manual", stage: "funded", account_type: "funded",
        lifecycle_status: "active", starting_balance: "50000", current_balance: "51000",
        currency: "USD", timezone: "America/New_York", active: true,
        balance_resolution: { resolution_method: "calculated", calculated_balance: "51000" },
      };
      if (path === "/prop-rules/funded") return { firm_name: "Custom", max_loss: "2000", scaling_tiers: [] };
      if (path === "/prop-rules/funded/status") return {
        configured: {}, status: {}, scaling: {}, verified: {}, formulas: {},
        payout_cycle: { eligible_for_payout: true, qualifying_day_dates: [], requestable_payout: "500", ineligibility_reasons: [] },
      };
      if (path === "/prop-rules/funded/payouts") return saved ? [{
        id: "payout", request_date: "2026-12-15", requested_amount: "500", status: "pending",
      }] : [];
      return [];
    });
    render(<AccountDetailPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Record payout request" }));
    expect(await screen.findByRole("button", { name: /^Approve$/ })).toBeInTheDocument();
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(api.mock.calls.filter(([path, options]) => path === "/prop-rules/funded/payouts" && options?.method === "POST")).toHaveLength(1);
  });
});
