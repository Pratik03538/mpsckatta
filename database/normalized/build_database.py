#!/usr/bin/env python3
"""Build a normalized SQLite MPSC question bank from the audited master CSV.

The source CSV is read-only. Ambiguous subject classifications and MCQs with
structural problems remain in the database, but are excluded from the
student_ready_questions view.
"""
from __future__ import annotations
import argparse
import csv
import json
import math
import os
import sqlite3
import sys
import zipfile
from collections import Counter
from pathlib import Path

DEFAULT_SOURCE = Path('/mnt/data/MPSC_Final_Subjectwise/MASTER_All_Questions_With_Status.csv')
DEFAULT_OUT = Path('/mnt/data/MPSC_Normalized_Database/mpsc_question_bank_final.db')

SCHEMA = r'''PRAGMA foreign_keys = ON;

CREATE TABLE subjects (
    subject_id       INTEGER PRIMARY KEY,
    subject_slug     TEXT NOT NULL UNIQUE,
    subject_name_en  TEXT NOT NULL,
    subject_name_mr  TEXT NOT NULL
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

CREATE TABLE answers (
    answer_id             INTEGER PRIMARY KEY,
    question_id           TEXT NOT NULL UNIQUE REFERENCES questions(question_id) ON DELETE CASCADE,
    correct_option_id     TEXT NOT NULL,
    correct_option_key    TEXT NOT NULL CHECK (correct_option_key IN ('A','B','C','D')),
    correct_answer_text   TEXT NOT NULL,
    FOREIGN KEY (question_id, correct_option_id, correct_option_key)
      REFERENCES options(question_id, option_id, option_key)
);

CREATE INDEX idx_questions_subject ON questions(subject_id);
CREATE INDEX idx_questions_ready_fields ON questions(subject_id, mcq_structure_status, duplicate_option_status, correct_answer_link_status);
CREATE INDEX idx_questions_pyq ON questions(is_pyq, pyq_year);
CREATE INDEX idx_options_question ON options(question_id, sort_order);
CREATE INDEX idx_answers_option ON answers(correct_option_id);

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

CREATE VIEW student_ready_questions AS
SELECT * FROM v_question_bank_flat
WHERE subject_id IS NOT NULL
  AND mcq_structure_status = 'PASS'
  AND duplicate_option_status = 'OK'
  AND correct_answer_link_status = 'OK'
  AND correct_option_id IS NOT NULL
  AND option_a IS NOT NULL AND option_b IS NOT NULL
  AND option_c IS NOT NULL AND option_d IS NOT NULL;

CREATE VIEW review_questions AS
SELECT * FROM v_question_bank_flat
WHERE subject_id IS NULL
   OR mcq_structure_status <> 'PASS'
   OR duplicate_option_status <> 'OK'
   OR correct_answer_link_status <> 'OK';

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
'''

FIELDS = [
    'id','source_subject_slug_original','assigned_subject_slug_final',
    'assigned_subject_name_en_final','assigned_subject_name_mr_final',
    'classification_method_final','classification_confidence_final',
    'classification_evidence_final','model_suggested_subject_slug','model_margin',
    'question_mr','question_en','option_a','option_b','option_c','option_d',
    'correct_option','correct_answer_text','explanation_mr','explanation_en',
    'is_pyq','pyq_exam','pyq_year','difficulty','times_served','times_attempted',
    'times_correct','is_published','created_at','updated_at',
    'source_topic_slug_original','topic_mapping_final_status','mcq_structure_final_status',
    'duplicate_option_final_status','correct_answer_field_link_status',
    'duplicate_question_text','question_duplicate_group','question_duplicate_group_size',
    'audit_status','audit_errors','audit_warnings','question_cleanup_status',
    'question_cleanup_warning'
]

def s(row, key):
    return (row.get(key) or '').strip()

def int_or_none(v):
    v=(v or '').strip()
    if not v: return None
    try:
        f=float(v)
        if math.isfinite(f) and f.is_integer(): return int(f)
    except ValueError:
        pass
    raise ValueError(f'Expected integer-like value, got {v!r}')

def float_or_none(v):
    v=(v or '').strip()
    if not v: return None
    x=float(v)
    if not math.isfinite(x): raise ValueError(f'Non-finite number: {v!r}')
    return x

