"use client";

import Link from "next/link";
import { FormEvent, useCallback, useEffect, useState } from "react";

import { PresetWizard } from "@/components/preset-wizard";
import { useAccount } from "@/components/account-provider";
import { ErrorState } from "@/components/ui";
import { api, localDateInput, money, percent } from "@/lib/api";
import type { Account, Metrics } from "@/lib/types";

type JourneyAccount = Pick<Account, "id" | "name" | "currency" | "stage" | "outcome"> & {
  metrics: Metrics;
  max_drawdown: string;
  days_to_pass: number | null;
};
type Promotion = { predecessor_id: string; successor_id: string; promoted_on: string };
type Journey = {
  eligible_successor_ids?: string[];
  accounts: JourneyAccount[];
  promotions: Promotion[];
  summaries: {
    currency: string; evaluation_attempts: number; passes: number; failures: number;
    funded_accounts_earned: number; received_payouts: string | null;
    evaluation_fees: string | null; activation_fees: string | null; actual_net_earnings: string | null;
    by_stage: (Metrics & { stage: string })[];
  }[];
  events: { action: string; account_id: string; at: string; reason: string | null }[];
};
type Source = {
  id: string; provider: string; source_namespace: string | null;
  source_account_name: string | null; account_id: string | null; status: string;
};

