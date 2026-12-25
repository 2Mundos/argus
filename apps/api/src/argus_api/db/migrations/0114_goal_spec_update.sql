ALTER TABLE goals ADD COLUMN spec_update_task_id TEXT REFERENCES tasks(id);

-- Cover direct dispatch, draft publication and automatic goal turns.
CREATE TRIGGER goal_new_work AFTER INSERT ON goal_task_links
WHEN NEW.provenance = 'launched_by_goal'
BEGIN
    UPDATE goals SET spec_update_task_id = NULL
    WHERE id = NEW.goal_id AND spec_update_task_id <> NEW.task_id;
END;

CREATE TRIGGER goal_retry_work AFTER UPDATE OF state ON tasks
WHEN OLD.state IN ('failed', 'cancelled', 'succeeded') AND NEW.state <> OLD.state
BEGIN
    UPDATE goals SET spec_update_task_id = NULL
    WHERE spec_update_task_id <> NEW.id AND state IN ('active', 'paused')
      AND id IN (SELECT goal_id FROM goal_task_links
                 WHERE task_id = NEW.id AND provenance = 'launched_by_goal');
END;
