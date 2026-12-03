-- The NanoClaw agent image a host instance was started with (its CONTAINER_IMAGE).
-- A release repoints the pool; a host still on the old image is stale.
ALTER TABLE instances ADD COLUMN agent_image TEXT;
