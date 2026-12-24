"use client";

// Paper trading (ADR 0010 §14): alerts, the paper account's positions, PnL per strategy
// version, orders and fills. Every figure here is simulated, and every section says so. The
// page only reads, except to acknowledge an alert, which needs the owner's password and a
// fresh code. Orders are placed by the execution worker alone; nothing here can place one.

import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useState } from "react";

import { ApiError, api, getSession } from "@/lib/client";
import { utc } from "@/lib/decisions";
import {
  ALERT_KIND_LABELS,
  alertLine,
  BasisError,
  figure,
  fillRole,
  orderPrice,
  orderRole,
  parseNote,
  protectionLabel,
  recordLabel,
  requirePaper,
  SIMULATED,
  sortAlerts,
} from "@/lib/paper";
import { parseTotp } from "@/lib/risk";
import { MARKET_DATA_NOTICE, NOT_LIVE_READY_NOTICE } from "@/lib/strategies";
import type {
  AccountView,
  AlertsView,
  FillsReport,
  OrdersReport,
  PnlReport,
  ProtectionReport,
} from "@/lib/types";

type View = {
  signedIn: boolean;
  alerts: AlertsView | null;
  account: AccountView | null;
  pnl: PnlReport | null;
  orders: OrdersReport | null;
  fills: FillsReport | null;
  protection: ProtectionReport | null;
};

const SIGNED_OUT: View = {
  signedIn: false,
  alerts: null,
  account: null,
  pnl: null,
  orders: null,
  fills: null,
  protection: null,
};

const box = { border: "1px solid #ccc", padding: "1rem", marginBottom: "1.5rem" } as const;
const grid = { display: "grid", gap: "0.5rem", maxWidth: 560 } as const;
const table = { borderCollapse: "collapse", width: "100%" } as const;
const cell = { borderBottom: "1px solid #eee", padding: "0.25rem 0.5rem", textAlign: "left" } as const;
const badge = { background: "#fff3cd", padding: "0 0.4rem", fontSize: "0.85em" } as const;

function Label() {
  return <span style={badge}>{SIMULATED}</span>;
}

function Heading({ children }: { children: string }) {
  return (
    <h2>
      {children} <Label />
    </h2>
  );
}

