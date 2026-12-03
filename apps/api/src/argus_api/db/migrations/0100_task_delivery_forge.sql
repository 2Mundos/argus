ALTER TABLE tasks ADD COLUMN delivery_forge TEXT
  CHECK (delivery_forge IS NULL OR json_valid(delivery_forge));