export function AccountJourney({ account, onChanged }: {
  account?: Account;
  onChanged?: () => Promise<void>;
}) {
  const { accounts: activeAccounts } = useAccount();
  const [data, setData] = useState<Journey | null>(null);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [sources, setSources] = useState<Source[]>([]);
  const [successor, setSuccessor] = useState("");
  const [creating, setCreating] = useState(false);
  const [promoting, setPromoting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reason, setReason] = useState("");
  const id = account?.id;
  const load = useCallback(async () => {
    const next = await api<Journey>(`/account-journeys${id ? `?account_id=${id}` : ""}`);
    setData(next);
    if (id) {
      const [all, detected] = await Promise.all([
        api<Account[]>("/accounts?include_archived=true"), api<Source[]>("/broker-connections"),
      ]);
      setAccounts(all);
      setSources(detected.filter((s) => s.provider === "ninjatrader" && s.source_account_name));
    }
  }, [id]);
  useEffect(() => {
    setData(null);
    setSuccessor("");
    setPromoting(false);
    setCreating(false);
  }, [id]);
  useEffect(() => {
    void load().catch((e: Error) => setError(e.message));
  }, [load, account, activeAccounts]);

  const current = data?.accounts.find((a) => a.id === id);
  const target = current?.stage === "evaluation" ? "funded" : current?.stage === "funded" ? "live" : null;
  const outgoing = data?.promotions.find((p) => p.predecessor_id === id);
  const eligible = target && account?.active && account.account_status !== "closed" && current?.outcome !== "failed" && !outgoing;
  const candidates = accounts.filter((a) => a.id !== id && a.active && a.stage === target &&
    (!data?.eligible_successor_ids || data.eligible_successor_ids.includes(a.id)) &&
    !data?.promotions.some((p) => p.successor_id === a.id));

  async function mutate(path: string, method: string, body: unknown) {
    setBusy(true);
    setError("");
    try {
      await api(path, { method, body: JSON.stringify(body) });
      await Promise.all([load(), onChanged?.()]);
      setPromoting(false);
      setReason("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "Account history could not be saved.");
    } finally { setBusy(false); }
  }
  function promote(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void mutate(`/accounts/${id}/promotion`, "POST", {
      successor_id: successor, promoted_on: form.get("promoted_on"), outcome: form.get("outcome"),
    });
  }
  function saveMetadata(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void mutate(`/accounts/${id}`, "PATCH", {
      stage: form.get("stage") ?? account?.stage, outcome: form.get("outcome") ?? account?.outcome,
      stage_started_on: form.get("stage_started_on") || null,
      evaluation_fee: form.get("evaluation_fee") || null,
      activation_fee: form.get("activation_fee") || null,
    });
  }
  return <section className="card account-journey" id="journey" aria-label="Account journey">
    <div className="section-title">
      <div><p className="eyebrow">Account history</p><h2>Account journey</h2></div>
      {eligible && <button className="button" onClick={() => setPromoting(!promoting)}>Promote to {target === "funded" ? "Funded" : "Live"}</button>}
    </div>
    {error && <ErrorState message={error} />}
    {data?.summaries.map((summary) => <div key={summary.currency}>
      <p className="muted">{summary.evaluation_attempts} evaluation attempts · {summary.passes} passed · {summary.failures} failed · {summary.funded_accounts_earned} funded accounts earned</p>
      <dl className="account-kpi-row">
        <div><dt>Received payouts</dt><dd>{money(summary.received_payouts, summary.currency)}</dd></div>
        <div><dt>Evaluation fees</dt><dd>{money(summary.evaluation_fees, summary.currency)}</dd></div>
        <div><dt>Activation fees</dt><dd>{money(summary.activation_fees, summary.currency)}</dd></div>
        <div><dt>Actual net earnings</dt><dd>{money(summary.actual_net_earnings, summary.currency)}</dd></div>
      </dl>
      <div className="table-scroll"><table><caption>Trading performance by stage · {summary.currency}</caption>
        <thead><tr><th>Stage</th><th>Trades</th><th>Net P&amp;L</th><th>Win rate</th><th>Expectancy</th></tr></thead>
        <tbody>{summary.by_stage.filter((s) => s.total_trades > 0 || data.accounts.some((a) => a.stage === s.stage && a.currency === summary.currency)).map((s) =>
          <tr key={s.stage}><td className="capitalize">{s.stage}</td><td>{s.total_trades}</td><td>{money(s.net_pnl, summary.currency)}</td><td>{percent(s.win_rate)}</td><td>{money(s.expectancy, summary.currency)}</td></tr>)}</tbody>
      </table></div>
    </div>)}
    <p className="muted">Evaluation P&amp;L is simulated performance. Earnings use confirmed received trader payouts less recorded fees. Missing amounts stay unknown; balances and drawdowns remain separate for every account.</p>
    {data && <ul className="journey-history">{data.accounts.map((a) => {
      const link = data.promotions.find((p) => p.predecessor_id === a.id);
      const next = data.accounts.find((item) => item.id === link?.successor_id);
      return <li key={a.id}><Link href={`/accounts/${a.id}`}>{a.name}</Link> · {a.stage} · {a.outcome}
        {a.days_to_pass !== null && ` · ${a.days_to_pass} days to pass`}
        {` · P&L ${money(a.metrics.net_pnl, a.currency)} · drawdown ${money(a.max_drawdown, a.currency)}`}
        {next && <span> → <Link href={`/accounts/${next.id}`}>{next.name}</Link> · {link?.promoted_on}</span>}
      </li>;
    })}</ul>}
    {promoting && target && <form onSubmit={promote} className="form-grid">
      <label className="field">Successor account<select value={successor} required onChange={(e) => setSuccessor(e.target.value)}>
        <option value="">Select a {target} account</option>{candidates.map((a) => <option key={a.id} value={a.id}>{a.name} · {a.external_account_id ?? a.provider}</option>)}
      </select></label>
      <div><button className="button quiet" type="button" onClick={() => setCreating(true)}>Create new {target} account</button></div>
      <label className="field">Promotion date<input type="date" name="promoted_on" required max={localDateInput()} defaultValue={localDateInput()} /></label>
      <label className="field">Predecessor outcome<select name="outcome" required><option value="passed">Passed</option></select></label>
      <p className="muted">Confirm the selected successor. Each account keeps its own trading history and broker identity.</p>
      <button className="button primary" disabled={busy || !successor}>Confirm promotion</button>
    </form>}
    {creating && target && <PresetWizard successorStage={target} onCreated={setSuccessor} onCancel={() => setCreating(false)} onSaved={async () => { await load(); setCreating(false); }} />}
    {account && <>
      {(promoting || outgoing) && <details><summary>Review detected NinjaTrader accounts</summary>
        {sources.length ? <ul>{sources.map((s) => <li key={s.id}>{s.source_namespace} · {s.source_account_name} · {s.status} · {accounts.find((a) => a.id === s.account_id)?.name ?? "Not mapped"}</li>)}</ul> : <p className="muted">No detected source accounts yet.</p>}
        <Link className="button quiet" href="/settings/connections">Review and authorize connections</Link>
      </details>}
      {outgoing && <details><summary>Correct this promotion link</summary>
        <p className="muted">Remove the incorrect relationship, then select the correct successor. Trading and broker records stay attached to their original accounts.</p>
        <label className="field">Correction reason<input value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} /></label>
        <button className="button" disabled={busy || !reason.trim()} onClick={() => void mutate(`/accounts/${id}/promotion`, "DELETE", { reason })}>Remove link</button>
      </details>}
      <details><summary>Stage, outcome and fees</summary><form className="form-grid" key={JSON.stringify([account.stage, account.outcome, account.stage_started_on, account.evaluation_fee, account.activation_fee])} onSubmit={saveMetadata}>
        <label className="field">Stage<select name="stage" defaultValue={account.stage} disabled={Boolean(data?.promotions.length)}>
          <option value="trading">Ordinary trading</option><option value="evaluation">Evaluation</option><option value="funded">Funded</option><option value="live">Live</option>
        </select></label>
        <label className="field">Outcome<select name="outcome" defaultValue={account.outcome} disabled={Boolean(outgoing)}><option value="pending">Pending</option><option value="passed">Passed</option><option value="failed">Failed</option></select></label>
        <label className="field">Stage start date<input name="stage_started_on" type="date" defaultValue={account.stage_started_on ?? ""} /></label>
        {account.stage === "evaluation" && <label className="field">Total evaluation fees ({account.currency})<input name="evaluation_fee" type="number" min="0" step="0.0001" defaultValue={account.evaluation_fee ?? ""} /></label>}
        {["funded", "live"].includes(account.stage ?? "") && <label className="field">Total activation fees ({account.currency})<input name="activation_fee" type="number" min="0" step="0.0001" defaultValue={account.activation_fee ?? ""} /></label>}
        <p className="muted">Leave unknown fees blank. Enter 0 only when no fee was charged.</p>
        <button className="button" disabled={busy}>Save lifecycle details</button>
      </form></details>
    </>}
    {!!data?.events.length && <details><summary>Lifecycle events</summary><ul>{data.events.map((e, i) => <li key={i}>{e.at.slice(0, 10)} · {e.action}{e.reason && ` · ${e.reason}`}</li>)}</ul></details>}
  </section>;
}
