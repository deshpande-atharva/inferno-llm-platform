"use client";

import { Cpu, LogOut, Sparkles } from "lucide-react";
import { useEffect, useState } from "react";
import { PageShell, Section } from "@/components/PageShell";
import { SHORTCUTS } from "@/components/ShortcutsDialog";
import { UsageDetails, useLiveUsage } from "@/components/UsageMeter";
import { RequireAuth, useInferno } from "@/lib/session";
import { effectiveMaxTokens, useSettings } from "@/lib/settings";
import { type ThemeChoice, getTheme, setTheme } from "@/lib/theme";

export default function SettingsPage() {
  return (
    <RequireAuth>
      <Settings />
    </RequireAuth>
  );
}

/** Decode speed measured on the reference machine (results/local-hardened): ~18 tok/s. */
const TOKENS_PER_SECOND = 18;

function Settings() {
  const { me, usage, auth, signOut } = useInferno();
  const [s, update] = useSettings();
  const live = useLiveUsage(usage);
  const [theme, setThemeState] = useState<ThemeChoice>("system");
  useEffect(() => setThemeState(getTheme()), []);
  if (!me) return null;

  const cap = me.caps.max_output_tokens;
  const value = effectiveMaxTokens(s, cap);
  const session = auth.session();
  const smart = me.models.find((m) => m.id === "smart");
  const presets = [
    { label: "Short", v: 128 },
    { label: "Medium", v: 256 },
    { label: "Longest", v: cap },
  ].filter((p, i, a) => p.v <= cap && a.findIndex((q) => q.v === p.v) === i);

  return (
    <PageShell title="Settings" kicker="Preferences">
      <p className="mt-3 max-w-xl text-[15px] text-ink-2">
        Saved in this browser. Your conversations live on the server and follow you anywhere you sign in.
      </p>

      <div className="mt-8">
        <Section title="Model" hint="Which model pool answers. Both run on infrastructure we operate.">
          <div className="grid gap-3 sm:grid-cols-2" role="radiogroup" aria-label="Model">
            <ModelCard
              icon={Cpu}
              name="Fast"
              detail="Qwen3.5 2B, quantized, on CPU. Quick for everyday questions."
              selected={s.model === "fast"}
              onSelect={() => update({ model: "fast" })}
            />
            <ModelCard
              icon={Sparkles}
              name="Smart"
              detail="A larger model on the GPU pool, for harder problems."
              selected={s.model === "smart"}
              disabled={!smart?.available}
              badge={smart?.available ? undefined : "Coming with the GPU pool"}
              onSelect={() => update({ model: "smart" })}
            />
          </div>
        </Section>

        <Section
          title="Answer length"
          hint={
            <>
              The most tokens one answer may use (max_tokens). This deployment allows up to{" "}
              <span className="num">{cap}</span>.
            </>
          }
        >
          <div className="rounded-xl border border-line bg-card p-5">
            <div className="flex items-baseline justify-between">
              <label htmlFor="max-tokens" className="text-sm font-medium">
                Max tokens per answer
              </label>
              <span className="num text-2xl font-semibold" data-testid="max-tokens-value">
                {value}
              </span>
            </div>
            <input
              id="max-tokens"
              type="range"
              min={16}
              max={cap}
              step={16}
              value={value}
              onChange={(e) => update({ maxTokens: Number(e.target.value) })}
              className="mt-4 w-full accent-[var(--ember)]"
              aria-describedby="max-tokens-hint"
            />
            <div className="num mt-1 flex justify-between text-[11px] text-muted">
              <span>16</span>
              <span>{cap}</span>
            </div>
            <div className="mt-4 flex flex-wrap gap-2">
              {presets.map((p) => (
                <button
                  key={p.label}
                  onClick={() => update({ maxTokens: p.v })}
                  className={`rounded-full border px-3 py-1 text-xs transition ${
                    value === p.v ? "border-ink bg-ink text-paper" : "border-line-strong hover:border-ink-2"
                  }`}
                >
                  {p.label} <span className="num opacity-70">{p.v}</span>
                </button>
              ))}
            </div>
            <p id="max-tokens-hint" className="mt-4 text-[13px] leading-relaxed text-muted">
              About <span className="num text-ink-2">{Math.round(value * 0.75)}</span> words, roughly{" "}
              <span className="num text-ink-2">{Math.max(1, Math.round(value / TOKENS_PER_SECOND))} s</span> of
              streaming when a slot is free. Answers that reach the limit are marked <em>Cut at max_tokens</em>.
              {s.maxTokens > cap && " Your saved value is above this deployment's cap, so the cap is used."}
            </p>
          </div>
        </Section>

        <Section title="Display">
          <div className="space-y-5">
            <div>
              <p className="mb-2 text-sm font-medium">Theme</p>
              <div className="inline-flex rounded-lg border border-line bg-card p-1" role="radiogroup" aria-label="Theme">
                {(["system", "light", "dark"] as const).map((t) => (
                  <button
                    key={t}
                    role="radio"
                    aria-checked={theme === t}
                    onClick={() => (setTheme(t), setThemeState(t))}
                    className={`rounded-md px-3.5 py-1.5 text-sm capitalize transition ${
                      theme === t ? "bg-ink text-paper" : "text-ink-2 hover:bg-paper-2"
                    }`}
                  >
                    {t}
                  </button>
                ))}
              </div>
            </div>
            <label className="flex cursor-pointer items-start gap-3">
              <input
                type="checkbox"
                checked={s.showStats}
                onChange={(e) => update({ showStats: e.target.checked })}
                className="mt-1 h-4 w-4 accent-[var(--ember)]"
              />
              <span>
                <span className="block text-sm font-medium">Show answer stats</span>
                <span className="block text-[13px] text-muted">Tokens, speed and time to first token under each answer.</span>
              </span>
            </label>
          </div>
        </Section>

        <Section title="Usage" hint="Per-minute limits for your tier. They refill continuously.">
          <div className="rounded-xl border border-line bg-card p-5">
            {live ? (
              <UsageDetails usage={live} tier={me.tier} />
            ) : (
              <p className="text-sm text-muted">
                {me.rate_limits_enabled ? "Usage is unavailable right now." : "No per-user limits on this deployment."}
              </p>
            )}
          </div>
        </Section>

        <Section title="Account">
          <dl className="grid grid-cols-[120px_1fr] gap-y-2.5 text-sm">
            <dt className="text-muted">Signed in as</dt>
            <dd className="font-medium">{session?.kind === "oidc" ? session.name || session.username || me.user_id : me.user_id}</dd>
            {session?.kind === "oidc" && session.email && (
              <>
                <dt className="text-muted">Email</dt>
                <dd>{session.email}</dd>
              </>
            )}
            <dt className="text-muted">User id</dt>
            <dd className="num text-[13px]">{me.user_id}</dd>
            <dt className="text-muted">Tier / role</dt>
            <dd>
              {me.tier} / {me.role}
            </dd>
            <dt className="text-muted">Signed in with</dt>
            <dd>{me.auth === "jwt" ? "single sign-on" : "API key"}</dd>
          </dl>
          <button
            onClick={signOut}
            className="mt-6 inline-flex items-center gap-2 rounded-lg border border-line-strong px-4 py-2 text-sm font-medium hover:border-ink-2"
          >
            <LogOut className="h-4 w-4" aria-hidden /> Sign out
          </button>
        </Section>

        <Section title="Keyboard">
          <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-2 text-sm">
            {SHORTCUTS.map(([k, v]) => (
              <div key={k} className="contents">
                <dt>
                  <kbd className="num rounded-md border border-line-strong bg-card px-1.5 py-0.5 text-[11px]">{k}</kbd>
                </dt>
                <dd className="text-ink-2">{v}</dd>
              </div>
            ))}
          </dl>
        </Section>
      </div>
    </PageShell>
  );
}

