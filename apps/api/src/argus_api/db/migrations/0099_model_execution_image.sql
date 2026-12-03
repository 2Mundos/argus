-- The worker image a model run happened in, as the producer reports it (engines spec:
-- readiness from evidence). NULL means not reported, never inferred.
ALTER TABLE model_executions ADD COLUMN image TEXT;
