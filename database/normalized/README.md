# MPSC Normalized Question Bank

This directory contains the normalized SQLite schema, lookup queries, build validation summary, and the checksum for the generated database artifact.

## Database model

- `subjects`: subject master, keyed by `subject_id` and unique `subject_slug`.
- `questions`: one row per source question; `subject_id` is nullable while subject classification is pending.
- `options`: four rows per question, with stable IDs in the form `<question_id>:A|B|C|D`.
- `answers`: one row per question; a composite foreign key guarantees that `correct_option_id`, `question_id`, and `correct_option_key` refer to the same option.

The schema also provides `v_question_bank_flat`, `student_ready_questions`, `review_questions`, and `subject_question_counts` views.

## Build snapshot

| Measure | Count |
|---|---:|
| Source questions | 25,181 |
| Subjects with assigned records | 8 |
| Option rows | 100,724 |
| Answer rows | 25,181 |
| Assigned questions | 23,070 |
| Student-ready questions | 22,965 |
| Subject-review questions | 2,111 |
| Structural-review questions | 116 |
| Combined review view | 2,216 |
| Foreign-key errors | 0 |

`student_ready_questions` means the subject is assigned and the MCQ structure/answer-to-option link passed the recorded checks. It does not certify factual correctness against official MPSC final answer keys.

## Database binary status

The 31,821,824-byte SQLite file was generated locally, but the GitHub connector used for this commit supports text blobs only. Therefore the binary database itself is **not included in this commit**. Its SHA-256 is recorded in `SHA256SUMS.txt` and `DATABASE_BINARY_UPLOAD_PENDING.md`. Do not treat this branch as containing the database binary until that hash is verified after upload.

## Usage

Open `schema.sql` for the complete table/index/view definitions and `queries.sql` for sample subject, option, answer, and review queries. Enable SQLite foreign keys in each write connection:

```sql
PRAGMA foreign_keys = ON;
```

See `DATABASE_BINARY_UPLOAD_PENDING.md` for the exact binary artifact hash and safe follow-up upload steps.
