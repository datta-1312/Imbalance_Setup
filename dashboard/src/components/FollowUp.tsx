import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api";
import type { FollowupPayload, FollowupRecord, FollowupResult } from "../types";
import { CAP_LABEL, arrow, pctRaw, px } from "../format";
import { CapTag, Grade, Panel } from "./Tables";

type GroupBy = "stage" | "grade" | "direction" | "kind" | "cap" | "oi" | "time";
type Filter = (r: { kind: string; grade: string | null; display: string; cap?: string | null }) => boolean;

const STAGE_LABEL: Record<string, string> = { S1: "Surge 1 only", PULLBACK: "Pullback", ARMED: "Armed", ENTRY: "Entry" };
const GROUP_LABEL: Record<GroupBy, string> = { stage: "Stage", grade: "Grade", direction: "Direction", kind: "EQ / FUT", cap: "Cap size", oi: "OI", time: "Time" };
const RESULTS: FollowupResult[] = ["T2", "T1", "STOP", "OPEN"];
const RESULT_LABEL: Record<FollowupResult, string> = { T2: "T2", T1: "T1", STOP: "Stop", OPEN: "Open" };
const ORDER: Record<string, number> = { "Surge 1 only": 0, Pullback: 1, Armed: 2, Entry: 3, A: 0, B: 1, C: 2, Long: 0, Short: 1,
  "Large cap": 0, "Mid cap": 1, "Small cap": 2 };
const RANGES = [7, 30, 90];

function timeBucket(hhmm: string): string {
  const [h, m] = hhmm.split(":").map(Number);
  const x = h * 60 + m;
  if (x < 600) return "09:15–10:00";
  if (x < 660) return "10:00–11:00";
  if (x < 750) return "11:00–12:30";
  if (x < 840) return "12:30–14:00";
  return "14:00 onwards";
}

function groupKey(r: FollowupRecord, by: GroupBy): string {
  switch (by) {
    case "stage": return STAGE_LABEL[r.stage] ?? r.stage;
    case "grade": return r.grade ?? "–";
    case "direction": return r.direction > 0 ? "Long" : "Short";
    case "kind": return r.kind === "EQ" ? "EQ" : "FUT";
    case "cap": return r.cap ? CAP_LABEL[r.cap] : "Not in NIFTY 500";
    case "oi": return r.features.oi_reading ?? "n/a";
    case "time": return r.time ? timeBucket(r.time) : "–";
  }
}

const DAY_FMT = new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "short", timeZone: "UTC" });
const dayLabel = (iso: string) => DAY_FMT.format(new Date(`${iso}T00:00:00Z`));

const mean = (xs: number[]) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null);
const isNum = (x: number | null | undefined): x is number => x !== null && x !== undefined;

interface GroupRow {
  group: string;
  setups: number;
  measured: number;
  days: { n: number; win: number | null; avg: number | null }[];
  results: Record<FollowupResult, number>;
  mfe: number | null;
  mae: number | null;
}

function groupRow(group: string, recs: FollowupRecord[], horizon: number): GroupRow {
  const days = Array.from({ length: horizon + 1 }, (_, k) => {
    const vals = recs.map((r) => r.outcome.close_pct[k]).filter(isNum);
    return { n: vals.length, win: vals.length ? (100 * vals.filter((v) => v > 0).length) / vals.length : null, avg: mean(vals) };
  });
  const measured = recs.filter((r) => isNum(r.outcome.close_pct[0]));
  const results: Record<FollowupResult, number> = { T2: 0, T1: 0, STOP: 0, OPEN: 0 };
  measured.forEach((r) => { results[r.outcome.result] += 1; });
  return {
    group, setups: recs.length, measured: measured.length, days, results,
    mfe: mean(measured.map((r) => r.outcome.mfe_pct).filter(isNum)),
    mae: mean(measured.map((r) => r.outcome.mae_pct).filter(isNum)),
  };
}

function summarize(records: FollowupRecord[], by: GroupBy, horizon: number): GroupRow[] {
  const groups = new Map<string, FollowupRecord[]>();
  for (const r of records) {
    const k = groupKey(r, by);
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k)!.push(r);
  }
  const names = [...groups.keys()].sort((a, b) => (ORDER[a] ?? 99) - (ORDER[b] ?? 99) || a.localeCompare(b));
  return [groupRow("All", records, horizon), ...names.map((n) => groupRow(n, groups.get(n)!, horizon))];
}

