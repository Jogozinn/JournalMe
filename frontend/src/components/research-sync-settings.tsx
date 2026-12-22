"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import type { Account } from "@/lib/types";

type Authorization = { account_ids: string[]; expires_at?: string; rotate_by?: string };

export function ResearchSyncSettings() {
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [authorization, setAuthorization] = useState<Authorization>();
  const [credential, setCredential] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    Promise.all([
      api<Account[]>("/accounts?include_archived=true"),
      api<Authorization>("/research-sync/authorization"),
    ]).then(([available, grant]) => {
      if (!active) return;
      setAccounts(available);
      setAuthorization(grant);
      setSelected(grant.account_ids);
    }).catch(() => { if (active) setMessage("Research sync settings could not be loaded."); });
    return () => { active = false; };
  }, []);

  async function authorize() {
    setBusy(true);
    setCredential("");
    setMessage("");
    try {
      const { credential: issued, ...grant } = await api<Authorization & { credential: string }>(
        "/research-sync/authorization", { method: "POST", body: JSON.stringify({ account_ids: selected }) },
      );
      setAuthorization(grant);
      setCredential(issued);
    } catch {
      setMessage("Research sync authorization could not be saved.");
    } finally {
      setBusy(false);
    }
  }

  async function revoke() {
    setBusy(true);
    setMessage("");
    try {
      await api("/research-sync/authorization", { method: "DELETE" });
      setAuthorization({ account_ids: [] });
      setCredential("");
      setMessage("Research sync access revoked.");
    } catch {
      setMessage("Research sync access could not be revoked.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className="card backup-card">
      <summary>Automatic WaveRR research sync</summary>
      <p>Select which accounts WaveRR may read. Archived accounts can be included.</p>
      <fieldset disabled={busy}>
        <legend>Research accounts</legend>
        {accounts.map((account) => (
          <label key={account.id} style={{ display: "block" }}>
            <input type="checkbox" checked={selected.includes(account.id)} onChange={(event) => {
              setSelected((previous) => event.target.checked
                ? [...previous, account.id] : previous.filter((id) => id !== account.id));
            }} /> {account.name}{account.active ? "" : " · archived"}
          </label>
        ))}
      </fieldset>
      {authorization?.expires_at && <p>Current lease expires {new Date(authorization.expires_at).toLocaleDateString()}. Rotate by {new Date(authorization.rotate_by ?? authorization.expires_at).toLocaleDateString()}.</p>}
      <div className="quick-actions">
        <button className="button primary" type="button" disabled={busy || selected.length === 0 || selected.length > 32} onClick={() => void authorize()}>
          {authorization?.account_ids.length ? "Update scope and rotate credential" : "Authorize WaveRR"}
        </button>
        {Boolean(authorization?.account_ids.length) && <button className="button quiet" type="button" disabled={busy} onClick={() => void revoke()}>Revoke access</button>}
      </div>
      {credential && (
        <div>
          <p>Paste this one-time credential into the WaveRR setup prompt.</p>
          <input aria-label="WaveRR research credential" type="password" readOnly autoComplete="off" value={credential} />
          <button className="button" type="button" onClick={() => {
            void navigator.clipboard.writeText(credential)
              .then(() => { setCredential(""); setMessage("Credential copied."); })
              .catch(() => setMessage("Clipboard unavailable. Select and copy the credential field."));
          }}>Copy credential</button>
        </div>
      )}
      {message && <p role="status">{message}</p>}
    </details>
  );
}
