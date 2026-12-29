import type { ReactNode } from "react";
import { type Deliverable, deliverableLabel } from "./deliverables";

/** The source branch and its two commits, shared by the branch and pull request icons. */
const trunk = (
  <>
    <circle cx="4" cy="3.5" r="1.75" />
    <circle cx="4" cy="12.5" r="1.75" />
    <path d="M4 5.25v5.5" />
  </>
);

const ICONS: Record<NonNullable<Deliverable>, ReactNode> = {
  // Speech bubble
  response: <path d="M2 3h12v8H7.5L4.5 13.75V11H2z" />,
  // Open book
  knowledge: (
    <path d="M8 4.5C6.5 3.25 4.5 3 2 3v9.5c2.5 0 4.5.25 6 1.5 1.5-1.25 3.5-1.5 6-1.5V3c-2.5 0-4.5.25-6 1.5zM8 4.5V14" />
  ),
  // File
  artifact: <path d="M3.5 1.75h5.75L12.5 5v9.25h-9zM9 2v3.25h3.25" />,
  // Parent with two children
  subtasks: (
    <>
      <rect x="5.75" y="1.75" width="4.5" height="3.5" rx="0.75" />
      <rect x="1.75" y="10.75" width="4.5" height="3.5" rx="0.75" />
      <rect x="9.75" y="10.75" width="4.5" height="3.5" rx="0.75" />
      <path d="M8 5.25V8M4 10.75V8h8v2.75" />
    </>
  ),
  branch: (
    <>
      {trunk}
      <circle cx="12" cy="3.5" r="1.75" />
      <path d="M12 5.25C12 8 9 8.5 4 9.5" />
    </>
  ),
  pr_open: (
    <>
      {trunk}
      <circle cx="12" cy="12.5" r="1.75" />
      <path d="M12 10.75V3.5H7.5M9.5 1.5l-2 2 2 2" />
    </>
  ),
  // The pull request with a check in place of its head commit
  pr_green: (
    <>
      {trunk}
      <path d="M12 8.25V3.5H7.5M9.5 1.5l-2 2 2 2M8.75 12.25l2 2 3.75-4" />
    </>
  ),
  pr_merged: (
    <>
      {trunk}
      <circle cx="12" cy="8.5" r="1.75" />
      <path d="M4 5.25c.5 2.25 2.5 3.25 6.25 3.25" />
    </>
  ),
};

/** What the task must deliver, as a small neutral icon named by its tooltip. */
export function DeliverableIcon({ deliverable }: { deliverable: NonNullable<Deliverable> }) {
  const label = `Delivers: ${deliverableLabel(deliverable)}`;
  return (
    <span className="deliverable-icon" role="img" aria-label={label} title={label}>
      <svg
        viewBox="0 0 16 16"
        aria-hidden="true"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        {ICONS[deliverable]}
      </svg>
    </span>
  );
}
