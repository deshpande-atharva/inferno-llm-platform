"use client";

import { Cpu, LogOut, Sparkles } from "lucide-react";
import { useEffect, useState } from "react";
import { PageShell, Section } from "@/components/PageShell";
import { SHORTCUTS } from "@/components/ShortcutsDialog";
import { UsageDetails, useLiveUsage } from "@/components/UsageMeter";
import { RequireAuth, useInferno } from "@/lib/session";
import { effectiveMaxTokens, offeredModels, smartStatus, useSettings } from "@/lib/settings";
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
  const smart = smartStatus(me);
  const offered = offeredModels(me);
  const onlySmart = offered.length === 1 && offered[0] === "smart";
  const presets = [
    { label: "Short", v: 128 },
    { label: "Medium", v: 256 },
    { label: "Longest", v: cap },
  ].filter((p, i, a) => p.v <= cap && a.findIndex((q) => q.v === p.v) === i);

  return (
    <PageShell title="Settings">
      <p className="mt-2 max-w-xl text-base text-muted">
        Saved in this browser. Conversations are kept on the server.
      </p>

      <div className="mt-8">
        <Section
          title="Model"
          hint={
            onlySmart
              ? "This deployment's chat runs on the Smart model only. Each answer is labeled with the model that wrote it."
              : "Which model pool answers. Both run on infrastructure we operate. Each answer is labeled with the model that wrote it."
          }
        >
          <div className="grid gap-3 sm:grid-cols-2" role="radiogroup" aria-label="Model">
            {offered.includes("fast") && (
              <ModelCard
                icon={Cpu}
                name="Fast"
                detail="Qwen3.5 2B, quantized, on CPU. Quick for everyday questions."
                selected={s.model === "fast" || (smart.disabled && !onlySmart)}
                onSelect={() => update({ model: "fast" })}
              />
            )}
            {offered.includes("smart") && (
              <ModelCard
                icon={Sparkles}
                name="Smart"
                detail="A larger model, for harder problems. Slower per token."
                selected={onlySmart || (s.model === "smart" && !smart.disabled)}
                disabled={smart.disabled && !onlySmart}
                badge={smart.note}
                onSelect={() => update({ model: "smart" })}
              />
            )}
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
          <div>
            <div className="flex items-baseline justify-between">
              <label htmlFor="max-tokens" className="text-base">
                Max tokens per answer
              </label>
              <span className="num text-xl" data-testid="max-tokens-value">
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
              className="mt-4 w-full accent-[var(--ink)]"
              aria-describedby="max-tokens-hint"
            />
            <div className="num mt-1 flex justify-between text-xs text-muted">
              <span>16</span>
              <span>{cap}</span>
            </div>
            <div className="mt-4 flex flex-wrap gap-2">
              {presets.map((p) => (
                <button
                  key={p.label}
                  onClick={() => update({ maxTokens: p.v })}
                  aria-pressed={value === p.v}
                  className={`h-7 rounded-md border px-2 text-sm transition-colors ${
                    value === p.v ? "border-ink bg-ink text-paper" : "border-field hover:bg-paper-2"
                  }`}
                >
                  {p.label} <span className="num">{p.v}</span>
                </button>
              ))}
            </div>
            <p id="max-tokens-hint" className="mt-4 text-sm text-muted">
              About <span className="num text-ink-2">{Math.round(value * 0.75)}</span> words, roughly{" "}
              <span className="num text-ink-2">{Math.max(1, Math.round(value / TOKENS_PER_SECOND))}</span> seconds
              of streaming. Answers that reach it are marked &ldquo;Cut at max_tokens&rdquo;.
              {s.maxTokens > cap && " Your saved value is above this deployment's cap, so the cap is used."}
            </p>
          </div>
        </Section>

        <Section title="Display">
          <div className="space-y-6">
            <div>
              <p className="mb-2 text-base">Theme</p>
              <div className="inline-flex rounded-md border border-field p-0.5" role="radiogroup" aria-label="Theme">
                {(["system", "light", "dark"] as const).map((t) => (
                  <button
                    key={t}
                    role="radio"
                    aria-checked={theme === t}
                    onClick={() => (setTheme(t), setThemeState(t))}
                    className={`h-7 rounded-sm px-3 text-sm capitalize transition-colors ${
                      theme === t ? "bg-ink text-paper" : "text-ink-2 hover:bg-paper-2"
                    }`}
                  >
                    {t}
                  </button>
                ))}
              </div>
            </div>
            <label className="flex cursor-pointer items-start gap-2">
              <input
                type="checkbox"
                checked={s.showStats}
                onChange={(e) => update({ showStats: e.target.checked })}
                className="mt-0.5 h-4 w-4 accent-[var(--ink)]"
              />
              <span>
                <span className="block text-base">Show answer stats</span>
                <span className="block text-sm text-muted">Tokens, speed and time to first token under each answer.</span>
              </span>
            </label>
          </div>
        </Section>

        <Section title="Usage" hint="Per-minute limits for your tier. They refill continuously.">
          <div>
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
          <dl className="grid grid-cols-[128px_1fr] gap-y-2 text-base">
            <dt className="text-muted">Signed in as</dt>
            <dd>{session?.kind === "oidc" ? session.name || session.username || me.user_id : me.user_id}</dd>
            {session?.kind === "oidc" && session.email && (
              <>
                <dt className="text-muted">Email</dt>
                <dd>{session.email}</dd>
              </>
            )}
            <dt className="text-muted">User id</dt>
            <dd className="num text-sm">{me.user_id}</dd>
            <dt className="text-muted">Tier / role</dt>
            <dd>
              {me.tier} / {me.role}
            </dd>
            <dt className="text-muted">Signed in with</dt>
            <dd>{me.auth === "jwt" ? "single sign-on" : "API key"}</dd>
          </dl>
          <button
            onClick={signOut}
            className="mt-6 inline-flex h-8 items-center gap-2 rounded-md border border-field px-3 text-base hover:bg-paper-2"
          >
            <LogOut className="h-4 w-4" aria-hidden /> Sign out
          </button>
        </Section>

        <Section title="Keyboard">
          <dl className="grid grid-cols-[auto_1fr] gap-x-6 gap-y-2 text-base">
            {SHORTCUTS.map(([k, v]) => (
              <div key={k} className="contents">
                <dt>
                  <kbd className="num rounded-sm border border-line px-1 text-xs whitespace-nowrap">{k}</kbd>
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
      className={`relative rounded-xl border p-4 text-left transition-colors ${
        selected && !disabled ? "border-accent shadow-[inset_0_0_0_1px_var(--accent)]" : "border-line hover:border-field"
      } disabled:cursor-not-allowed disabled:hover:border-line`}
    >
      <span className="flex items-center gap-2">
        <Icon className="h-4 w-4 text-muted" aria-hidden />
        <span className={`text-base font-medium ${disabled ? "text-muted" : ""}`}>{name}</span>
      </span>
      <span className="mt-1 block text-sm text-muted">{detail}</span>
      {badge && (
        <span className="mt-3 inline-block text-xs text-muted">
          {badge}
        </span>
      )}
    </button>
  );
}
