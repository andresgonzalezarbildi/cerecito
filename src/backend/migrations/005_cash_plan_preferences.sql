CREATE TABLE IF NOT EXISTS cash_plan_preferences (
    company TEXT NOT NULL,
    account TEXT NOT NULL,
    concept TEXT NOT NULL,
    preferences TEXT NOT NULL,
    PRIMARY KEY (company, account, concept)
);
