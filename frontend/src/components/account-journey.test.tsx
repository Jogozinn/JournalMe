import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AccountJourney } from "@/components/account-journey";
import type { Account } from "@/lib/types";

const { api } = vi.hoisted(() => ({ api: vi.fn() }));
const { accountState } = vi.hoisted(() => ({ accountState: { accounts: [] as { id: string }[] } }));
vi.mock("@/components/account-provider", () => ({ useAccount: () => accountState }));
vi.mock("@/lib/api", () => ({
  api, localDateInput: () => "2026-12-15", money: (v: string | null) => v === null ? "—" : `$${v}`,
  percent: (v: string | null) => v === null ? "—" : `${v}%`,
}));
vi.mock("@/components/preset-wizard", () => ({
  PresetWizard: ({ successorStage, onCreated, onSaved }: {
    successorStage: string; onCreated: (id: string) => void; onSaved: () => Promise<void>;
  }) => <button onClick={() => { onCreated("new-funded"); void onSaved(); }}>Save {successorStage} account</button>,
}));

const account = { id: "evaluation", name: "Evaluation", stage: "evaluation", outcome: "pending", active: true, currency: "USD" } as Account;
const metrics = { net_pnl: "2000", total_trades: 10, expectancy: "200", win_rate: "60" };
const entries = [
  { ...account, metrics, max_drawdown: "-100", days_to_pass: null },
  { id: "funded", name: "Registered funded", stage: "funded", outcome: "pending", currency: "USD", metrics, max_drawdown: "-50", days_to_pass: null },
];
const journey = {
  accounts: entries, promotions: [], events: [],
  summaries: [{ currency: "USD", evaluation_attempts: 1, passes: 0, failures: 0,
    funded_accounts_earned: 0, received_payouts: null, evaluation_fees: null,
    activation_fees: null, actual_net_earnings: null, by_stage: [{ stage: "evaluation", ...metrics }] }],
};

afterEach(cleanup);

beforeEach(() => {
  accountState.accounts = [];
  api.mockReset();
  api.mockImplementation(async (path: string, options?: { method: string }) => {
    if (options) return {};
    if (path.startsWith("/account-journeys")) return journey;
    if (path === "/broker-connections") return [{ id: "source", provider: "ninjatrader", source_namespace: "Lucid", source_account_name: "Detected funded", account_id: null, status: "pending" }];
    return [account, { id: "funded", name: "Registered funded", stage: "funded", active: true }, { id: "new-funded", name: "New funded", stage: "funded", active: true }];
  });
});

describe("account journey", () => {
  it("refreshes financial totals when account context refreshes after a payout", async () => {
    let received = false;
    api.mockImplementation(async (path: string) => {
      if (path.startsWith("/account-journeys")) return { ...journey, summaries: [{
        ...journey.summaries[0], received_payouts: received ? "400" : null,
        actual_net_earnings: received ? "250" : null,
      }] };
      return [];
    });
    const view = render(<AccountJourney account={account} />);
    await screen.findByRole("table");
    expect(screen.queryByText("$250")).not.toBeInTheDocument();
    received = true;
    accountState.accounts = [{ id: account.id }];
    view.rerender(<AccountJourney account={account} />);
    expect(await screen.findByText("$250")).toBeInTheDocument();
    expect(screen.getByText("$400")).toBeInTheDocument();
  });
  it("offers funded to live promotion with an independently registered live account", async () => {
    api.mockImplementation(async (path: string, options?: { method: string }) => {
      if (options) return {};
      if (path.startsWith("/account-journeys")) return journey;
      if (path === "/broker-connections") return [];
      return [{ id: "live", name: "Live account", stage: "live", active: true }];
    });
    render(<AccountJourney account={{ ...account, id: "funded", stage: "funded" }} />);
    fireEvent.click(await screen.findByRole("button", { name: "Promote to Live" }));
    fireEvent.change(screen.getByLabelText("Successor account"), { target: { value: "live" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm promotion" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("/accounts/funded/promotion", expect.objectContaining({
      method: "POST", body: expect.stringContaining('"successor_id":"live"'),
    })));
  });
  it("links an existing account only after explicit date/outcome confirmation", async () => {
    const changed = vi.fn(async () => {});
    render(<AccountJourney account={account} onChanged={changed} />);
    fireEvent.click(await screen.findByRole("button", { name: "Promote to Funded" }));
    fireEvent.change(screen.getByLabelText("Successor account"), { target: { value: "funded" } });
    fireEvent.change(screen.getByLabelText("Promotion date"), { target: { value: "2026-09-10" } });
    expect(api.mock.calls.some(([, options]) => options?.method === "POST")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Confirm promotion" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("/accounts/evaluation/promotion", {
      method: "POST", body: JSON.stringify({ successor_id: "funded", promoted_on: "2026-09-10", outcome: "passed" }),
    }));
    expect(changed).toHaveBeenCalled();
    expect(screen.getByText(/Earnings use confirmed received trader payouts/)).toBeInTheDocument();
  });

  it("reuses account creation and reviews detected sources without authorizing them", async () => {
    render(<AccountJourney account={account} />);
    fireEvent.click(await screen.findByRole("button", { name: "Promote to Funded" }));
    fireEvent.click(screen.getByRole("button", { name: "Create new funded account" }));
    fireEvent.click(screen.getByRole("button", { name: "Save funded account" }));
    await waitFor(() => expect(screen.getByLabelText("Successor account")).toHaveValue("new-funded"));
    expect(screen.getByText(/Detected funded/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Review and authorize connections" })).toHaveAttribute("href", "/settings/connections");
    expect(api.mock.calls.every(([, options]) => !options)).toBe(true);
  });

  it("requires a correction reason and retains the journey", async () => {
    api.mockImplementation(async (path: string, options?: { method: string }) => {
      if (options) return {};
      if (path.startsWith("/account-journeys")) return { ...journey,
        promotions: [{ predecessor_id: "evaluation", successor_id: "funded", promoted_on: "2026-09-10" }] };
      return [];
    });
    render(<AccountJourney account={{ ...account, outcome: "passed" }} />);
    expect(await screen.findByText("Correct this promotion link")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove link" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Correction reason"), { target: { value: "Wrong successor" } });
    fireEvent.click(screen.getByRole("button", { name: "Remove link" }));
    await waitFor(() => expect(api).toHaveBeenCalledWith("/accounts/evaluation/promotion", {
      method: "DELETE", body: JSON.stringify({ reason: "Wrong successor" }),
    }));
    expect(screen.getByRole("link", { name: "Evaluation" })).toBeInTheDocument();
  });
});
