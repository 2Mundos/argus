import { age, relative, utcIso } from "./format";

/** Relative time chip; hover shows the UTC ISO timestamp. */
export function DateChip(props: {
  at: string | null | undefined;
  now?: number;
  className?: string;
  /** "41s" instead of "41 seconds ago"; for times in the past. */
  short?: boolean;
}) {
  const { at, now, className, short } = props;
  const utc = utcIso(at);
  if (!utc) {
    return <span className={["date-chip", "empty", className].filter(Boolean).join(" ")}>—</span>;
  }
  return (
    <time className={["date-chip", className].filter(Boolean).join(" ")} dateTime={utc} title={utc}>
      {short ? age(utc, now ?? Date.now()) : relative(at, now)}
    </time>
  );
}
