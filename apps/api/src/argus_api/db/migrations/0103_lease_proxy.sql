-- Credential proxy delivery (docs/specs/credential-proxy.spec.md 3.1, 6): a lease
-- granted with `credential_delivery: proxy` hands out an opaque token instead of
-- the credential. 0 (the default) is every pre-existing lease.
ALTER TABLE account_leases ADD COLUMN proxy INTEGER NOT NULL DEFAULT 0;
