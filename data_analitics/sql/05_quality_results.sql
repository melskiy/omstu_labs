SELECT pg_advisory_xact_lock(hashtext('quality.check_results'));

CREATE SCHEMA IF NOT EXISTS quality;

CREATE TABLE IF NOT EXISTS quality.check_results (
    run_id UUID NOT NULL,
    executed_at TIMESTAMPTZ NOT NULL,
    check_code TEXT NOT NULL,
    check_name TEXT NOT NULL,
    layer TEXT NOT NULL CHECK (layer IN ('SOURCE', 'STAGING', 'ODS', 'DDS', 'DM')),
    p_sdt DATE,
    p_edt DATE,
    actual JSONB,
    status TEXT NOT NULL CHECK (status IN ('passed', 'failed', 'not_executed')),
    details TEXT NOT NULL,
    run_label TEXT NOT NULL,
    PRIMARY KEY (run_id, check_code),
    CHECK ((p_sdt IS NULL AND p_edt IS NULL) OR
           (p_sdt IS NOT NULL AND p_edt IS NOT NULL AND p_sdt <= p_edt))
);

CREATE INDEX IF NOT EXISTS idx_quality_results_history
    ON quality.check_results (executed_at DESC);
