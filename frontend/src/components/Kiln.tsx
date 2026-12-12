/** Decorative: nested rounded squares cooling from ember at the core to ash
 *  at the edge, like looking into a kiln. Pure CSS, no image requests. */
export function Kiln({ className = "" }: { className?: string }) {
  const rings = [
    "bg-ember",
    "bg-[color-mix(in_oklab,var(--ember)_70%,var(--amber))]",
    "bg-[color-mix(in_oklab,var(--ember)_38%,var(--paper-2))]",
    "bg-[color-mix(in_oklab,var(--ember)_16%,var(--paper-2))]",
    "bg-[color-mix(in_oklab,var(--ember)_7%,var(--paper-2))]",
  ];
  return (
    <div className={`relative aspect-square ${className}`} aria-hidden>
      {rings
        .slice()
        .reverse()
        .map((bg, i) => {
          const inset = `${i * 10}%`;
          return (
            <div
              key={bg}
              className={`absolute ${bg} rounded-[22%] transition-transform`}
              style={{ inset, borderRadius: `${22 - i * 2}%` }}
            />
          );
        })}
      <div className="absolute inset-[44%] rounded-[18%] bg-ember animate-ember" />
    </div>
  );
}
