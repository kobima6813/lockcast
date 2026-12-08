-- Sample migration for .github/workflows/action-self-test.yml.
-- The profile is tests/data/action_sim.profile.json (public.orders has 4,000,000 rows).
-- CREATE INDEX takes SHARE and blocks writes while the index is built.
CREATE INDEX idx_orders_created ON orders (created_at);
