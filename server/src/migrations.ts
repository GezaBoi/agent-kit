export const initialMigration = `
  CREATE TABLE IF NOT EXISTS orgs (id TEXT PRIMARY KEY);
  CREATE TABLE IF NOT EXISTS persons (
    org TEXT NOT NULL REFERENCES orgs, id TEXT NOT NULL, name TEXT, redirect TEXT, deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (org, id), FOREIGN KEY (org, redirect) REFERENCES persons,
    CHECK (redirect IS NULL OR (redirect <> id AND name IS NULL AND deleted = 0)),
    CHECK (deleted = 0 OR name IS NULL)
  );
  CREATE TABLE IF NOT EXISTS org_members (
    org TEXT NOT NULL, person TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'member')),
    PRIMARY KEY (org, person), FOREIGN KEY (org, person) REFERENCES persons
  );
  CREATE TABLE IF NOT EXISTS projects (
    org TEXT NOT NULL REFERENCES orgs, id TEXT NOT NULL, owner TEXT,
    PRIMARY KEY (org, id), FOREIGN KEY (org, owner) REFERENCES org_members
  );
  CREATE TABLE IF NOT EXISTS project_members (
    org TEXT NOT NULL, project TEXT NOT NULL, person TEXT NOT NULL,
    PRIMARY KEY (org, project, person), FOREIGN KEY (org, project) REFERENCES projects,
    FOREIGN KEY (org, person) REFERENCES org_members
  );
  CREATE TABLE IF NOT EXISTS accounts (
    org TEXT NOT NULL, person TEXT NOT NULL, type TEXT NOT NULL, instance TEXT NOT NULL, handle TEXT NOT NULL,
    verified INTEGER NOT NULL CHECK (verified IN (0, 1)),
    PRIMARY KEY (org, type, instance, handle), FOREIGN KEY (org, person) REFERENCES persons
  );
  CREATE TABLE IF NOT EXISTS aliases (
    org TEXT NOT NULL, person TEXT NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY (org, person, label), FOREIGN KEY (org, person) REFERENCES persons
  );
  CREATE TABLE IF NOT EXISTS board_records (
    org TEXT NOT NULL, project TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (org, project, key), FOREIGN KEY (org, project) REFERENCES projects
  );
  CREATE TABLE IF NOT EXISTS board_sources (
    org TEXT NOT NULL, project TEXT NOT NULL, source TEXT NOT NULL, shape TEXT NOT NULL,
    PRIMARY KEY (org, project, source), FOREIGN KEY (org, project) REFERENCES projects
  );
  CREATE TABLE IF NOT EXISTS erased_labels (
    org TEXT NOT NULL, digest TEXT NOT NULL, person TEXT NOT NULL,
    PRIMARY KEY (org, digest, person), FOREIGN KEY (org, person) REFERENCES persons
  );
  CREATE TABLE IF NOT EXISTS erasure_key (id INTEGER PRIMARY KEY CHECK (id = 1), key TEXT NOT NULL);
  CREATE TABLE IF NOT EXISTS registry_events (
    org TEXT NOT NULL REFERENCES orgs, actor TEXT NOT NULL, action TEXT NOT NULL, person TEXT NOT NULL, target TEXT
  );

`;

export const authMigration = `
  CREATE TABLE auth_challenges (
    state TEXT PRIMARY KEY, browser TEXT NOT NULL, provider TEXT NOT NULL,
    verifier TEXT NOT NULL, nonce TEXT NOT NULL, invite TEXT, expires BIGINT NOT NULL
  );
  CREATE TABLE auth_invites (
    digest TEXT PRIMARY KEY, org TEXT NOT NULL, project TEXT NOT NULL, person TEXT NOT NULL, issuer TEXT NOT NULL,
    expires BIGINT NOT NULL, FOREIGN KEY (org, project) REFERENCES projects,
    FOREIGN KEY (org, person) REFERENCES persons
  );
  CREATE TABLE auth_sessions (
    digest TEXT PRIMARY KEY, csrf TEXT NOT NULL, org TEXT NOT NULL, person TEXT NOT NULL,
    provider TEXT NOT NULL, instance TEXT NOT NULL, subject TEXT NOT NULL,
    idle BIGINT NOT NULL, expires BIGINT NOT NULL,
    FOREIGN KEY (org, person) REFERENCES persons
  );
  CREATE TABLE auth_events (
    org TEXT NOT NULL, person TEXT, action TEXT NOT NULL, target TEXT
  );
`;

export const enrollmentMigration = `
  CREATE TABLE auth_enrollments (
    org TEXT NOT NULL, provider TEXT NOT NULL, instance TEXT NOT NULL, subject TEXT NOT NULL,
    person TEXT NOT NULL, method TEXT NOT NULL CHECK (method IN ('bootstrap', 'invite')),
    enrolled_at BIGINT NOT NULL,
    PRIMARY KEY (org, provider, instance, subject), FOREIGN KEY (org, person) REFERENCES persons
  );
  CREATE TABLE auth_bootstraps (org TEXT PRIMARY KEY REFERENCES orgs);
  ALTER TABLE auth_events ADD COLUMN happened_at BIGINT;
  ALTER TABLE auth_events ADD COLUMN previous_role TEXT;
  ALTER TABLE auth_events ADD COLUMN resulting_role TEXT;
  DELETE FROM auth_sessions;
  DELETE FROM auth_challenges;
  DELETE FROM auth_invites;
`;

