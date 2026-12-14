CREATE TABLE IF NOT EXISTS cash_movements (
    company TEXT NOT NULL,
    movement_id TEXT NOT NULL,
    original TEXT NOT NULL,
    review TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (company, movement_id)
);
CREATE TABLE IF NOT EXISTS cash_events (
    company TEXT NOT NULL,
    movement_id TEXT NOT NULL,
    recorded TEXT NOT NULL DEFAULT (datetime('now')),
    action TEXT NOT NULL,
    details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cash_correspondences (
    company TEXT NOT NULL,
    account TEXT NOT NULL,
    concept TEXT NOT NULL,
    supplier TEXT NOT NULL,
    PRIMARY KEY (company, account, concept)
);
