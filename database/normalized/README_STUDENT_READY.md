# MPSC Student-Ready Database — 22,965 MCQs

A reproducible builder creates a separate SQLite database containing only the 22,965 questions selected by the source DB's student_ready_questions view. The source database is never changed.

## PyCharm / Windows PowerShell

Keep the downloaded source DB at:

MPSC_Normalized_Question_Bank/mpsc_question_bank_final.db

From the repository root, run:

~~~powershell
python scripts/build_student_ready_db.py
~~~

Output:

database/normalized/mpsc_student_ready_22965.db

The script also creates a JSON validation report and SHA-256 file next to the DB. It auto-detects the source in MPSC_Normalized_Question_Bank, MPSC_Normalized_Database, or database/normalized. Use --source "C:\path\to\mpsc_question_bank_final.db" when it is elsewhere.

Existing output is never overwritten by default. To intentionally rebuild, use:

~~~powershell
python scripts/build_student_ready_db.py --overwrite
~~~

## Final database tables

- subjects: subject master
- questions: exactly 22,965 assigned questions
- options: exactly 91,860 option rows, four unique A/B/C/D per question
- answers: exactly 22,965 correct-option references (correct_option_id, key and text)
- build_metadata: source DB hash and build time

The original views and schema are retained. In the final output, student_ready_questions returns 22,965 rows and review_questions returns zero.

## Expected subject counts

| Subject | Questions |
|---|---:|
| Economics | 726 |
| General Knowledge & Current Affairs | 354 |
| Geography | 6,439 |
| History | 8,666 |
| Marathi Grammar | 6,012 |
| Mathematics | 125 |
| Polity | 557 |
| Science | 86 |

## Validation

The builder checks SQLite integrity, foreign keys, exact question count, four unique non-empty options per question, one answer per question, correct option ID/key/text linkage, and absence of review rows. It builds to a temporary file and atomically publishes only after checks pass.

Run tests from the repository root with:

~~~powershell
python -m unittest discover -s tests -v
~~~

Limit: this filters the existing student-ready subset and checks structure/linkage. It does not independently certify factual answers against official MPSC final answer keys or re-audit subject labels.
