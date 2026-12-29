import type { ProjectSpecStatus } from "./api";

const LABEL: Record<ProjectSpecStatus, string> = {
  active: "active",
  implemented: "implemented",
  partial: "partial",
  draft: "draft",
  deferred: "deferred",
  superseded: "superseded",
  unknown: "unknown",
};

/** One path each, 24 viewBox. */
const ICON: Record<ProjectSpecStatus, string> = {
  active: "M12 6a6 6 0 1 0 0 12 6 6 0 0 0 0-12Z",
  implemented: "M9.5 16.2 5.3 12l-1.4 1.4 5.6 5.6 11-11-1.4-1.4Z",
  partial: "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Zm0 2a8 8 0 0 1 0 16V4Z",
  draft:
    "M4 17.5V20h2.5L17.8 8.7l-2.5-2.5L4 17.5ZM19.7 6.8a1 1 0 0 0 0-1.4l-1.1-1.1a1 1 0 0 0-1.4 0l-1 1 2.5 2.5 1-1Z",
  deferred: "M7 5h3v14H7V5Zm7 0h3v14h-3V5Z",
  superseded:
    "M12 4v3.2L7.8 3 12 4Zm0 16v-3.2L16.2 21 12 20ZM5 11h9.2l-2.6-2.6L13 7l5 5-5 5-1.4-1.4L14.2 13H5v-2Z",
  unknown:
    "M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Zm0 15.2a1.2 1.2 0 1 1 0 2.4 1.2 1.2 0 0 1 0-2.4ZM11 7h2v7h-2V7Z",
};

/** Spec status chip: icon, visible text and color together. */
export function SpecStatusBadge({ status }: { status: ProjectSpecStatus }) {
  const label = LABEL[status];
  return (
    <span className={`badge spec-status spec-status-${status}`} aria-label={`Status: ${label}`}>
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <path d={ICON[status]} fill="currentColor" />
      </svg>
      {label}
    </span>
  );
}
