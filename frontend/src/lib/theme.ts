export type ThemeChoice = "light" | "dark" | "system";
const KEY = "inferno.theme";

export function getTheme(): ThemeChoice {
  if (typeof window === "undefined") return "system";
  const t = window.localStorage.getItem(KEY);
  return t === "light" || t === "dark" ? t : "system";
}

export function applyTheme(choice: ThemeChoice): void {
  const dark = choice === "dark" || (choice === "system" && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.classList.toggle("dark", dark);
}

export function setTheme(choice: ThemeChoice): void {
  window.localStorage.setItem(KEY, choice);
  applyTheme(choice);
}

export function isDark(): boolean {
  return typeof document !== "undefined" && document.documentElement.classList.contains("dark");
}
