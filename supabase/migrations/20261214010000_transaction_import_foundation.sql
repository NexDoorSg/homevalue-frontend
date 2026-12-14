-- Apply as one transaction. Fail closed on name conflicts. No public objects,
-- API roles, live foreign keys, triggers, promotion functions or scheduled jobs.
CREATE SCHEMA transaction_import;
REVOKE ALL ON SCHEMA transaction_import FROM PUBLIC, anon, authenticated, service_role;

CREATE TABLE transaction_import.batches (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source text NOT NULL CHECK (source IN ('data_gov_hdb', 'realis', 'ura_private')),
    source_reference text NOT NULL, -- dataset/export identifier, never a signed URL
    file_sha256 text NOT NULL CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
    parser_version text NOT NULL,
    actor_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    period_start date, -- inclusive month boundaries, never inferred sale days
    period_end date,
    outcome text NOT NULL DEFAULT 'pending'
        CHECK (outcome IN ('pending', 'reconciled', 'review_required', 'failed')),
    failure_code text,
    UNIQUE (source, file_sha256),
    CHECK ((period_start IS NULL) = (period_end IS NULL)),
    CHECK (period_end >= period_start AND extract(day FROM period_start) = 1
                                     AND extract(day FROM period_end) = 1),
    CHECK ((outcome = 'pending') = (finished_at IS NULL)),
    CHECK (finished_at >= created_at),
    CHECK ((outcome = 'failed') = (failure_code IS NOT NULL))
);

-- One row per input occurrence, including invalid and indistinguishable rows.
-- A fingerprint is evidence for comparison, never a global transaction ID.
CREATE TABLE transaction_import.records (
    batch_id uuid NOT NULL REFERENCES transaction_import.batches,
    row_number bigint NOT NULL CHECK (row_number > 0),
    raw_fields jsonb NOT NULL,
    normalised jsonb,
    fingerprint text CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    occurrence bigint CHECK (occurrence > 0),
    result text NOT NULL CHECK (result IN
        ('exact', 'new', 'potential_correction', 'ambiguous', 'invalid')),
    matched_prior boolean NOT NULL DEFAULT false,
    matched_live boolean, -- null when no snapshot was supplied
    validation_codes text[] NOT NULL DEFAULT '{}',
    conflict_codes text[] NOT NULL DEFAULT '{}',
    candidate_live_ids text[] NOT NULL DEFAULT '{}', -- evidence only
    review_status text NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending', 'reviewed', 'not_required')),
    reviewed_by text,
    reviewed_at timestamptz,
    review_note text,
    processed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (batch_id, row_number),
    UNIQUE (batch_id, fingerprint, occurrence),
    CHECK (jsonb_typeof(normalised) = 'object'),
    CHECK (normalised IS NULL OR (CASE normalised->>'precision'
        WHEN 'month' THEN normalised->>'period' ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'
                          AND normalised->>'unit_identity' IS NULL
        WHEN 'day' THEN normalised->>'period' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
        ELSE false END) IS TRUE),
    CHECK (normalised->>'unit_identity' IS NULL OR
           (normalised->>'bulk' IS DISTINCT FROM 'true'
            AND normalised->>'multi_unit' IS DISTINCT FROM 'true')),
    CHECK ((result = 'exact') = (matched_prior OR coalesce(matched_live, false))),
    CHECK (CASE WHEN result = 'invalid'
        THEN normalised IS NULL AND fingerprint IS NULL AND occurrence IS NULL
             AND cardinality(validation_codes) > 0
        ELSE normalised IS NOT NULL AND fingerprint IS NOT NULL AND occurrence IS NOT NULL
        END),
    CHECK (result NOT IN ('potential_correction', 'ambiguous') OR cardinality(conflict_codes) > 0),
    CHECK (review_status <> 'not_required' OR
           (result IN ('exact', 'new') AND cardinality(conflict_codes) = 0
                                      AND cardinality(validation_codes) = 0)),
    CHECK ((review_status = 'reviewed') = (reviewed_at IS NOT NULL)),
    CHECK ((review_status = 'reviewed') = (reviewed_by IS NOT NULL))
);
CREATE INDEX records_fingerprint ON transaction_import.records (fingerprint);

ALTER TABLE transaction_import.batches ENABLE ROW LEVEL SECURITY;
ALTER TABLE transaction_import.records ENABLE ROW LEVEL SECURITY;
ALTER TABLE transaction_import.batches FORCE ROW LEVEL SECURITY;
ALTER TABLE transaction_import.records FORCE ROW LEVEL SECURITY;
-- No application policies. Limit ordinary access to the creating administrator.
CREATE POLICY batch_owner ON transaction_import.batches TO CURRENT_USER USING (true) WITH CHECK (true);
CREATE POLICY record_owner ON transaction_import.records TO CURRENT_USER USING (true) WITH CHECK (true);

-- Derive counts from the same snapshot, including empty and failed batches.
CREATE VIEW transaction_import.batch_counts WITH (security_invoker = true) AS
SELECT b.id AS batch_id, count(r.row_number) AS total,
       count(*) FILTER (WHERE r.result = 'exact') AS exact_matches,
       count(*) FILTER (WHERE r.matched_prior) AS matched_prior,
       count(*) FILTER (WHERE r.matched_live) AS matched_live,
       count(*) FILTER (WHERE r.result = 'new') AS proposed_additions,
       count(*) FILTER (WHERE r.result = 'potential_correction') AS potential_corrections,
       count(*) FILTER (WHERE r.result = 'ambiguous') AS ambiguous,
       count(*) FILTER (WHERE r.result = 'invalid') AS invalid,
       count(*) FILTER (WHERE cardinality(r.conflict_codes) > 0) AS conflicts,
       count(*) FILTER (WHERE r.review_status = 'pending') AS pending_review
FROM transaction_import.batches b
LEFT JOIN transaction_import.records r ON r.batch_id = b.id
GROUP BY b.id;

REVOKE ALL ON ALL TABLES IN SCHEMA transaction_import FROM PUBLIC, anon, authenticated, service_role;
