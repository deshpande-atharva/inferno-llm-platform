/** The Inferno mark: an ember square (the kiln's eye) and the name in Fraunces. */
export function Wordmark({ size = "md", glow = false }: { size?: "sm" | "md" | "lg"; glow?: boolean }) {
  const box = { sm: "h-2.5 w-2.5 rounded-[3px]", md: "h-3 w-3 rounded-[3.5px]", lg: "h-4 w-4 rounded-[5px]" }[size];
  const text = { sm: "text-[17px]", md: "text-xl", lg: "text-3xl" }[size];
  return (
    <span className="inline-flex items-center gap-2.5 select-none">
      <span className={`${box} bg-ember ${glow ? "animate-ember" : ""}`} aria-hidden />
      <span className={`display ${text} font-[560] tracking-tight text-ink`}>Inferno</span>
    </span>
  );
}
