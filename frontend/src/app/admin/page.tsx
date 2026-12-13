"use client";

import { AlertTriangle, CircleDot, Pause, Play } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { LimitBars, MinuteChart } from "@/components/admin/MinuteChart";
import { type Point, Sparkline } from "@/components/admin/Sparkline";
import { UserTable } from "@/components/admin/UserTable";
import { PageShell } from "@/components/PageShell";
import { GatewayError } from "@/lib/errors";
import { RequireAuth, useInferno } from "@/lib/session";
import type { AdminStats, PoolLive } from "@/lib/types";

const POLL_MS = 2000;
const HISTORY = 90; // polls kept for the sparklines (3 minutes)

export default function AdminPage() {
  return (
    <RequireAuth admin>
      <Admin />
    </RequireAuth>
  );
}

interface Sample {
  t: number;
  busy: number | null;
  queued: number | null;
  inFlight: number | null;
}

function Admin() {
  const { api, goLogin } = useInferno();
  const [stats, setStats] = useState<AdminStats | null>(null);
  const [history, setHistory] = useState<Sample[]>([]);
  const [error, setError] = useState<GatewayError | null>(null);
  const [lastOk, setLastOk] = useState<number | null>(null);
  const [paused, setPaused] = useState(false);
  const [, tick] = useState(0);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const poll = useCallback(async () => {
    try {
      const s = await api.adminStats();
      setStats(s);
      setError(null);
      setLastOk(Date.now());
      setHistory((h) => [...h, { t: Date.now(), busy: s.live.slots_busy, queued: s.live.requests_queued, inFlight: s.live.in_flight }].slice(-HISTORY));
    } catch (e) {
      if (e instanceof GatewayError && e.kind === "unauthorized") return goLogin("expired");
      if (e instanceof GatewayError) setError(e);
    }
  }, [api, goLogin]);

  useEffect(() => {
    if (paused) return;
    let alive = true;
    const loop = async () => {
      if (document.visibilityState === "visible") await poll();
      if (alive) timer.current = setTimeout(loop, POLL_MS);
    };
    void loop();
    return () => {
      alive = false;
      if (timer.current) clearTimeout(timer.current);
    };
  }, [paused, poll]);

  useEffect(() => {
    const t = setInterval(() => tick((x) => x + 1), 1000);
    return () => clearInterval(t);
  }, []);

  const staleS = lastOk ? Math.round((Date.now() - lastOk) / 1000) : null;
  const series = (k: keyof Omit<Sample, "t">): Point[] => history.map((h) => ({ t: h.t, v: h[k] }));
  // Phase 6: more than one model pool -> the tiles are the fast pool's, plus a per-pool table.
  const multiPool = Object.keys(stats?.live.pools ?? {}).length > 1;

  const live = (
    <button
      onClick={() => setPaused((p) => !p)}
      className="flex h-8 items-center gap-2 rounded-md px-2 text-sm text-muted hover:bg-paper-2 hover:text-ink"
      aria-label={paused ? "Resume live updates" : "Pause live updates"}
    >
      {paused ? <Play className="h-3.5 w-3.5" aria-hidden /> : <Pause className="h-3.5 w-3.5" aria-hidden />}
      <span className="flex items-center gap-1.5">
        <span className={`h-1.5 w-1.5 rounded-full ${paused ? "bg-field" : error ? "bg-danger" : "bg-ok"}`} aria-hidden />
        {paused ? "Paused" : `Live, every ${POLL_MS / 1000}s`}
      </span>
    </button>
  );

  return (
    <PageShell title="Control room" wide right={live}>
      <p className="mt-2 max-w-2xl text-base text-muted">
        The inference tier right now, and who used it in the last {stats?.window_min ?? 15} minutes.
      </p>

      {error && (
        <Banner>
          Couldn&rsquo;t refresh ({error.status || "network"}{error.code ? ` ${error.code}` : ""}).
          {staleS !== null ? ` Showing data from ${staleS}s ago.` : ""} Retrying every {POLL_MS / 1000}s.
        </Banner>
      )}
      {stats && !stats.stats_available && (
        <Banner>
          {stats.stats_enabled
            ? "History is unavailable (Redis is degraded): live gauges still update, per-minute counts and users are paused."
            : "History is turned off on this deployment (admin_stats_enabled=false). Live gauges only."}
        </Banner>
      )}

      {!stats ? (
        <TilesSkeleton />
      ) : (
        <>
          <div className="mt-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <Tile label={multiPool ? "Slots busy (Fast)" : "Slots busy"} testid="tile-slots" value={stats.live.inference_up ? `${stats.live.slots_busy ?? 0}` : "down"} of={stats.live.inference_up ? stats.live.slots_total : undefined} danger={!stats.live.inference_up}>
              <SlotGrid busy={stats.live.slots_busy ?? 0} total={stats.live.slots_total} up={stats.live.inference_up} />
              <Sparkline points={series("busy")} ceiling={stats.live.slots_total} label="Slots busy" />
            </Tile>
            <Tile label="Queued in llama-server" testid="tile-queued" value={`${stats.live.requests_queued ?? 0}`} hint="Should stay 0: admission rejects instead of queueing.">
              <Sparkline points={series("queued")} label="Requests queued" />
            </Tile>
            <Tile label="In flight (gateway)" testid="tile-inflight" value={`${stats.live.in_flight ?? "?"}`} of={stats.live.admission_limit}>
              <Sparkline points={series("inFlight")} ceiling={stats.live.admission_limit} label="In flight" />
            </Tile>
            <Tile label={`Last ${stats.window_min} min`} testid="tile-window" value={`${stats.totals?.admitted ?? 0}`} unit="admitted">
              <dl className="num mt-1 grid grid-cols-2 gap-y-1 text-xs">
                <dt className="text-muted">429s</dt>
                <dd className="text-right text-danger">{Object.values(stats.totals?.rejected ?? {}).reduce((a, b) => a + b, 0)}</dd>
                <dt className="text-muted">tokens in</dt>
                <dd className="text-right">{(stats.totals?.input_tokens ?? 0).toLocaleString()}</dd>
                <dt className="text-muted">tokens out</dt>
                <dd className="text-right">{(stats.totals?.output_tokens ?? 0).toLocaleString()}</dd>
              </dl>
              <p className="mt-2 flex items-center gap-1 text-xs text-muted">
                <CircleDot className={`h-3 w-3 ${stats.live.redis_degraded ? "text-danger" : "text-ok"}`} aria-hidden />
                Redis {stats.live.redis_degraded ? "degraded" : "healthy"}
              </p>
            </Tile>
          </div>

          {multiPool && stats.live.pools && (
            <div className="mt-6">
              <Card title="Model pools" sub="Each pool is its own llama-server; admission is per pool.">
                <PoolTable pools={stats.live.pools} />
              </Card>
            </div>
          )}

          <div className="mt-6 grid gap-4 lg:grid-cols-[1fr_300px]">
            <Card title="Requests per minute" sub="Admitted vs rejected with 429">
              <MinuteChart minutes={stats.minutes} />
            </Card>
            <Card title="429s by limit" sub={`Last ${stats.window_min} minutes`}>
              <LimitBars rejected={stats.totals?.rejected ?? {}} />
              <p className="mt-4 text-xs text-muted">
                Per-user limits protect fairness; &ldquo;overloaded&rdquo; is global admission protecting the slots.
              </p>
            </Card>
          </div>

          <div className="mt-6">
            <Card title="Usage by user" sub={`Last ${stats.window_min} minutes, busiest first`}>
              <UserTable rows={stats.users} total={stats.users_total} />
            </Card>
          </div>
        </>
      )}
    </PageShell>
  );
}

