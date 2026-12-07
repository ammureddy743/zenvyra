"use client";

import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  KeyRound,
  Layers3,
  Lock,
  LogOut,
  RefreshCw,
  Shield,
  UserCheck,
  Users,
} from "lucide-react";
import { useAuth } from "./AuthContext";

const ADMIN_SESSION_KEY = "zenvyra-admin-key";

const API_BASE =
  process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "") || "http://localhost:8000";

interface ToolMetric {
  tool_id: string;
  total_runs: number;
  successful_runs: number;
  error_count: number;
  avg_processing_ms: number;
}

interface RecentError {
  tool_id: string;
  error_message: string;
  created_at: string;
}

interface LoginEvent {
  email: string;
  event_type: string;
  status: string;
  message: string;
  created_at: string;
}

interface AdminMetricsResponse {
  source: string;
  total_users: number | null;
  total_runs: number;
  total_errors: number;
  tools: ToolMetric[];
  recent_errors: RecentError[];
  recent_logins?: LoginEvent[];
  queue_depths?: {
    background_removal: QueueMetric;
    background_generation: QueueMetric;
  };
  credit_balances?: {
    remaining: number;
    users_at_zero: number;
    users_counted: number;
  } | null;
}

interface QueueMetric {
  queued: number;
  active: number;
  capacity: number;
}

