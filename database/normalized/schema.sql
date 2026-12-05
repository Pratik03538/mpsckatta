PRAGMA foreign_keys=ON;

CREATE TABLE answers (
    answer_id             INTEGER PRIMARY KEY,
    question_id           TEXT NOT NULL UNIQUE REFERENCES questions(question_id) ON DELETE CASCADE,
    correct_option_id     TEXT NOT NULL,
    correct_option_key    TEXT NOT NULL CHECK (correct_option_key IN ('A','B','C','D')),
    correct_answer_text   TEXT NOT NULL,
    FOREIGN KEY (question_id, correct_option_id, correct_option_key)
      REFERENCES options(question_id, option_id, option_key)
);

CREATE TABLE options (
    option_id      TEXT PRIMARY KEY,
    question_id    TEXT NOT NULL REFERENCES questions(question_id) ON DELETE CASCADE,
    option_key     TEXT NOT NULL CHECK (option_key IN ('A','B','C','D')),
    option_text    TEXT NOT NULL,
    sort_order     INTEGER NOT NULL CHECK (sort_order BETWEEN 1 AND 4),
    UNIQUE (question_id, option_key),
    UNIQUE (question_id, option_id, option_key),
    UNIQUE (question_id, sort_order),
    CHECK (option_text <> '')
);

CREATE TABLE questions (
    question_id                    TEXT PRIMARY KEY,
    subject_id                     INTEGER NULL REFERENCES subjects(subject_id),
    source_subject_slug            TEXT,
    source_topic_slug              TEXT,
    question_text_mr               TEXT NOT NULL,
    question_text_en               TEXT NOT NULL DEFAULT '',
    explanation_mr                 TEXT NOT NULL DEFAULT '',
    explanation_en                 TEXT NOT NULL DEFAULT '',
    classification_method          TEXT NOT NULL DEFAULT '',
    classification_confidence      TEXT NOT NULL DEFAULT '',
    classification_evidence        TEXT NOT NULL DEFAULT '',
    suggested_subject_slug         TEXT NOT NULL DEFAULT '',
    model_margin                   REAL,
    topic_mapping_status           TEXT NOT NULL DEFAULT '',
    mcq_structure_status           TEXT NOT NULL DEFAULT '',
    duplicate_option_status        TEXT NOT NULL DEFAULT '',
    correct_answer_link_status     TEXT NOT NULL DEFAULT '',
    duplicate_question_text        INTEGER NOT NULL DEFAULT 0 CHECK (duplicate_question_text IN (0,1)),
    duplicate_group_id             TEXT NOT NULL DEFAULT '',
    duplicate_group_size           INTEGER,
    audit_status                   TEXT NOT NULL DEFAULT '',
    audit_errors                   TEXT NOT NULL DEFAULT '',
    audit_warnings                 TEXT NOT NULL DEFAULT '',
    question_cleanup_status        TEXT NOT NULL DEFAULT '',
    question_cleanup_warning       TEXT NOT NULL DEFAULT '',
    is_pyq                         INTEGER CHECK (is_pyq IN (0,1) OR is_pyq IS NULL),
    pyq_exam                       TEXT NOT NULL DEFAULT '',
    pyq_year                       INTEGER,
    difficulty                     REAL,
    times_served                   INTEGER,
    times_attempted                INTEGER,
    times_correct                  INTEGER,
    is_published                   INTEGER CHECK (is_published IN (0,1) OR is_published IS NULL),
    created_at                     TEXT NOT NULL DEFAULT '',
    updated_at                     TEXT NOT NULL DEFAULT '',
    CHECK (question_text_mr <> '')
);

CREATE TABLE subjects (
    subject_id       INTEGER PRIMARY KEY,
    subject_slug     TEXT NOT NULL UNIQUE,
    subject_name_en  TEXT NOT NULL,
    subject_name_mr  TEXT NOT NULL
);

CREATE INDEX idx_answers_option ON answers(correct_option_id);

CREATE INDEX idx_options_question ON options(question_id, sort_order);

CREATE INDEX idx_questions_pyq ON questions(is_pyq, pyq_year);

CREATE INDEX idx_questions_ready_fields ON questions(subject_id, mcq_structure_status, duplicate_option_status, correct_answer_link_status);

CREATE INDEX idx_questions_subject ON questions(subject_id);

CREATE VIEW review_questions AS
SELECT * FROM v_question_bank_flat
WHERE subject_id IS NULL
   OR mcq_structure_status <> 'PASS'
   OR duplicate_option_status <> 'OK'
   OR correct_answer_link_status <> 'OK';

CREATE VIEW student_ready_questions AS
SELECT * FROM v_question_bank_flat
WHERE subject_id IS NOT NULL
  AND mcq_structure_status = 'PASS'
  AND duplicate_option_status = 'OK'
  AND correct_answer_link_status = 'OK'
  AND correct_option_id IS NOT NULL
  AND option_a IS NOT NULL AND option_b IS NOT NULL
  AND option_c IS NOT NULL AND option_d IS NOT NULL;

CREATE VIEW subject_question_counts AS
SELECT
    s.subject_id, s.subject_slug, s.subject_name_en, s.subject_name_mr,
    COUNT(q.question_id) AS assigned_questions,
    SUM(CASE WHEN q.mcq_structure_status='PASS'
              AND q.duplicate_option_status='OK'
              AND q.correct_answer_link_status='OK' THEN 1 ELSE 0 END) AS structurally_clean_questions,
    SUM(CASE WHEN q.mcq_structure_status<>'PASS'
              OR q.duplicate_option_status<>'OK'
              OR q.correct_answer_link_status<>'OK' THEN 1 ELSE 0 END) AS structural_review_questions
FROM subjects s
LEFT JOIN questions q ON q.subject_id=s.subject_id
GROUP BY s.subject_id, s.subject_slug, s.subject_name_en, s.subject_name_mr;

CREATE VIEW v_question_bank_flat AS
SELECT
    q.question_id,
    s.subject_id,
    s.subject_slug,
    s.subject_name_en,
    s.subject_name_mr,
    q.source_subject_slug,
    q.source_topic_slug,
    q.question_text_mr,
    q.question_text_en,
    oa.option_id AS option_a_id, oa.option_text AS option_a,
    ob.option_id AS option_b_id, ob.option_text AS option_b,
    oc.option_id AS option_c_id, oc.option_text AS option_c,
    od.option_id AS option_d_id, od.option_text AS option_d,
    a.correct_option_id,
    a.correct_option_key,
    a.correct_answer_text,
    q.explanation_mr,
    q.explanation_en,
    q.is_pyq, q.pyq_exam, q.pyq_year, q.difficulty,
    q.classification_method, q.classification_confidence,
    q.classification_evidence, q.model_margin,
    q.topic_mapping_status, q.mcq_structure_status,
    q.duplicate_option_status, q.correct_answer_link_status,
    q.duplicate_question_text, q.duplicate_group_id, q.duplicate_group_size,
    q.audit_status, q.audit_errors, q.audit_warnings,
    q.question_cleanup_status, q.question_cleanup_warning,
    q.created_at, q.updated_at
FROM questions q
LEFT JOIN subjects s ON s.subject_id = q.subject_id
LEFT JOIN options oa ON oa.question_id=q.question_id AND oa.option_key='A'
LEFT JOIN options ob ON ob.question_id=q.question_id AND ob.option_key='B'
LEFT JOIN options oc ON oc.question_id=q.question_id AND oc.option_key='C'
LEFT JOIN options od ON od.question_id=q.question_id AND od.option_key='D'
LEFT JOIN answers a ON a.question_id=q.question_id;
