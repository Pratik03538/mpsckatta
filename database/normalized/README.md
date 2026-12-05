# MPSC Normalized Question Bank (SQLite)

## Files

- `mpsc_question_bank_final.db` — SQLite database containing all 25,181 source questions.
- `schema.sql` — tables, indexes, and views.
- `queries.sql` — sample queries for subject/question/options/correct-answer lookups.
- `build_database.py` — reproducible importer; source CSV is read-only.
- `VALIDATION_REPORT.json` — final build counts and validation results.

## Data model

The database is normalized into four core tables:

1. `subjects`: one row per assigned subject. `subject_id` is the primary key; `subject_slug` is unique.
2. `questions`: one row per source `question_id`. `subject_id` references `subjects`; it is `NULL` only when subject assignment is pending manual review.
3. `options`: exactly four rows per question (`A`, `B`, `C`, `D`). Each option has its own stable `option_id`, formatted as `<question_id>:<A|B|C|D>`.
4. `answers`: one row per question. `correct_option_id` references the matching option belonging to the same question; `correct_option_key` and `correct_answer_text` are also stored.

The schema uses primary keys, unique constraints, check constraints, foreign keys and indexes. All option rows remain separate from question stems, so options are not embedded in question text in this database model.

## Important views

- `student_ready_questions`: questions with a subject assignment and passing MCQ/answer-link structural checks. Current count: **22,965**.
- `review_questions`: unassigned-subject questions or questions with structural issues. Current count: **2,216**.
- `v_question_bank_flat`: convenience view returning one row per question with A-D options and option IDs in columns.
- `subject_question_counts`: assigned and structurally clean counts by subject.

All 25,181 source records are kept in `questions`. Of these, 2,111 have no confident final subject assignment and have `subject_id = NULL`; do not treat these as student-ready. 116 records have duplicate-option/MCQ structural flags. Because some of those overlap the unassigned group, the combined review view contains 2,216 rows.

## Example: get one question with its options and correct option ID

```sql
SELECT
    q.question_id,
    s.subject_name_en,
    s.subject_name_mr,
    q.question_text_mr,
    o.option_id,
    o.option_key,
    o.option_text,
    a.correct_option_id,
    a.correct_option_key,
    a.correct_answer_text
FROM questions q
LEFT JOIN subjects s ON s.subject_id = q.subject_id
JOIN options o ON o.question_id = q.question_id
JOIN answers a ON a.question_id = q.question_id
WHERE q.question_id = '18556'
ORDER BY o.sort_order;
```

## Example: query only the student-ready bank

```sql
SELECT question_id, subject_slug, question_text_mr,
       option_a_id, option_a, option_b_id, option_b,
       option_c_id, option_c, option_d_id, option_d,
       correct_option_id, correct_option_key, correct_answer_text
FROM student_ready_questions
WHERE subject_slug = 'history'
ORDER BY question_id;
```

## Open with Python

```python
import sqlite3

con = sqlite3.connect('mpsc_question_bank_final.db')
con.execute('PRAGMA foreign_keys = ON')
rows = con.execute('SELECT * FROM student_ready_questions LIMIT 10').fetchall()
print(rows)
con.close()
```

## Validation and limitations

- `PRAGMA integrity_check` returns `ok`.
- `PRAGMA foreign_key_check` returns no rows.
- 25,181 unique question IDs; 100,724 options; 25,181 answer records.
- Four non-empty option texts for every source question.
- All 25,181 `correct_option_id` references point to the matching option, with answer text equal to that option text.
- This verifies database structure and source answer-to-option mapping. It does **not** establish that every answer is factually correct according to an official MPSC final answer key.
- Subject labels are based on the audited working set. Questions without confident classification remain unassigned for review; topic slug fields are retained as source metadata and are not represented as independently verified topics.

The original master CSV and earlier databases were not overwritten.
