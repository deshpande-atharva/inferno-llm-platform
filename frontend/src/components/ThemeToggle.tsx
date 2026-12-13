"use client";

import { Monitor, Moon, Sun } from "lucide-react";
import { useEffect, useState } from "react";
import { type ThemeChoice, applyTheme, getTheme, setTheme } from "@/lib/theme";

const ORDER: ThemeChoice[] = ["system", "light", "dark"];
const ICON = { system: Monitor, light: Sun, dark: Moon };

/** Cycles system -> light -> dark. */
export function ThemeToggle({ className = "" }: { className?: string }) {
  const [choice, setChoice] = useState<ThemeChoice>("system");
  useEffect(() => {
    setChoice(getTheme());
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = () => getTheme() === "system" && applyTheme("system");
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  const Icon = ICON[choice];
  return (
    <button
      type="button"
      onClick={() => {
        const next = ORDER[(ORDER.indexOf(choice) + 1) % ORDER.length]!;
        setTheme(next);
        setChoice(next);
      }}
      className={`grid h-8 w-8 place-items-center rounded-md text-muted transition-colors hover:bg-paper-2 hover:text-ink ${className}`}
      aria-label={`Theme: ${choice}. Change theme`}
      title={`Theme: ${choice}`}
    >
      <Icon className="h-4 w-4" aria-hidden />
    </button>
  );
}
