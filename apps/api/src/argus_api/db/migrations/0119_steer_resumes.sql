-- The pause a steer Argus wrote ends ('ask' or 'quota'); null for any other steer
-- (session continuity spec 3.2). A worker holding a quota pause waits for its own.
ALTER TABLE task_steers ADD COLUMN resumes TEXT;