export function AdminDashboard() {
  const { user } = useAuth();
  const [adminKey, setAdminKey] = useState<string>("");
  const [keyInput, setKeyInput] = useState<string>("");
  const [authorized, setAuthorized] = useState<boolean>(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [verifying, setVerifying] = useState<boolean>(false);
  const [metrics, setMetrics] = useState<AdminMetricsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);

  const loadMetrics = useCallback(async (activeKey: string) => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch(`${API_BASE}/api/v1/admin/metrics`, {
        cache: "no-store",
        headers: {
          ...(activeKey ? { "X-Admin-Key": activeKey } : {}),
          ...(user?.email ? { "X-Admin-Email": user.email } : {}),
        },
      });
      if (res.status === 403) {
        setAuthorized(false);
        return;
      }
      if (!res.ok) throw new Error(`Backend returned ${res.status}`);
      const data = (await res.json()) as AdminMetricsResponse;
      setMetrics(data);
      setLastUpdated(new Date());
      setAuthorized(true);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not load admin metrics."
      );
    } finally {
      setLoading(false);
    }
  }, [user?.email]);

  useEffect(() => {
    const saved = sessionStorage.getItem(ADMIN_SESSION_KEY) || "";
    if (saved) {
      setAdminKey(saved);
      void loadMetrics(saved);
    } else if (user?.email) {
      void loadMetrics("");
    }
  }, [loadMetrics, user?.email]);

  useEffect(() => {
    if (!authorized) return;
    const timer = window.setInterval(() => {
      void loadMetrics(adminKey);
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [adminKey, authorized, loadMetrics]);

  const handleDeveloperUnlock = async (e: React.FormEvent) => {
    e.preventDefault();
    setVerifying(true);
    setAuthError(null);
    try {
      const res = await fetch(`${API_BASE}/api/v1/admin/verify`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          admin_key: keyInput.trim(),
          admin_email: user?.email || "",
        }),
      });
      if (!res.ok) {
        setAuthError("Invalid developer key. This page is restricted to admins/developers only.");
        return;
      }
      const clean = keyInput.trim();
      sessionStorage.setItem(ADMIN_SESSION_KEY, clean);
      setAdminKey(clean);
      setAuthorized(true);
      await loadMetrics(clean);
    } catch {
      setAuthError("Unable to verify developer key with backend.");
    } finally {
      setVerifying(false);
    }
  };

  const maxRuns = Math.max(
    1,
    ...(metrics?.tools.map((t) => t.total_runs) ?? [1])
  );

  if (!authorized) {
    return (
      <div className="mx-auto max-w-md px-4 py-16">
        <div className="rounded-3xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-7 sm:p-8 shadow-xl space-y-5">
          <div className="mx-auto flex h-14 w-14 items-center justify-center rounded-2xl bg-rose-500/10 text-rose-600 dark:text-rose-400">
            <Lock className="h-7 w-7" />
          </div>
          <div className="text-center space-y-1.5">
            <h1 className="text-xl font-bold tracking-tight">Developer &amp; Admin Only</h1>
            <p className="text-xs text-zinc-600 dark:text-zinc-400">
              Regular user accounts cannot view this page. Enter the developer access key to unlock platform metrics and login logs.
            </p>
          </div>

          {authError && (
            <div className="rounded-xl border border-rose-300 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/30 p-3 text-xs text-rose-700 dark:text-rose-200">
              {authError}
            </div>
          )}

          <form onSubmit={handleDeveloperUnlock} className="space-y-3">
            <div>
              <label className="block text-xs font-medium mb-1">Developer Access Key</label>
              <div className="relative">
                <KeyRound className="h-4 w-4 text-zinc-400 absolute left-3 top-1/2 -translate-y-1/2" />
                <input
                  type="password"
                  required
                  value={keyInput}
                  onChange={(e) => setKeyInput(e.target.value)}
                  placeholder="Enter developer key"
                  className="w-full rounded-xl border border-zinc-200 dark:border-zinc-800 bg-transparent pl-9 pr-3 py-2.5 text-sm outline-none focus:border-violet-500"
                />
              </div>
            </div>
            <button
              type="submit"
              disabled={verifying}
              className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-gradient-to-r from-violet-600 to-indigo-600 px-5 py-2.5 text-sm font-semibold text-white shadow-sm hover:opacity-95 disabled:opacity-50"
            >
              <Shield className="h-4 w-4" />
              {verifying ? "Verifying..." : "Unlock Admin Dashboard"}
            </button>
          </form>
        </div>
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-7xl px-4 py-8 sm:px-6 lg:px-8 space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="inline-flex items-center gap-1.5 rounded-full border border-violet-200 dark:border-violet-900/60 bg-violet-50 dark:bg-violet-950/40 px-3 py-1 text-xs font-medium text-violet-700 dark:text-violet-300 mb-2">
            <Shield className="h-3.5 w-3.5" />
            Admin Dashboard
          </div>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight">
            Zenvyra Platform Metrics
          </h1>
          <p className="text-sm text-zinc-600 dark:text-zinc-400 mt-1">
            Monitor total users, usage per AI tool, and error logs.
            {user ? ` Signed in as ${user.email}.` : ""}
          </p>
        </div>

        <div className="flex items-center gap-2">
          <span className="hidden text-[11px] text-zinc-500 sm:inline">
            {lastUpdated ? `Updated ${lastUpdated.toLocaleTimeString()}` : "Waiting for metrics"}
          </span>
          <button
            type="button"
            onClick={() => loadMetrics(adminKey)}
            disabled={loading}
            className="inline-flex items-center gap-1.5 rounded-xl border border-zinc-200 dark:border-zinc-800 px-3.5 py-2 text-xs font-semibold hover:bg-zinc-100 dark:hover:bg-zinc-900 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </button>
          <button
            type="button"
            onClick={() => {
              sessionStorage.removeItem(ADMIN_SESSION_KEY);
              setAdminKey("");
              setAuthorized(false);
            }}
            className="inline-flex items-center gap-1.5 rounded-xl border border-zinc-200 dark:border-zinc-800 px-3 py-2 text-xs font-semibold text-rose-600 dark:text-rose-400 hover:bg-rose-50 dark:hover:bg-rose-950/30"
          >
            <LogOut className="h-3.5 w-3.5" />
            Lock
          </button>
        </div>
      </div>

      {error && (
        <div className="flex items-start gap-3 rounded-xl border border-rose-300 dark:border-rose-800 bg-rose-50 dark:bg-rose-950/30 p-4 text-sm text-rose-800 dark:text-rose-200">
          <AlertTriangle className="h-5 w-5 shrink-0 text-rose-500 mt-0.5" />
          <div>
            <p className="font-semibold">Unable to fetch metrics</p>
            <p className="text-xs mt-0.5">{error}</p>
          </div>
        </div>
      )}

      {/* Summary Cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <div className="rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-5">
          <div className="flex items-center justify-between text-xs font-medium text-zinc-500">
            <span>Total Users</span>
            <Users className="h-4 w-4 text-violet-500" />
          </div>
          <div className="mt-2 text-3xl font-bold">
            {metrics?.total_users !== null && metrics?.total_users !== undefined
              ? metrics.total_users
              : "—"}
          </div>
          <p className="mt-1 text-[11px] text-zinc-500">
            {metrics?.source.includes("supabase")
              ? "Synced from Supabase profiles"
              : "Unique registered emails"}
          </p>
        </div>

        <div className="rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-5">
          <div className="flex items-center justify-between text-xs font-medium text-zinc-500">
            <span>Total AI Tool Runs</span>
            <Activity className="h-4 w-4 text-emerald-500" />
          </div>
          <div className="mt-2 text-3xl font-bold">
            {metrics?.total_runs ?? 0}
          </div>
          <p className="mt-1 text-[11px] text-zinc-500">
            Source: {metrics?.source ?? "loading..."}
          </p>
        </div>

        <div className="rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-5">
          <div className="flex items-center justify-between text-xs font-medium text-zinc-500">
            <span>Total Errors</span>
            <AlertTriangle className="h-4 w-4 text-rose-500" />
          </div>
          <div className="mt-2 text-3xl font-bold">
            {metrics?.total_errors ?? 0}
          </div>
          <p className="mt-1 text-[11px] text-zinc-500">
            HTTP 5xx &amp; failed processing jobs
          </p>
        </div>
      </div>

      <section className="grid grid-cols-1 gap-4 lg:grid-cols-3" aria-label="Live workload and credit metrics">
        {([
          ["Background removal", metrics?.queue_depths?.background_removal],
          ["AI background generation", metrics?.queue_depths?.background_generation],
        ] as const).map(([label, queue]) => (
          <div key={label} className="rounded-2xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900">
            <div className="flex items-center justify-between text-xs font-medium text-zinc-500">
              <span>{label} queue</span>
              <Layers3 className="h-4 w-4 text-cyan-500" />
            </div>
            <div className="mt-3 flex items-baseline gap-2">
              <span className="text-3xl font-bold">{queue?.active ?? "—"}</span>
              <span className="text-xs text-zinc-500">active / {queue?.capacity ?? "—"} capacity</span>
            </div>
            <p className="mt-1 text-xs text-zinc-500">{queue?.queued ?? "—"} waiting · current backend instance</p>
            <div className="mt-4 h-2 overflow-hidden rounded-full bg-zinc-100 dark:bg-zinc-800" aria-label={`${label} queue capacity usage`}>
              <div
                className={`h-full rounded-full transition-[width] duration-500 ${queue && queue.capacity > 0 && (queue.active + queue.queued) / queue.capacity >= 0.8 ? "bg-amber-500" : "bg-gradient-to-r from-violet-500 to-cyan-500"}`}
                style={{ width: `${queue?.capacity ? Math.min(100, ((queue.active + queue.queued) / queue.capacity) * 100) : 0}%` }}
              />
            </div>
            <p className="mt-1 text-right text-[10px] text-zinc-400">{queue?.capacity ? Math.round(((queue.active + queue.queued) / queue.capacity) * 100) : 0}% capacity used</p>
          </div>
        ))}
        <div className="rounded-2xl border border-zinc-200 bg-white p-5 dark:border-zinc-800 dark:bg-zinc-900">
          <div className="flex items-center justify-between text-xs font-medium text-zinc-500">
            <span>Daily credit balances</span>
            <Activity className="h-4 w-4 text-amber-500" />
          </div>
          {metrics?.credit_balances ? (
            <>
              <div className="mt-3 text-3xl font-bold">{metrics.credit_balances.remaining}</div>
              <p className="mt-1 text-xs text-zinc-500">credits remaining across {metrics.credit_balances.users_counted} profiles</p>
              <p className="mt-1 text-xs text-zinc-500">{metrics.credit_balances.users_at_zero} profiles at zero credits</p>
            </>
          ) : (
            <p className="mt-3 text-xs text-zinc-500">Credit totals appear after the admin metrics view is deployed and Supabase is connected.</p>
          )}
        </div>
      </section>

      {/* Usage per Tool */}
      <div className="rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-6">
        <div className="flex items-center gap-2 mb-4">
          <BarChart3 className="h-4 w-4 text-violet-500" />
          <h2 className="text-base font-semibold">Usage per Tool</h2>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-zinc-200 dark:border-zinc-800 text-xs text-zinc-500">
                <th className="py-2.5 pr-4 font-medium">Tool</th>
                <th className="py-2.5 px-4 font-medium">Runs</th>
                <th className="py-2.5 px-4 font-medium">Success</th>
                <th className="py-2.5 px-4 font-medium">Errors</th>
                <th className="py-2.5 px-4 font-medium">Avg Time</th>
                <th className="py-2.5 pl-4 font-medium w-40">Share</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-zinc-100 dark:divide-zinc-800/70">
              {(metrics?.tools ?? []).map((row) => {
                const pct = Math.round((row.total_runs / maxRuns) * 100);
                return (
                  <tr key={row.tool_id}>
                    <td className="py-3 pr-4 font-medium capitalize">
                      {row.tool_id.replace("-", " ")}
                    </td>
                    <td className="py-3 px-4 font-mono">{row.total_runs}</td>
                    <td className="py-3 px-4 font-mono text-emerald-600 dark:text-emerald-400">
                      {row.successful_runs}
                    </td>
                    <td className="py-3 px-4 font-mono text-rose-600 dark:text-rose-400">
                      {row.error_count}
                    </td>
                    <td className="py-3 px-4 font-mono text-zinc-500">
                      {row.avg_processing_ms ? `${row.avg_processing_ms}ms` : "—"}
                    </td>
                    <td className="py-3 pl-4">
                      <div className="h-2 w-full rounded-full bg-zinc-100 dark:bg-zinc-800 overflow-hidden">
                        <div
                          className="h-full rounded-full bg-gradient-to-r from-violet-600 to-cyan-500"
                          style={{ width: `${pct}%` }}
                        />
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      {/* User Logins & One-Time Gmail Activity */}
      <div className="rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-6">
        <div className="flex items-center justify-between gap-2 mb-3">
          <div className="flex items-center gap-2">
            <UserCheck className="h-4 w-4 text-violet-500" />
            <h2 className="text-base font-semibold">User Logins &amp; Gmail Activity</h2>
          </div>
          <span className="text-[11px] text-zinc-500">One-time Gmail enforcement active</span>
        </div>

        {!metrics?.recent_logins?.length ? (
          <p className="text-xs text-zinc-500">No login or signup events recorded yet.</p>
        ) : (
          <div className="space-y-2">
            {metrics.recent_logins.map((ev, i) => {
              const isIssue = ev.status === "blocked" || ev.status === "error";
              return (
                <div
                  key={`${ev.email}-${i}`}
                  className={`flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3.5 py-2.5 text-xs ${
                    isIssue
                      ? "border-amber-200 dark:border-amber-900/60 bg-amber-50/50 dark:bg-amber-950/20"
                      : "border-zinc-200 dark:border-zinc-800 bg-zinc-50/60 dark:bg-zinc-950/40"
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold">{ev.email}</span>
                    <span className="rounded-full bg-zinc-200/80 dark:bg-zinc-800 px-2 py-0.5 text-[10px] uppercase font-medium">
                      {ev.event_type}
                    </span>
                    <span
                      className={`rounded-full px-2 py-0.5 text-[10px] uppercase font-semibold ${
                        ev.status === "allowed"
                          ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                          : "bg-rose-500/15 text-rose-600 dark:text-rose-400"
                      }`}
                    >
                      {ev.status}
                    </span>
                    {ev.message && (
                      <span className="text-zinc-600 dark:text-zinc-400">{ev.message}</span>
                    )}
                  </div>
                  <span className="font-mono text-[11px] text-zinc-500">
                    {new Date(ev.created_at).toLocaleString()}
                  </span>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Recent Errors */}
      <div className="rounded-2xl border border-zinc-200 dark:border-zinc-800 bg-white dark:bg-zinc-900 p-6">
        <h2 className="text-base font-semibold mb-3">Recent Errors</h2>
        {!metrics?.recent_errors.length ? (
          <p className="text-xs text-zinc-500">No errors recorded.</p>
        ) : (
          <div className="space-y-2">
            {metrics.recent_errors.map((err, i) => (
              <div
                key={`${err.tool_id}-${i}`}
                className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-rose-200 dark:border-rose-900/60 bg-rose-50/50 dark:bg-rose-950/20 px-3.5 py-2.5 text-xs"
              >
                <div>
                  <span className="font-semibold capitalize mr-2">
                    {err.tool_id.replace("-", " ")}:
                  </span>
                  <span className="text-rose-700 dark:text-rose-300">
                    {err.error_message}
                  </span>
                </div>
                <span className="font-mono text-[11px] text-zinc-500">
                  {new Date(err.created_at).toLocaleString()}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