export const mirrorMigration = `
  CREATE TABLE mirror_grants (
    org TEXT NOT NULL, id TEXT NOT NULL, issuer TEXT NOT NULL, label TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE, revoked INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (org, id), FOREIGN KEY (org, issuer) REFERENCES persons
  );
  CREATE TABLE mirror_grant_projects (
    org TEXT NOT NULL, grant_id TEXT NOT NULL, project TEXT NOT NULL,
    PRIMARY KEY (org, grant_id, project),
    FOREIGN KEY (org, grant_id) REFERENCES mirror_grants,
    FOREIGN KEY (org, project) REFERENCES projects
  );
  CREATE TABLE mirror_sources (
    org TEXT NOT NULL, project TEXT NOT NULL, source TEXT NOT NULL, grant_id TEXT NOT NULL,
    revision BIGINT NOT NULL, machine TEXT, last_pushed TEXT, board TEXT,
    PRIMARY KEY (org, project, source),
    FOREIGN KEY (org, project) REFERENCES projects,
    FOREIGN KEY (org, grant_id, project) REFERENCES mirror_grant_projects
  );
  CREATE TABLE mirror_history (
    org TEXT NOT NULL, project TEXT NOT NULL, source TEXT NOT NULL, revision BIGINT NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('pushed', 'removed')), records INTEGER NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (org, project, source, revision),
    FOREIGN KEY (org, project, source) REFERENCES mirror_sources
  );
`;

export const mirrorAnswersMigration = `
  ALTER TABLE mirror_grant_projects ADD COLUMN receive_answers INTEGER NOT NULL DEFAULT 0;
  CREATE TABLE mirror_answer_events (
    org TEXT NOT NULL, project TEXT NOT NULL, sequence BIGINT NOT NULL,
    source TEXT NOT NULL, deliverable TEXT NOT NULL, question TEXT NOT NULL, question_version TEXT NOT NULL,
    actor TEXT NOT NULL, text TEXT, note TEXT, other INTEGER NOT NULL, created_at TEXT NOT NULL,
    status TEXT NOT NULL, updated_at TEXT NOT NULL, retry_of BIGINT,
    PRIMARY KEY (org, project, sequence),
    FOREIGN KEY (org, project, source) REFERENCES mirror_sources,
    FOREIGN KEY (org, actor) REFERENCES persons
  );
  CREATE INDEX mirror_answers_source ON mirror_answer_events (org, project, source, sequence);
  CREATE UNIQUE INDEX mirror_one_pending_answer ON mirror_answer_events
    (org, project, source, deliverable, question) WHERE status = 'pending';
`;

export const mirrorAssetsMigration = `
  ALTER TABLE mirror_answer_events ADD COLUMN feedback TEXT;
  ALTER TABLE mirror_answer_events ADD COLUMN entry_kind TEXT NOT NULL DEFAULT 'answer' CHECK (entry_kind IN ('answer', 'feedback'));
  DROP INDEX mirror_one_pending_answer;
  CREATE UNIQUE INDEX mirror_one_pending_answer ON mirror_answer_events
    (org, project, source, deliverable, question) WHERE status = 'pending' AND entry_kind = 'answer';
  CREATE TABLE mirror_assets (
    org TEXT NOT NULL, project TEXT NOT NULL, hash TEXT NOT NULL, mime TEXT NOT NULL,
    bytes BYTEA NOT NULL, size INTEGER NOT NULL,
    PRIMARY KEY (org, project, hash), FOREIGN KEY (org, project) REFERENCES projects
  );
  CREATE TABLE mirror_asset_inputs (
    org TEXT NOT NULL, project TEXT NOT NULL, input_hash TEXT NOT NULL, hash TEXT NOT NULL,
    PRIMARY KEY (org, project, input_hash),
    FOREIGN KEY (org, project, hash) REFERENCES mirror_assets ON DELETE CASCADE
  );
  CREATE TABLE mirror_asset_staging (
    org TEXT NOT NULL, project TEXT NOT NULL, hash TEXT NOT NULL, source TEXT NOT NULL,
    grant_id TEXT NOT NULL, expires BIGINT NOT NULL,
    PRIMARY KEY (org, project, hash, source, grant_id),
    FOREIGN KEY (org, project, hash) REFERENCES mirror_assets,
    FOREIGN KEY (org, grant_id, project) REFERENCES mirror_grant_projects
  );
  CREATE TABLE mirror_asset_refs (
    org TEXT NOT NULL, project TEXT NOT NULL, source TEXT NOT NULL,
    deliverable TEXT NOT NULL, question TEXT NOT NULL, hash TEXT NOT NULL,
    PRIMARY KEY (org, project, source, deliverable, question, hash),
    FOREIGN KEY (org, project, source) REFERENCES mirror_sources,
    FOREIGN KEY (org, project, hash) REFERENCES mirror_assets
  );
  CREATE TABLE mirror_asset_erasures (
    org TEXT NOT NULL, project TEXT NOT NULL, hash TEXT NOT NULL, erased_at TEXT NOT NULL,
    PRIMARY KEY (org, project, hash), FOREIGN KEY (org, project) REFERENCES projects
  );
`;