function Table({ head, rows }: { head: string[]; rows: (string | number)[][] }) {
  return (
    <table style={table}>
      <thead>
        <tr>
          {head.map((h) => (
            <th key={h} style={cell}>
              {h}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={i}>
            {r.map((v, j) => (
              <td key={j} style={cell}>
                {v}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export default function PaperPage() {
  const [view, setView] = useState<View | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const fetchView = useCallback(async (): Promise<View> => {
    if ((await getSession()) === null) return SIGNED_OUT;
    const [alerts, account, pnl, orders, fills, protection] = await Promise.all([
      api<AlertsView>("/risk/alerts"),
      api<AccountView>("/risk/account"),
      api<PnlReport>("/execution/pnl"),
      api<OrdersReport>("/execution/orders"),
      api<FillsReport>("/execution/fills"),
      api<ProtectionReport>("/execution/protection"),
    ]);
    // A report that does not say it is paper is not shown at all.
    return {
      signedIn: true,
      alerts,
      account,
      pnl: requirePaper(pnl),
      orders: requirePaper(orders),
      fills: requirePaper(fills),
      protection: requirePaper(protection),
    };
  }, []);

  const failed = (e: unknown) =>
    e instanceof BasisError ? `Not shown: ${e.message}.` : "Could not load paper trading.";

  async function load() {
    try {
      setView(await fetchView());
    } catch (e) {
      setMessage(failed(e));
    }
  }

  useEffect(() => {
    let live = true;
    fetchView().then(
      (v) => live && setView(v),
      (e: unknown) => live && setMessage(failed(e)),
    );
    return () => {
      live = false;
    };
  }, [fetchView]);

  async function acknowledge(event: FormEvent<HTMLFormElement>, alertId: number) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    const note = parseNote(String(form.get("note") ?? ""));
    const password = String(form.get("password") ?? "");
    const totp = parseTotp(String(form.get("totp_code") ?? ""));
    if (note === null) {
      setMessage("Say what you checked and decided.");
      return;
    }
    if (!password || totp === null) {
      setMessage("Enter your password and a fresh 6-digit code.");
      return;
    }
    try {
      await api(`/risk/alerts/${alertId}/acknowledge`, {
        method: "POST",
        body: JSON.stringify({ note, password, totp_code: totp }),
      });
      element.reset();
      setMessage(`Alert ${alertId} acknowledged.`);
      await load();
    } catch (e) {
      // A used or refused code is no good for a retry, and the password is not kept.
      for (const name of ["password", "totp_code"]) {
        const input = element.elements.namedItem(name);
        if (input instanceof HTMLInputElement) input.value = "";
      }
      setMessage(e instanceof ApiError ? `${e.message} (${e.status})` : "The request failed.");
    }
  }

  if (view?.signedIn === false) {
    return (
      <main>
        <h1>Paper trading</h1>
        <p>
          <Link href="/login">Sign in</Link> as the owner to see paper trading.
        </p>
      </main>
    );
  }

  const acct = view?.account?.account ?? null;
  const alerts = sortAlerts(view?.alerts?.alerts ?? []);

  return (
    <main>
      <h1>
        Paper trading <Label />
      </h1>
      <p>
        Every order, fill and figure on this page is simulated by the paper venue. No real order
        is placed and no real money moves. Paper results are not live results: fees, spread and
        slippage are modelled pessimistically, and live trading may still do worse.{" "}
        {MARKET_DATA_NOTICE} {NOT_LIVE_READY_NOTICE}
      </p>
      {message && <p role="alert">{message}</p>}
      {view === null && !message && <p>Loading…</p>}

      <section style={box}>
        <Heading>Alerts</Heading>
        {view?.alerts && (
          <p role="status">
            <strong>
              {view.alerts.halted
                ? "New orders are stopped until you acknowledge every halting alert."
                : "No alert is stopping new orders."}
            </strong>{" "}
            {view.alerts.open} open.
          </p>
        )}
        {view?.alerts && alerts.length === 0 && <p>No alerts.</p>}
        <ul>
          {alerts.map((a) => (
            <li key={a.id} style={{ marginBottom: "1rem" }}>
              <strong>{alertLine(a)}</strong>
              {a.halts && a.acknowledged_at === null && " · stops new orders"}
              <br />
              {ALERT_KIND_LABELS[a.kind] ?? a.kind}. Alert {a.id}, raised {utc(a.raised_at)}, last
              seen {utc(a.last_seen_at)}.
              <br />
              {a.detail}
              {a.acknowledged_at !== null ? (
                <p>
                  Acknowledged by {a.acknowledged_by} on {utc(a.acknowledged_at)}: {a.ack_note}
                </p>
              ) : (
                <form
                  style={{ ...grid, marginTop: "0.5rem" }}
                  onSubmit={(e) => acknowledge(e, a.id)}
                >
                  <input
                    name="note"
                    placeholder="What you checked and decided"
                    maxLength={2000}
                    required
                  />
                  <input
                    name="password"
                    type="password"
                    placeholder="Your password"
                    autoComplete="current-password"
                    required
                  />
                  <input
                    name="totp_code"
                    placeholder="Fresh 6-digit code"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    maxLength={7}
                    required
                  />
                  <span>
                    <button type="submit">Acknowledge</button>
                  </span>
                </form>
              )}
            </li>
          ))}
        </ul>
        <p>
          Acknowledging records that you have looked. It changes no order or position, and if the
          problem is still there the next reconciliation raises it again.
        </p>
      </section>

      <section style={box}>
        <Heading>Positions</Heading>
        {view?.account && !view.account.available && (
          <p>No paper account yet: {view.account.detail ?? view.account.unavailable_reason}</p>
        )}
        {acct && (
          <>
            <p>
              Account {view?.account?.account_id} ({view?.account?.accounting_model} accounting,
              simulated). Cash {acct.cash} {acct.quote_currency} · equity {acct.equity} · as of{" "}
              {utc(acct.as_of)}
            </p>
            {acct.positions.length === 0 ? (
              <p>No open positions.</p>
            ) : (
              <Table
                head={["Instrument", "Quantity", "Entry", "Stop", "Mark"]}
                rows={acct.positions.map((p) => [
                  p.instrument,
                  p.quantity,
                  p.entry_price,
                  p.stop_price ?? "none",
                  p.mark_price,
                ])}
              />
            )}
          </>
        )}
      </section>

      <section style={box}>
        <Heading>Stops at the venue</Heading>
        {view?.protection && view.protection.positions.length === 0 && <p>No open positions.</p>}
        {view?.protection && view.protection.positions.length > 0 && (
          <Table
            head={["Account", "Instrument", "Held", "Stops working", "Stops sent", "Status", "Doubt"]}
            rows={view.protection.positions.map((p) => [
              p.account_id,
              p.instrument,
              p.held,
              p.covered,
              p.pending,
              protectionLabel(p),
              p.doubt ?? "none",
            ])}
          />
        )}
        <p>
          The legacy account keeps its stops, but protective halt does not manage its positions.
          The table shows what the venue last told us, not a guarantee.
        </p>
      </section>

      <section style={box}>
        <Heading>PnL per strategy version</Heading>
        {view?.pnl && view.pnl.rows.length === 0 && <p>No paper fills yet.</p>}
        {view?.pnl && view.pnl.rows.length > 0 && (
          <Table
            head={["Account", "Version", "Instrument", "Open", "Avg cost", "Fees", "Realised", "Unrealised", "Net"]}
            rows={view.pnl.rows.map((r) => [
              recordLabel(r),
              r.version_id,
              r.instrument,
              r.open_quantity,
              figure(r.average_cost),
              r.fees,
              r.realised,
              figure(r.unrealised),
              figure(r.net),
            ])}
          />
        )}
        <p>
          Average cost per version and instrument. Accounts are never added together. Realised is before fees; net is realised plus
          unrealised, less fees. An open lot with no mark shows n/a, not a guess.
        </p>
      </section>

      <section style={box}>
        <Heading>Orders</Heading>
        {view?.orders && view.orders.orders.length === 0 && <p>No paper orders yet.</p>}
        {view?.orders && view.orders.orders.length > 0 && (
          <Table
            head={["#", "Account", "Role", "Instrument", "Side", "Quantity", "Filled", "Price", "State", "Updated"]}
            rows={view.orders.orders.map((o) => [
              o.id,
              recordLabel(o),
              orderRole(o),
              o.instrument,
              o.side,
              o.quantity,
              o.filled_quantity,
              orderPrice(o),
              o.reason ? `${o.state} (${o.reason})` : o.state,
              utc(o.updated_at),
            ])}
          />
        )}
      </section>

      <section style={box}>
        <Heading>Fills</Heading>
        {view?.fills && view.fills.fills.length === 0 && <p>No paper fills yet.</p>}
        {view?.fills && view.fills.fills.length > 0 && (
          <Table
            head={["Order", "Account", "Role", "Instrument", "Side", "Quantity", "Price", "Fee", "At"]}
            rows={view.fills.fills.map((f) => [
              f.order_id,
              recordLabel(f),
              fillRole(f),
              f.instrument,
              f.side,
              f.quantity,
              f.price,
              `${f.fee} ${f.fee_currency}`,
              utc(f.filled_at),
            ])}
          />
        )}
      </section>
    </main>
  );
}