def bool_or_none(v):
    n=int_or_none(v)
    if n is None: return None
    if n not in (0,1): raise ValueError(f'Expected 0/1 boolean, got {v!r}')
    return n

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--source',type=Path,default=DEFAULT_SOURCE)
    ap.add_argument('--output',type=Path,default=DEFAULT_OUT)
    args=ap.parse_args()
    src=args.source.resolve(); out=args.output.resolve()
    if not src.is_file(): raise SystemExit(f'Source CSV not found: {src}')
    out.parent.mkdir(parents=True,exist_ok=True)
    if out.exists(): out.unlink()

    with src.open('r',encoding='utf-8-sig',newline='') as f:
        reader=csv.DictReader(f)
        missing=[x for x in FIELDS if x not in (reader.fieldnames or [])]
        if missing: raise SystemExit(f'Missing master CSV columns: {missing}')
        rows=list(reader)
    if not rows: raise SystemExit('Source CSV is empty')

    # Build a collision-free, stable subject key map from the assigned slug.
    subject_info={}
    for r in rows:
        slug=s(r,'assigned_subject_slug_final')
        if slug:
            en=s(r,'assigned_subject_name_en_final')
            mr=s(r,'assigned_subject_name_mr_final')
            if slug in subject_info and subject_info[slug] != (en,mr):
                raise SystemExit(f'Conflicting names for subject slug {slug}: {subject_info[slug]} vs {(en,mr)}')
            subject_info[slug]=(en,mr)
    ordered=sorted(subject_info)
    subject_id_by_slug={slug:i+1 for i,slug in enumerate(ordered)}

    con=sqlite3.connect(out)
    con.execute('PRAGMA foreign_keys=ON')
    con.execute('PRAGMA journal_mode=DELETE')
    con.execute('PRAGMA synchronous=FULL')
    con.executescript(SCHEMA)
    con.execute('BEGIN')
    try:
        con.executemany('INSERT INTO subjects(subject_id,subject_slug,subject_name_en,subject_name_mr) VALUES(?,?,?,?)',
            [(subject_id_by_slug[k],k,subject_info[k][0],subject_info[k][1]) for k in ordered])

        seen=set(); q_rows=[]; o_rows=[]; a_rows=[]
        for r in rows:
            qid=s(r,'id')
            if not qid: raise ValueError('Blank question ID')
            if qid in seen: raise ValueError(f'Duplicate question ID: {qid}')
            seen.add(qid)
            slug=s(r,'assigned_subject_slug_final')
            sid=subject_id_by_slug.get(slug) if slug else None
            stem=s(r,'question_mr')
            if not stem: raise ValueError(f'Blank Marathi question stem for {qid}')
            option_values={k:s(r,'option_'+k.lower()) for k in 'ABCD'}
            if any(not option_values[k] for k in 'ABCD'):
                raise ValueError(f'Missing option text for question {qid}: {option_values}')
            correct_key=s(r,'correct_option').upper()
            if correct_key not in 'ABCD' or len(correct_key)!=1:
                raise ValueError(f'Invalid correct option for {qid}: {correct_key!r}')
            correct_text=s(r,'correct_answer_text')
            if option_values[correct_key] != correct_text:
                raise ValueError(f'Correct answer text mismatch for {qid}: key={correct_key}, option={option_values[correct_key]!r}, answer={correct_text!r}')

            q_rows.append((
                qid,sid,s(r,'source_subject_slug_original') or None,
                s(r,'source_topic_slug_original') or None,stem,s(r,'question_en'),
                s(r,'explanation_mr'),s(r,'explanation_en'),
                s(r,'classification_method_final'),s(r,'classification_confidence_final'),
                s(r,'classification_evidence_final'),s(r,'model_suggested_subject_slug'),
                float_or_none(r.get('model_margin')),
                s(r,'topic_mapping_final_status'),s(r,'mcq_structure_final_status'),
                s(r,'duplicate_option_final_status'),s(r,'correct_answer_field_link_status'),
                1 if s(r,'duplicate_question_text').lower() in ('1','true','yes') else 0,
                s(r,'question_duplicate_group'),int_or_none(r.get('question_duplicate_group_size')),
                s(r,'audit_status'),s(r,'audit_errors'),s(r,'audit_warnings'),
                s(r,'question_cleanup_status'),s(r,'question_cleanup_warning'),
                bool_or_none(r.get('is_pyq')),s(r,'pyq_exam'),int_or_none(r.get('pyq_year')),
                float_or_none(r.get('difficulty')),int_or_none(r.get('times_served')),
                int_or_none(r.get('times_attempted')),int_or_none(r.get('times_correct')),
                bool_or_none(r.get('is_published')),s(r,'created_at'),s(r,'updated_at')
            ))
            for pos,key in enumerate('ABCD',1):
                oid=f'{qid}:{key}'
                o_rows.append((oid,qid,key,option_values[key],pos))
            a_rows.append((None,qid,f'{qid}:{correct_key}',correct_key,correct_text))

        q_sql='INSERT INTO questions VALUES ('+','.join('?' for _ in range(35))+')'
        con.executemany(q_sql,q_rows)
        con.executemany('INSERT INTO options(option_id,question_id,option_key,option_text,sort_order) VALUES(?,?,?,?,?)',o_rows)
        con.executemany('INSERT INTO answers(answer_id,question_id,correct_option_id,correct_option_key,correct_answer_text) VALUES(?,?,?,?,?)',a_rows)
        con.commit()
    except Exception:
        con.rollback(); con.close()
        if out.exists(): out.unlink()
        raise

    # DB-level and semantic validation.
    con.execute('ANALYZE')
    con.commit()
    integrity=con.execute('PRAGMA integrity_check').fetchone()[0]
    fk_errors=con.execute('PRAGMA foreign_key_check').fetchall()
    counts={
        'subjects':con.execute('SELECT COUNT(*) FROM subjects').fetchone()[0],
        'questions':con.execute('SELECT COUNT(*) FROM questions').fetchone()[0],
        'options':con.execute('SELECT COUNT(*) FROM options').fetchone()[0],
        'answers':con.execute('SELECT COUNT(*) FROM answers').fetchone()[0],
        'assigned_questions':con.execute('SELECT COUNT(*) FROM questions WHERE subject_id IS NOT NULL').fetchone()[0],
        'subject_review_questions':con.execute('SELECT COUNT(*) FROM questions WHERE subject_id IS NULL').fetchone()[0],
        'student_ready_questions':con.execute('SELECT COUNT(*) FROM student_ready_questions').fetchone()[0],
        'structural_review_questions':con.execute("SELECT COUNT(*) FROM questions WHERE mcq_structure_status <> 'PASS' OR duplicate_option_status <> 'OK'").fetchone()[0],
        'duplicate_option_questions':con.execute("SELECT COUNT(*) FROM questions WHERE duplicate_option_status <> 'OK'").fetchone()[0],
        'correct_answer_mismatches':con.execute('''SELECT COUNT(*) FROM answers a JOIN options o ON o.option_id=a.correct_option_id
          WHERE a.question_id<>o.question_id OR a.correct_option_key<>o.option_key OR a.correct_answer_text<>o.option_text''').fetchone()[0],
        'questions_with_not_four_options':con.execute('''SELECT COUNT(*) FROM questions q LEFT JOIN options o ON o.question_id=q.question_id
          GROUP BY q.question_id HAVING COUNT(o.option_id)<>4''').fetchall(),
        'duplicate_question_ids':con.execute('SELECT COUNT(*)-COUNT(DISTINCT question_id) FROM questions').fetchone()[0],
    }
    subject_counts=[dict(zip(['subject_id','subject_slug','subject_name_en','subject_name_mr','assigned_questions','structurally_clean_questions','structural_review_questions'],row))
      for row in con.execute('SELECT subject_id,subject_slug,subject_name_en,subject_name_mr,assigned_questions,structurally_clean_questions,structural_review_questions FROM subject_question_counts ORDER BY subject_slug')]
    checks={
      'integrity_check_ok':integrity=='ok',
      'foreign_key_errors_zero':len(fk_errors)==0,
      'one_option_set_per_question':counts['options']==counts['questions']*4 and not counts['questions_with_not_four_options'],
      'one_answer_per_question':counts['answers']==counts['questions'],
      'no_duplicate_question_ids':counts['duplicate_question_ids']==0,
      'correct_option_references_valid':counts['correct_answer_mismatches']==0,
      'source_row_count_preserved':counts['questions']==len(rows),
      'student_ready_count_matches_expected':counts['student_ready_questions']==22965,
    }
    report={
      'database_file':out.name,
      'source_file':str(src),
      'source_rows':len(rows),
      'counts':counts,
      'subject_counts':subject_counts,
      'integrity_check':integrity,
      'foreign_key_error_count':len(fk_errors),
      'checks':checks,
      'all_checks_passed':all(checks.values()),
      'notes':[
        'This database includes all source master rows. Questions without a confidently assigned subject remain with subject_id NULL and are visible in review_questions.',
        'student_ready_questions is a convenience view limited to questions with an assigned subject and passing MCQ structure/answer-link checks.',
        'Correct-option linkage is structurally validated against source option text; factual correctness of the answer is not certified against official MPSC final answer keys.',
        'Source topic taxonomy is retained as source metadata only; corrupted/collided topic labels are not presented as verified topics.'
      ]
    }
    if not all(checks.values()):
        con.close()
        raise SystemExit('Database validation failed: '+json.dumps(report,ensure_ascii=False,indent=2))
    con.execute('PRAGMA user_version=1')
    con.commit(); con.close()
    report_path=out.with_name('VALIDATION_REPORT.json')
    report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__=='__main__':
    main()