function Banner({ children }: { children: React.ReactNode }) {
  return (
    <div role="status" className="mt-6 flex items-start gap-2 rounded-xl border border-line px-4 py-3 text-base text-ink-2">
      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-muted" aria-hidden />
      <span>{children}</span>
    </div>
  );
}

function Card({ title, sub, children }: { title: string; sub?: string; children: React.ReactNode }) {
  return (
    <section className="rounded-xl border border-line bg-card p-4 sm:p-6">
      <h2 className="text-base font-medium">{title}</h2>
      {sub && <p className="mb-4 text-sm text-muted">{sub}</p>}
      {children}
    </section>
  );
}

const POOL_NAMES: Record<string, string> = { fast: "Fast", smart: "Smart" };

/** Phase 6: one row per model pool (live gauges, health). */
function PoolTable({ pools }: { pools: Record<string, PoolLive> }) {
  return (
    <table className="num w-full text-sm" data-testid="pool-table">
      <thead>
        <tr className="text-left text-xs text-muted">
          <th className="py-1 font-normal">Pool</th>
          <th className="py-1 font-normal">Slots busy</th>
          <th className="py-1 text-right font-normal">Queued</th>
          <th className="py-1 text-right font-normal">In flight</th>
          <th className="py-1 text-right font-normal">Status</th>
        </tr>
      </thead>
      <tbody>
        {Object.entries(pools).map(([name, p]) => {
          const up = p.inference_up && p.healthy;
          return (
            <tr key={name} className="border-t border-line" data-testid={`pool-row-${name}`}>
              <td className="py-2">{POOL_NAMES[name] ?? name}</td>
              <td className="py-2">
                <span className="mr-3">{up ? `${p.slots_busy ?? 0} / ${p.slots_total}` : "-"}</span>
                <span className="inline-block align-middle">
                  <SlotGrid busy={p.slots_busy ?? 0} total={p.slots_total} up={up} />
                </span>
              </td>
              <td className="py-2 text-right">{p.requests_queued ?? 0}</td>
              <td className="py-2 text-right">
                {p.in_flight ?? "?"} / {p.admission_limit}
              </td>
              <td className={`py-2 text-right ${up ? "text-ok" : "text-danger"}`}>{up ? "up" : "down"}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function Tile({ label, value, of, unit, hint, danger, testid, children }: {
  label: string; value: string; of?: number; unit?: string; hint?: string; danger?: boolean; testid: string; children?: React.ReactNode;
}) {
  return (
    <section className="flex flex-col rounded-xl border border-line bg-card p-4" data-testid={testid}>
      <h2 className="text-sm text-muted">{label}</h2>
      <p className={`num mt-2 text-2xl ${danger ? "text-danger" : "text-ink"}`}>
        {value}
        {of !== undefined && <span className="text-base text-muted"> / {of}</span>}
        {unit && <span className="ml-2 text-sm text-muted">{unit}</span>}
      </p>
      {hint && <p className="mt-1 text-xs text-muted">{hint}</p>}
      <div className="mt-auto pt-4">{children}</div>
    </section>
  );
}

/** One square per llama-server slot, lit while it is generating. */
function SlotGrid({ busy, total, up }: { busy: number; total: number; up: boolean }) {
  return (
    <div className="mb-3 flex flex-wrap gap-1" role="img" aria-label={up ? `${busy} of ${total} slots busy` : "Inference is down"}>
      {Array.from({ length: total }, (_, i) => (
        <span key={i} className={`h-3 w-3 rounded-sm ${!up ? "border border-danger" : i < busy ? "bg-ink-2" : "border border-field"}`} />
      ))}
    </div>
  );
}

function TilesSkeleton() {
  return (
    <div className="mt-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4" aria-label="Loading">
      {[0, 1, 2, 3].map((i) => <div key={i} className="h-40 rounded-xl bg-line/50" />)}
    </div>
  );
}
