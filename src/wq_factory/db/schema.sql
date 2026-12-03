-- WQ Alpha Factory schema (SQLite)
-- All timestamps are ISO-8601 UTC strings unless noted.

CREATE TABLE IF NOT EXISTS schema_version (
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS directions (
  id                TEXT PRIMARY KEY,
  status            TEXT NOT NULL,
  region            TEXT NOT NULL,
  delay             INTEGER NOT NULL,
  universe          TEXT NOT NULL,
  dataset_family    TEXT,
  target_pyramids   TEXT,
  target_themes     TEXT,
  hypothesis_family TEXT,
  thesis            TEXT,
  started_at        TEXT,
  ended_at          TEXT,
  days_active       INTEGER DEFAULT 0,
  sim_count         INTEGER DEFAULT 0,
  submittable_count INTEGER DEFAULT 0,
  submitted_count   INTEGER DEFAULT 0,
  pyramids_lit      INTEGER DEFAULT 0,
  last_progress_at  TEXT,
  last_submittable_at TEXT,
  switch_reason     TEXT,
  is_exploration    INTEGER DEFAULT 0,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hypotheses (
  id                  TEXT PRIMARY KEY,
  direction_id        TEXT NOT NULL REFERENCES directions(id),
  thesis              TEXT NOT NULL,
  expected_sign       TEXT,
  horizon             TEXT,
  fields              TEXT,
  operators           TEXT,
  risks               TEXT,
  testable_prediction TEXT,
  status              TEXT NOT NULL,
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alphas (
  id                TEXT PRIMARY KEY,
  direction_id      TEXT REFERENCES directions(id),
  hypothesis_id     TEXT REFERENCES hypotheses(id),
  parent_alpha_id   TEXT,
  expression        TEXT NOT NULL,
  expression_norm   TEXT NOT NULL,
  expression_hash   TEXT NOT NULL,
  settings_json     TEXT NOT NULL,
  platform_alpha_id TEXT,
  is_exploration    INTEGER DEFAULT 0,
  pool              TEXT,
  status            TEXT NOT NULL,
  tier              TEXT,
  quality_score     REAL,
  diversity_score   REAL,
  decision          TEXT,
  decision_reason   TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_alphas_hash ON alphas(expression_hash);
CREATE INDEX IF NOT EXISTS idx_alphas_direction ON alphas(direction_id, status);
CREATE INDEX IF NOT EXISTS idx_alphas_platform ON alphas(platform_alpha_id);
CREATE INDEX IF NOT EXISTS idx_alphas_status ON alphas(status, platform_alpha_id);

CREATE TABLE IF NOT EXISTS expression_candidates (
  id                TEXT PRIMARY KEY,
  direction_id      TEXT,
  source            TEXT NOT NULL,             -- template/brief/paper/manual
  dataset_id        TEXT,
  dataset_ids       TEXT,                      -- JSON array for multi-dataset factors
  region            TEXT,
  delay             INTEGER,
  universe          TEXT,
  expression        TEXT NOT NULL,
  settings_json     TEXT NOT NULL,
  expression_hash   TEXT NOT NULL,
  hypothesis        TEXT,
  priority          INTEGER DEFAULT 100,
  status            TEXT NOT NULL,             -- NEW/QUEUED/SIMULATED/REJECTED
  retry_count       INTEGER DEFAULT 0,
  alpha_id          TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_candidates_hash ON expression_candidates(expression_hash);
CREATE INDEX IF NOT EXISTS idx_candidates_status ON expression_candidates(status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_candidates_alpha ON expression_candidates(alpha_id);
-- Champion/sign-flip/repair producers filter by source prefix; without this the
-- correlated "already mutated?" check scans every candidate for every alpha.
CREATE INDEX IF NOT EXISTS idx_candidates_source ON expression_candidates(source);

CREATE TABLE IF NOT EXISTS jobs (
  id                TEXT PRIMARY KEY,
  job_type          TEXT NOT NULL,
  status            TEXT NOT NULL,
  priority          INTEGER DEFAULT 100,
  idempotency_key   TEXT,
  payload_json      TEXT NOT NULL,
  platform_location TEXT,
  platform_job_id   TEXT,
  attempt           INTEGER DEFAULT 0,
  max_attempts      INTEGER DEFAULT 5,
  next_poll_at      TEXT,
  result_json       TEXT,
  error_message     TEXT,
  created_at        TEXT NOT NULL,
  started_at        TEXT,
  finished_at       TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, priority, next_poll_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency
  ON jobs(idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS job_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id      TEXT NOT NULL REFERENCES jobs(id),
  event       TEXT NOT NULL,
  detail_json TEXT,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS simulation_results (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  alpha_id          TEXT NOT NULL REFERENCES alphas(id),
  job_id            TEXT REFERENCES jobs(id),
  platform_alpha_id TEXT,
  raw_json          TEXT NOT NULL,
  created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sim_results_alpha ON simulation_results(alpha_id, created_at);

CREATE TABLE IF NOT EXISTS checks (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  alpha_id          TEXT NOT NULL REFERENCES alphas(id),
  platform_alpha_id TEXT,
  region            TEXT,
  source            TEXT NOT NULL,
  name              TEXT NOT NULL,
  result            TEXT NOT NULL,
  limit_value       TEXT,
  actual_value      TEXT,
  extra_json        TEXT,
  checked_at        TEXT NOT NULL,
  UNIQUE(alpha_id, source, name, checked_at)
);

CREATE INDEX IF NOT EXISTS idx_checks_alpha ON checks(alpha_id, source);

CREATE TABLE IF NOT EXISTS correlations (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  alpha_id      TEXT NOT NULL REFERENCES alphas(id),
  corr_type     TEXT NOT NULL,
  max_value     REAL,
  min_value     REAL,
  threshold     REAL,
  passed        INTEGER,
  records_json  TEXT,
  checked_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_correlations_alpha ON correlations(alpha_id, corr_type);

CREATE TABLE IF NOT EXISTS evaluations (
  id                TEXT PRIMARY KEY,
  alpha_id          TEXT NOT NULL REFERENCES alphas(id),
  hard_gate         TEXT NOT NULL,
  tier              TEXT,
  quality_score     REAL,
  sharpe            REAL,
  fitness           REAL,
  returns           REAL,
  turnover          REAL,
  drawdown          REAL,
  margin            REAL,
  checks_summary    TEXT,
  robustness_json   TEXT,
  overfit_score     REAL,
  diversity_json    TEXT,
  theme_json        TEXT,
  theme_multiplier  REAL,
  decision          TEXT,
  reason            TEXT,
  created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_checks (
  alpha_id          TEXT PRIMARY KEY,
  passed            INTEGER NOT NULL DEFAULT 0,
  reason            TEXT,
  sc_value          REAL,
  pp_value          REAL,
  pnl_spike         INTEGER,
  checked_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submissions (
  id                TEXT PRIMARY KEY,
  alpha_id          TEXT NOT NULL REFERENCES alphas(id),
  platform_alpha_id TEXT NOT NULL,
  tier              TEXT NOT NULL,
  check_snapshot    TEXT,
  status            TEXT NOT NULL,
  submitted_at      TEXT,
  platform_response TEXT,
  reject_reason     TEXT,
  os_metrics_json   TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_evaluations_alpha ON evaluations(alpha_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_submissions_alpha ON submissions(alpha_id, created_at DESC);

CREATE TABLE IF NOT EXISTS reports (
  id            TEXT PRIMARY KEY,
  report_type   TEXT NOT NULL,
  scope_id      TEXT,
  period_start  TEXT,
  period_end    TEXT,
  title         TEXT,
  file_path     TEXT NOT NULL,
  facts_json    TEXT NOT NULL,
  content_md    TEXT,
  version       INTEGER DEFAULT 1,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lessons (
  id            TEXT PRIMARY KEY,
  scope         TEXT,
  scope_id      TEXT,
  category      TEXT NOT NULL,
  title         TEXT NOT NULL,
  description   TEXT NOT NULL,
  evidence_json TEXT,
  remediation   TEXT,
  confidence    REAL,
  tags          TEXT,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS highlights (
  id                TEXT PRIMARY KEY,
  scope             TEXT,
  scope_id          TEXT,
  category          TEXT,
  title             TEXT NOT NULL,
  description       TEXT NOT NULL,
  evidence_json     TEXT,
  replication_steps TEXT,
  tags              TEXT,
  created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ideas (
  id              TEXT PRIMARY KEY,
  scope           TEXT,
  scope_id        TEXT,
  title           TEXT NOT NULL,
  description     TEXT NOT NULL,
  rationale       TEXT,
  expected_value  REAL,
  cost_estimate   REAL,
  priority        INTEGER,
  status          TEXT,
  evidence_json   TEXT,
  candidate_id    TEXT,
  alpha_id        TEXT,
  outcome         TEXT,
  sources_json    TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS papers (
  id              TEXT PRIMARY KEY,
  source          TEXT NOT NULL,
  external_id     TEXT,
  title           TEXT NOT NULL,
  abstract        TEXT,
  authors         TEXT,
  year            INTEGER,
  url             TEXT,
  text            TEXT,
  created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_papers_source ON papers(source);
CREATE INDEX IF NOT EXISTS idx_papers_year ON papers(year);


CREATE TABLE IF NOT EXISTS platform_alphas (
  id              TEXT PRIMARY KEY,
  type            TEXT,
  status          TEXT,
  region          TEXT,
  delay           INTEGER,
  universe        TEXT,
  neutralization  TEXT,
  expression      TEXT,
  tags_json       TEXT,
  categories_json TEXT,
  sharpe          REAL,
  fitness         REAL,
  turnover        REAL,
  returns         REAL,
  drawdown        REAL,
  margin          REAL,
  os_start_date   TEXT,
  submitted_at    TEXT,
  raw_json        TEXT,
  updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS superalphas (
  id                TEXT PRIMARY KEY,
  platform_alpha_id TEXT,
  selection         TEXT,
  combo             TEXT,
  settings_json     TEXT,
  status            TEXT,
  sharpe            REAL,
  fitness           REAL,
  turnover          REAL,
  returns           REAL,
  drawdown          REAL,
  margin            REAL,
  checks_json       TEXT,
  raw_json          TEXT,
  submitted_at      TEXT,
  created_at        TEXT,
  updated_at        TEXT
);


CREATE TABLE IF NOT EXISTS superalpha_variants (
  id              TEXT PRIMARY KEY,
  hash            TEXT UNIQUE,
  region          TEXT,
  delay           INTEGER,
  universe        TEXT,
  selection       TEXT,
  combo           TEXT,
  settings_json   TEXT,
  status          TEXT,
  alpha_id        TEXT,
  score           REAL,
  reason          TEXT,
  rationale       TEXT,
  expected        TEXT,
  source          TEXT,
  created_at      TEXT,
  updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS budget_ledger (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  scope         TEXT NOT NULL,
  scope_id      TEXT,
  action        TEXT NOT NULL,
  units         INTEGER NOT NULL,
  balance_after INTEGER,
  detail_json   TEXT,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_log (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  trace_id     TEXT,
  actor        TEXT,
  event        TEXT NOT NULL,
  entity_type  TEXT,
  entity_id    TEXT,
  payload_json TEXT,
  created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_event_log_created ON event_log(created_at);
CREATE INDEX IF NOT EXISTS idx_event_log_entity ON event_log(entity_type, entity_id);

CREATE TABLE IF NOT EXISTS quota_snapshots (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  limit_value   INTEGER,
  remaining     INTEGER,
  reset_seconds INTEGER,
  source        TEXT,
  captured_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quota_captured ON quota_snapshots(captured_at);

CREATE TABLE IF NOT EXISTS region_profiles (
  id                   TEXT PRIMARY KEY,
  region               TEXT NOT NULL,
  delay                INTEGER NOT NULL,
  universe             TEXT NOT NULL,
  setting_options_json TEXT,
  known_checks_json    TEXT,
  notes                TEXT,
  updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_leases (
  id           TEXT PRIMARY KEY,
  worker       TEXT NOT NULL,
  dataset_id   TEXT NOT NULL,
  region       TEXT NOT NULL,
  delay        INTEGER,
  universe     TEXT,
  created_at   TEXT NOT NULL,
  expires_at   TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_research_lease_key
  ON research_leases(dataset_id, region, delay, universe);
CREATE INDEX IF NOT EXISTS idx_research_lease_expires
  ON research_leases(expires_at);

CREATE TABLE IF NOT EXISTS research_notes (
  id             TEXT PRIMARY KEY,
  dataset_id     TEXT NOT NULL,
  region         TEXT NOT NULL,
  delay          INTEGER,
  universe       TEXT,
  worker         TEXT,
  cycle_count    INTEGER,
  summary        TEXT NOT NULL,
  open_questions TEXT,
  tried_families TEXT,
  best_sharpe    REAL,
  best_fitness   REAL,
  failures_json  TEXT,
  history_json   TEXT,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_research_notes_key
  ON research_notes(dataset_id, region, delay, universe);
CREATE INDEX IF NOT EXISTS idx_research_notes_updated
  ON research_notes(updated_at);

CREATE TABLE IF NOT EXISTS forum_posts (
  id          TEXT PRIMARY KEY,
  source_id   TEXT,
  title       TEXT NOT NULL,
  topic       TEXT,
  created_at  TEXT,
  updated_at  TEXT,
  votes       INTEGER,
  comments    INTEGER,
  relevance   INTEGER,
  url         TEXT,
  file_path   TEXT,
  content     TEXT NOT NULL,
  imported_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_forum_posts_topic ON forum_posts(topic);
CREATE INDEX IF NOT EXISTS idx_forum_posts_created ON forum_posts(created_at);

CREATE VIRTUAL TABLE IF NOT EXISTS forum_posts_fts USING fts5(
  title,
  topic,
  content,
  content='forum_posts',
  content_rowid='rowid',
  tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS forum_posts_ai AFTER INSERT ON forum_posts BEGIN
  INSERT INTO forum_posts_fts(rowid, title, topic, content)
  VALUES (new.rowid, new.title, new.topic, new.content);
END;

CREATE TRIGGER IF NOT EXISTS forum_posts_ad AFTER DELETE ON forum_posts BEGIN
  INSERT INTO forum_posts_fts(forum_posts_fts, rowid, title, topic, content)
  VALUES ('delete', old.rowid, old.title, old.topic, old.content);
END;

CREATE TRIGGER IF NOT EXISTS forum_posts_au AFTER UPDATE ON forum_posts BEGIN
  INSERT INTO forum_posts_fts(forum_posts_fts, rowid, title, topic, content)
  VALUES ('delete', old.rowid, old.title, old.topic, old.content);
  INSERT INTO forum_posts_fts(rowid, title, topic, content)
  VALUES (new.rowid, new.title, new.topic, new.content);
END;

CREATE TABLE IF NOT EXISTS spc_prompts (
  id                TEXT PRIMARY KEY,
  platform_id       TEXT,
  name              TEXT NOT NULL,
  prompt            TEXT NOT NULL,
  sample_output     TEXT NOT NULL,
  model_family      TEXT NOT NULL,
  frequency         TEXT NOT NULL,
  weight            REAL DEFAULT 0,
  thesis            TEXT,
  source            TEXT,
  status            TEXT DEFAULT 'ACTIVE',
  last_note         TEXT,
  last_checked_at   TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_spc_prompts_platform ON spc_prompts(platform_id);
CREATE INDEX IF NOT EXISTS idx_spc_prompts_status ON spc_prompts(status);

CREATE TABLE IF NOT EXISTS spc_board_snapshots (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  board         TEXT NOT NULL,
  captured_at   TEXT NOT NULL,
  payload_json  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_spc_board_board ON spc_board_snapshots(board, captured_at);
