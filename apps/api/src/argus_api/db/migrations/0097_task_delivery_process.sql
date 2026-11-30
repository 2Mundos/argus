ALTER TABLE tasks ADD COLUMN delivery_process TEXT
  CHECK (delivery_process IS NULL OR json_valid(delivery_process));