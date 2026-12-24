import { api, call } from "./api";
import { GoalMeter, GoalStatusLabel } from "./GoalStatus";
import { goalEvent, goalHash, goalStatus, trayGoals } from "./goals";
import { useLiveData } from "./live";
import { humanizeProject } from "./TaskLabel";

/** Goals under way across projects, pinned under the workers (live work spec 3.7). */
export function GoalTray({ collapsed }: { collapsed: boolean }) {
  const { data, error } = useLiveData((signal) => call(api.GET("/api/goals", { signal })), [], {
    accepts: goalEvent,
  });
  if (!data) {
    if (!error || collapsed) return null;
    return (
      <section className="goal-tray" aria-label="Goals">
        <p className="workers-rail-label">Goals</p>
        <p className="muted small">Could not load goals</p>
      </section>
    );
  }
  const goals = trayGoals(data.items);
  if (goals.length === 0) return null;

  if (collapsed) {
    return (
      <section className="goal-tray" aria-label="Goals">
        <ul>
          {goals.map((goal) => {
            const { label, tone } = goalStatus(goal);
            const count = `${goal.verified_count}/${goal.total_criteria}`;
            return (
              <li key={goal.id}>
                <a
                  className={`goal-tray-icon goal-tone-${tone}`}
                  href={goalHash(goal.project, goal.id)}
                  title={`${goal.title} · ${label}`}
                  aria-label={`${goal.title}: ${label}, ${count} verified`}
                >
                  {count}
                </a>
              </li>
            );
          })}
        </ul>
      </section>
    );
  }

  const attention = goals.filter((goal) => goalStatus(goal).tone === "attention").length;
  return (
    <section className="goal-tray" aria-label="Goals">
      <header className="goal-tray-head">
        <p className="workers-rail-label">Goals</p>
        <span className="muted small">
          {goals.length} under way
          {attention > 0 && ` · ${attention} need${attention === 1 ? "s" : ""} you`}
        </span>
      </header>
      <ul>
        {goals.map((goal) => (
          <li key={goal.id}>
            <a className="goal-tray-row" href={goalHash(goal.project, goal.id)} title={goal.title}>
              <span className="goal-tray-line">
                <span className="goal-tray-title">{goal.title}</span>
                <span className="muted small">
                  {goal.verified_count}/{goal.total_criteria}
                </span>
              </span>
              <GoalMeter goal={goal} />
              <span className="goal-tray-line small">
                <GoalStatusLabel goal={goal} />
                <span className="muted goal-tray-project">{humanizeProject(goal.project)}</span>
              </span>
              {goalStatus(goal).tone === "attention" && goal.next_action && (
                <span className="goal-tray-next muted small">{goal.next_action}</span>
              )}
            </a>
          </li>
        ))}
      </ul>
    </section>
  );
}