function toCsv(records: FollowupRecord[], horizon: number): string {
  const ks = Array.from({ length: horizon + 1 }, (_, k) => k);
  const feats = ["s1_turnover_cr", "s1_rvol", "s1_move_pct", "s1_buy_share", "oi_reading", "oi_change_pct", "cash_fut",
    "retracement", "pullback_candles", "pullback_turnover_ratio", "pullback_sell_share", "s2_rvol", "s2_turnover_cr"];
  const head = ["date", "time", "symbol", "kind", "cap", "direction", "stage", "grade", "score", "end", "reference", "ref_price",
    "stop", "t1", "t2", ...ks.map((k) => `d${k}_close_pct`), "best_pct", "worst_pct", "first_hit", "first_hit_day", "status", ...feats];
  const cell = (v: unknown) => {
    if (v === null || v === undefined) return "";
    const s = String(v);
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const lines = records.map((r) => [r.date, r.time, r.display, r.kind, r.cap ?? "", r.direction > 0 ? "long" : "short", STAGE_LABEL[r.stage],
    r.grade, r.score, r.end_reason ?? r.end_state, r.ref.basis, r.ref.price, r.ref.stop, r.ref.t1, r.ref.t2,
    ...ks.map((k) => r.outcome.close_pct[k]), r.outcome.mfe_pct, r.outcome.mae_pct, r.outcome.result, r.outcome.result_day,
    r.status, ...feats.map((f) => r.features[f] as unknown)].map(cell).join(","));
  return [head.join(","), ...lines].join("\n");
}

const Move = ({ x, title }: { x: number | null | undefined; title?: string }) =>
  isNum(x) ? <span className={x > 0 ? "up" : x < 0 ? "down" : ""} title={title}>{pctRaw(x)}</span> : <span className="faint" title={title}>–</span>;

function DayCell({ r, k }: { r: FollowupRecord; k: number }) {
  const day = r.days[k];
  if (!day) {
    if (r.status === "complete") return <td className="faint" title={r.note ?? "not followed"}>–</td>;
    return <td className="faint" title="This session has not been measured yet">…</td>;
  }
  if (day.missing) return <td className="faint" title={`No candles for ${day.date}`}>–</td>;
  const r1 = r.outcome.close_r[k];
  return (
    <td title={`${day.date} close ${px(day.close)}${isNum(r1) ? ` (${r1 >= 0 ? "+" : ""}${r1.toFixed(2)}R)` : ""} · ${day.source} candles`}>
      <Move x={r.outcome.close_pct[k]} />
    </td>
  );
}

export function FollowUp({ pass }: { pass: Filter }) {
  const [data, setData] = useState<FollowupPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [range, setRange] = useState(30);
  const [by, setBy] = useState<GroupBy>("stage");

  const load = useCallback(() => {
    api.followup(range).then((d) => { setData(d); setError(null); }).catch((e: Error) => setError(e.message));
  }, [range]);
  useEffect(() => {
    load();
    const id = window.setInterval(load, 5 * 60 * 1000);
    return () => window.clearInterval(id);
  }, [load]);

  const horizon = data?.horizon ?? 5;
  const records = useMemo(() => (data?.records ?? []).filter((r) => pass({ kind: r.kind, grade: r.grade, display: r.display, cap: r.cap })), [data, pass]);
  const rows = useMemo(() => summarize(records, by, horizon), [records, by, horizon]);
  const cols = [...new Set([0, 1, 3, horizon])].filter((k) => k <= horizon).sort((a, b) => a - b);
  const allDays = Array.from({ length: horizon + 1 }, (_, k) => k);

  const download = () => {
    const blob = new Blob(["﻿" + toCsv(records, horizon)], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `followup-${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  };

  if (error) return <div className="notice">Could not load the follow-up: {error}</div>;
  if (!data) return <div className="notice">Loading the follow-up…</div>;
  if (!data.enabled) return <div className="notice">Follow-up is turned off (followup.enabled in the configuration).</div>;

  return (
    <div className="followup">
      <p className="fu-intro">
        Every screened setup is followed on its signal day (D0) and the next {horizon} trading days. Moves are in the
        setup's direction from the entry price, or from the Surge 1 close when it never reached an entry; a win is a close
        beyond that price. First hit is the first of the stop, T1 and T2 to be reached. Updated after each session.
      </p>
      <div className="fu-controls">
        <div className="seg" role="group" aria-label="Signal days">
          {RANGES.map((d) => <button key={d} className={range === d ? "on" : ""} onClick={() => setRange(d)}>Last {d} days</button>)}
        </div>
        <div className="seg" role="group" aria-label="Group by">
          {(Object.keys(GROUP_LABEL) as GroupBy[]).map((g) => (
            <button key={g} className={by === g ? "on" : ""} onClick={() => setBy(g)}>{GROUP_LABEL[g]}</button>
          ))}
        </div>
        <span className="spacer" />
        <button className="btn" onClick={load}>Refresh</button>
        <button className="btn" onClick={download} disabled={!records.length}>Download CSV</button>
      </div>

      <Panel title={`How the screened setups did, by ${GROUP_LABEL[by].toLowerCase()}`} tag="Summary" count={records.length}>
        {!records.length ? (
          <div className="empty">
            No screened setups in this period yet. They appear after a live session in which the screener confirmed a
            Surge 1, and fill in over the next {horizon} trading days.
          </div>
        ) : (
          <div className="table-wrap">
            <table className="fu-summary">
              <thead><tr>
                <th>{GROUP_LABEL[by]}</th><th>Setups</th>
                {cols.map((k) => <th key={k} title={`Share closing beyond the reference on D${k}, and the average move`}>D{k} win · avg</th>)}
                <th title="Which level was reached first">First hit: T2 · T1 · Stop · Open</th>
                <th title="Average best move in the setup's direction">Best</th>
                <th title="Average worst move against it">Worst</th>
              </tr></thead>
              <tbody>
                {rows.map((g) => (
                  <tr key={g.group} className={`static${g.group === "All" ? " total" : ""}`}>
                    <td>{g.group}</td>
                    <td>{g.setups}</td>
                    {cols.map((k) => {
                      const d = g.days[k];
                      return (
                        <td key={k} title={`${d.n} setups measured on D${k}`}>
                          {d.n ? <>{d.win!.toFixed(0)}% · <Move x={d.avg} /></> : <span className="faint">–</span>}
                        </td>
                      );
                    })}
                    <td title={`${g.measured} setups measured`}>
                      {g.measured ? RESULTS.map((x) => `${Math.round((100 * g.results[x]) / g.measured)}%`).join(" · ") : <span className="faint">–</span>}
                    </td>
                    <td><Move x={g.mfe} /></td>
                    <td><Move x={g.mae} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {records.length > 0 && (
        <Panel title="Screened setups" tag="Detail" count={records.length}>
          <div className="table-wrap tall">
            <table>
              <thead><tr>
                <th>Symbol</th><th>Date</th><th>Time</th><th className="l">Stage</th><th>Grade</th><th title="Entry price, or the Surge 1 close">Reference</th>
                {allDays.map((k) => <th key={k}>D{k}</th>)}
                <th>Best</th><th>Worst</th><th className="l">First hit</th><th>Days</th>
              </tr></thead>
              <tbody>
                {records.map((r) => {
                  const measured = r.days.filter(Boolean).length;
                  const res = r.outcome.result;
                  return (
                    <tr key={r.id} className="static">
                      <td className="sym">
                        <span className={`arr ${r.direction > 0 ? "up" : "down"}`}>{arrow(r.direction)}</span>
                        {r.display.replace(/ FUT(-NEXT)?$/, "")} <span className="kind">{r.kind === "EQ" ? "EQ" : "FUT"}</span><CapTag cap={r.cap} />
                      </td>
                      <td>{dayLabel(r.date)}</td>
                      <td>{r.time}</td>
                      <td className="l" title={r.end_reason ? `ended: ${r.end_reason.replace(/_/g, " ")}` : undefined}>
                        {STAGE_LABEL[r.stage]}{r.suppressed && <span className="chip warn" title={r.suppressed}>suppressed</span>}
                      </td>
                      <td><Grade g={r.grade} s={r.score} /></td>
                      <td title={r.ref.basis === "entry" ? "entry price" : "Surge 1 close"}>
                        {px(r.ref.price)} <span className="faint">{r.ref.basis === "entry" ? "entry" : "S1"}</span>
                      </td>
                      {allDays.map((k) => <DayCell key={k} r={r} k={k} />)}
                      <td><Move x={r.outcome.mfe_pct} /></td>
                      <td><Move x={r.outcome.mae_pct} /></td>
                      <td className="l">
                        {measured ? (
                          <span className={`result ${res}`} title={r.outcome.ambiguous ? "the stop and a target fell inside one candle; the stop is counted first" : undefined}>
                            {RESULT_LABEL[res]}{r.outcome.result_day !== null ? ` · D${r.outcome.result_day}` : ""}{r.outcome.ambiguous ? "*" : ""}
                          </span>
                        ) : <span className="faint">–</span>}
                      </td>
                      <td title={r.note ?? (r.status === "complete" ? "complete" : "still being followed")}>
                        {measured}/{horizon + 1}{r.status === "complete" ? " ✓" : ""}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </Panel>
      )}
    </div>
  );
}