function ModelCard({
  icon: Icon,
  name,
  detail,
  selected,
  disabled = false,
  badge,
  onSelect,
}: {
  icon: typeof Cpu;
  name: string;
  detail: string;
  selected: boolean;
  disabled?: boolean;
  badge?: string;
  onSelect: () => void;
}) {
  return (
    <button
      role="radio"
      aria-checked={selected && !disabled}
      aria-disabled={disabled || undefined}
      disabled={disabled}
      onClick={onSelect}
      data-testid={`model-${name.toLowerCase()}`}
      className={`relative rounded-xl border p-4 text-left transition ${
        selected && !disabled ? "border-ember bg-card shadow-card" : "border-line bg-card hover:border-line-strong"
      } disabled:cursor-not-allowed disabled:opacity-60 disabled:hover:border-line`}
    >
      <span className="flex items-center gap-2">
        <Icon className={`h-4 w-4 ${selected && !disabled ? "text-ember-ink" : "text-muted"}`} aria-hidden />
        <span className="font-semibold">{name}</span>
        {selected && !disabled && <span className="ml-auto h-2 w-2 rounded-full bg-ember" aria-hidden />}
      </span>
      <span className="mt-1.5 block text-[13px] leading-relaxed text-muted">{detail}</span>
      {badge && (
        <span className="num mt-3 inline-block rounded-full border border-line-strong px-2 py-0.5 text-[10px] tracking-wide text-muted uppercase">
          {badge}
        </span>
      )}
    </button>
  );
}
