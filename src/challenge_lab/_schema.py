"""Ordered migrations for the controller database."""

MIGRATIONS = (
    """
    CREATE TABLE artifacts (
        hash TEXT PRIMARY KEY, size INTEGER NOT NULL, created_at TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE campaigns (
        id TEXT PRIMARY KEY, spec_hash TEXT NOT NULL, evaluation_hash TEXT NOT NULL,
        config_hash TEXT NOT NULL, incumbent TEXT REFERENCES artifacts(hash),
        deadline TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'paused',
        revision INTEGER NOT NULL DEFAULT 0, draining INTEGER NOT NULL DEFAULT 0,
        synthetic INTEGER NOT NULL, heartbeat TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE families (
        campaign_id TEXT NOT NULL REFERENCES campaigns(id), id TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, established INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (campaign_id, id)
    );
    CREATE TABLE candidates (
        campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        hash TEXT NOT NULL REFERENCES artifacts(hash), spec_hash TEXT NOT NULL,
        evaluation_hash TEXT NOT NULL, raw_score REAL, ranking REAL,
        validated INTEGER NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
        pinned INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
        PRIMARY KEY (campaign_id, hash)
    );
    CREATE TABLE candidate_parents (
        campaign_id TEXT NOT NULL, candidate_hash TEXT NOT NULL, parent_hash TEXT NOT NULL,
        FOREIGN KEY (campaign_id, candidate_hash) REFERENCES candidates(campaign_id, hash),
        FOREIGN KEY (campaign_id, parent_hash) REFERENCES candidates(campaign_id, hash),
        PRIMARY KEY (campaign_id, candidate_hash, parent_hash)
    );
    CREATE TABLE jobs (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
        campaign_id TEXT NOT NULL REFERENCES campaigns(id), role TEXT NOT NULL,
        parent_job_id TEXT REFERENCES jobs(id), parent_hash TEXT NOT NULL,
        input_hash TEXT NOT NULL, priority INTEGER NOT NULL,
        kind TEXT NOT NULL, family_id TEXT NOT NULL, input TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued', reason TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0, lease_expiry TEXT,
        attempt_limit INTEGER NOT NULL, attempt_number INTEGER NOT NULL, created_at TEXT NOT NULL,
        FOREIGN KEY (campaign_id, family_id) REFERENCES families(campaign_id, id)
    );
    CREATE UNIQUE INDEX unique_job_input
        ON jobs(campaign_id, role, coalesce(parent_job_id, ''), input_hash);
    CREATE INDEX queued_job_order ON jobs(campaign_id, state, priority DESC, sequence);
    CREATE UNIQUE INDEX single_active_job ON jobs((1))
        WHERE state IN ('running', 'reconciling');
    CREATE TABLE attempts (
        id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id),
        number INTEGER NOT NULL, workspace TEXT NOT NULL,
        started_at TEXT NOT NULL, finished_at TEXT, exit_class TEXT,
        usage_status TEXT NOT NULL, output_hash TEXT REFERENCES artifacts(hash),
        evaluation_hash TEXT NOT NULL, model_id TEXT,
        reserved_wall_seconds INTEGER NOT NULL, timeout_seconds INTEGER NOT NULL,
        output_limit INTEGER NOT NULL
    );
    CREATE TABLE trials (
        id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL,
        candidate_hash TEXT NOT NULL, evaluation_hash TEXT NOT NULL,
        case_manifest_hash TEXT NOT NULL, seed INTEGER NOT NULL,
        environment_hash TEXT NOT NULL, repetition INTEGER NOT NULL,
        tier TEXT NOT NULL, raw_score REAL, ranking REAL, valid INTEGER NOT NULL,
        FOREIGN KEY (campaign_id, candidate_hash) REFERENCES candidates(campaign_id, hash),
        UNIQUE (
            campaign_id, candidate_hash, evaluation_hash, case_manifest_hash,
            seed, environment_hash, repetition, tier
        )
    );
    CREATE TABLE events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL,
        actor TEXT NOT NULL, action TEXT NOT NULL, reason TEXT,
        artifact_hash TEXT REFERENCES artifacts(hash), request_id TEXT, job_id TEXT,
        timestamp TEXT NOT NULL
    );
    CREATE INDEX campaign_events ON events(campaign_id, sequence);
    CREATE TABLE commands (
        request_id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        actor TEXT NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL,
        payload_hash TEXT NOT NULL, expected_revision INTEGER NOT NULL,
        state TEXT NOT NULL, initial_receipt TEXT NOT NULL, receipt TEXT NOT NULL
    );
    CREATE INDEX pending_commands ON commands(state);
    CREATE TABLE approvals (
        id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id), hash TEXT NOT NULL,
        bound_scope TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL, resolved_at TEXT, actor TEXT
    );
    CREATE TABLE instructions (
        id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        actor TEXT NOT NULL, priority TEXT NOT NULL, text TEXT NOT NULL, expires_at TEXT,
        state TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE inbox (
        id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        kind TEXT NOT NULL, target TEXT NOT NULL, question TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL
    );
    CREATE TABLE notes (
        id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        text TEXT NOT NULL, status TEXT NOT NULL, actor TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        experiment_ids TEXT NOT NULL
    );
    CREATE TABLE provider_observations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL
            REFERENCES campaigns(id), status TEXT NOT NULL, source TEXT NOT NULL,
        observed_at TEXT NOT NULL, reset_at TEXT
    );
    CREATE TABLE discovered_models (
        campaign_id TEXT NOT NULL REFERENCES campaigns(id), role TEXT NOT NULL,
        model_id TEXT NOT NULL, PRIMARY KEY (campaign_id, role, model_id)
    );
    CREATE TABLE config_revisions (
        campaign_id TEXT NOT NULL REFERENCES campaigns(id), revision INTEGER NOT NULL,
        hash TEXT NOT NULL, limits TEXT NOT NULL, models TEXT NOT NULL, timestamp TEXT NOT NULL,
        PRIMARY KEY (campaign_id, revision)
    );
    CREATE TABLE exports (
        id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        candidate_hash TEXT NOT NULL, source_hash TEXT NOT NULL REFERENCES artifacts(hash),
        manifest_hash TEXT NOT NULL REFERENCES artifacts(hash), created_at TEXT NOT NULL,
        FOREIGN KEY (campaign_id, candidate_hash) REFERENCES candidates(campaign_id, hash)
    );
    """,
    """
    UPDATE attempts SET usage_status = 'not_launched'
    WHERE usage_status = 'local' AND exit_class = 'launch_gate_changed'
      AND finished_at IS NOT NULL;

    UPDATE families SET established = 0
    WHERE established = 1 AND NOT EXISTS (
        SELECT 1 FROM jobs JOIN attempts ON attempts.job_id = jobs.id
        WHERE jobs.campaign_id = families.campaign_id AND jobs.family_id = families.id
          AND attempts.finished_at IS NOT NULL AND attempts.usage_status != 'not_launched'
    );
    """,
    """
    -- Migration 2 handled launch_gate_changed. These legacy outcomes also preceded launch.
    UPDATE attempts SET usage_status = 'not_launched'
    WHERE usage_status = 'local' AND exit_class IN ('shutdown_before_launch', 'launch_failed')
      AND finished_at IS NOT NULL;

    UPDATE families SET established = 0
    WHERE established = 1 AND NOT EXISTS (
        SELECT 1 FROM jobs JOIN attempts ON attempts.job_id = jobs.id
        WHERE jobs.campaign_id = families.campaign_id AND jobs.family_id = families.id
          AND attempts.finished_at IS NOT NULL AND attempts.usage_status != 'not_launched'
    );
    """,
)