export const mirrorRoutingMigration = `
  ALTER TABLE auth_challenges ADD COLUMN return_to TEXT;
  ALTER TABLE mirror_sources ADD COLUMN routing_version INTEGER NOT NULL DEFAULT 1;
  ALTER TABLE mirror_sources ADD COLUMN source_person TEXT;
  ALTER TABLE mirror_answer_events ADD COLUMN routing_version INTEGER NOT NULL DEFAULT 1;
  ALTER TABLE mirror_answer_events ADD COLUMN requester_person TEXT;
  ALTER TABLE mirror_answer_events ADD COLUMN authority_person TEXT;
  ALTER TABLE mirror_answer_events ADD COLUMN authority_kind TEXT CHECK (authority_kind IN ('project_owner', 'source_holder'));
  ALTER TABLE mirror_answer_events ADD COLUMN source_person TEXT;
  ALTER TABLE mirror_answer_events ADD COLUMN consent_revision BIGINT;
  ALTER TABLE mirror_answer_events ADD COLUMN displayed_version TEXT;
  CREATE INDEX mirror_answers_question ON mirror_answer_events (org, project, source, deliverable, question, sequence);
  UPDATE mirror_answer_events SET status = 'review_required'
  WHERE status IN ('pending', 'uncertain');
  CREATE TABLE mirror_decision_consents (
    org TEXT NOT NULL, project TEXT NOT NULL, source TEXT NOT NULL,
    deliverable TEXT NOT NULL, question TEXT NOT NULL, question_version TEXT NOT NULL,
    source_person TEXT NOT NULL, decision_person TEXT NOT NULL,
    authority TEXT NOT NULL CHECK (authority IN ('project_owner', 'source_holder')),
    revision BIGINT NOT NULL, approved_at TEXT NOT NULL, withdrawn_at TEXT,
    PRIMARY KEY (org, project, source, deliverable, question, question_version),
    FOREIGN KEY (org, project, source) REFERENCES mirror_sources,
    FOREIGN KEY (org, source_person) REFERENCES persons,
    FOREIGN KEY (org, decision_person) REFERENCES persons
  );
  CREATE TABLE mirror_question_inputs (
    org TEXT NOT NULL, project TEXT NOT NULL, source TEXT NOT NULL, id TEXT NOT NULL,
    deliverable TEXT NOT NULL, question TEXT NOT NULL, question_version TEXT NOT NULL,
    requester_person TEXT NOT NULL, actor TEXT NOT NULL, text TEXT, note TEXT,
    other INTEGER NOT NULL, feedback TEXT, decision_sequence BIGINT, created_at TEXT NOT NULL,
    PRIMARY KEY (org, project, source, id),
    FOREIGN KEY (org, project, source) REFERENCES mirror_sources,
    FOREIGN KEY (org, requester_person) REFERENCES persons,
    FOREIGN KEY (org, actor) REFERENCES persons,
    FOREIGN KEY (org, project, decision_sequence) REFERENCES mirror_answer_events,
    CHECK (text IS NOT NULL OR feedback IS NOT NULL)
  );
  CREATE INDEX mirror_input_inbox ON mirror_question_inputs (org, requester_person, created_at, id);
`;

export const mirrorReceiptMigration = `
  ALTER TABLE mirror_sources ADD COLUMN receipt_version INTEGER NOT NULL DEFAULT 0;
  ALTER TABLE mirror_sources ADD COLUMN answer_ack BIGINT NOT NULL DEFAULT 0;
  ALTER TABLE mirror_asset_refs ADD COLUMN input_hashes TEXT;
  ALTER TABLE mirror_answer_events ADD COLUMN reference TEXT;
  ALTER TABLE mirror_answer_events ADD COLUMN event_binding TEXT;
  ALTER TABLE mirror_answer_events ADD COLUMN terminal_proof TEXT;
  CREATE UNIQUE INDEX mirror_answer_reference ON mirror_answer_events (reference);
  UPDATE mirror_answer_events SET status = 'review_required', text = NULL, note = NULL, feedback = NULL
  WHERE status IN ('pending', 'uncertain');
`;

export const erasureSweepMigration = `
  CREATE TABLE erasure_sweep (org TEXT PRIMARY KEY REFERENCES orgs);
  INSERT INTO erasure_sweep SELECT DISTINCT org FROM erased_labels;
`;
