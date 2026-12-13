/** The Inferno wordmark: the name in Fraunces (one of the two serif uses). */
export function Wordmark({ size = "md" }: { size?: "sm" | "md" }) {
  const text = { sm: "text-lg", md: "text-xl" }[size];
  return <span className={`display ${text} text-ink select-none`}>Inferno</span>;
}
