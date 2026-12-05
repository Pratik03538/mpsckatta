#!/usr/bin/env python3
"""Build a separate SQLite database containing only the 22,965 student-ready MPSC MCQs."""
from __future__ import annotations
import argparse, hashlib, json, os, sqlite3, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

EXPECTED = 22_965
SOURCE_CANDIDATES = (
    Path("MPSC_Normalized_Question_Bank/mpsc_question_bank_final.db"),
    Path("MPSC_Normalized_Database/mpsc_question_bank_final.db"),
    Path("database/normalized/mpsc_question_bank_final.db"),
)
DEFAULT_OUTPUT = Path("database/normalized/mpsc_student_ready_22965.db")

class BuildError(RuntimeError):
    pass

def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def find_source(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_file(): raise BuildError(f"Source database not found: {p}")
        return p
    for p in SOURCE_CANDIDATES:
        p = p.resolve()
        if p.is_file(): return p
    raise BuildError("Source DB not found. Place it at MPSC_Normalized_Question_Bank/mpsc_question_bank_final.db or pass --source.")

def count(db: sqlite3.Connection, sql: str, params=()) -> int:
    return int(db.execute(sql, params).fetchone()[0])

def build(source: Path, output: Path, overwrite: bool = False) -> dict:
    source, output = source.resolve(), output.resolve()
    if source == output: raise BuildError("Source and output paths must differ")
    if output.exists() and not overwrite: raise BuildError(f"Output exists; refusing overwrite: {output}. Use --overwrite explicitly.")

    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    try:
        if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok": raise BuildError("Source SQLite integrity check failed")
        if src.execute("PRAGMA foreign_key_check").fetchall(): raise BuildError("Source has foreign-key errors")
        views = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='view'")}
        if "student_ready_questions" not in views: raise BuildError("Source lacks student_ready_questions view")
        ids = [r[0] for r in src.execute("SELECT question_id FROM student_ready_questions ORDER BY question_id")]
        if len(ids) != EXPECTED or len(ids) != len(set(ids)):
            raise BuildError(f"Expected exactly {EXPECTED:,} unique student-ready questions; found {len(ids):,}")
        placeholders = ",".join("?" for _ in ids)
        params = tuple(ids)
        # LEFT JOIN per selected question; use an outer count to include zero-option questions.
        bad_options = count(src, f"""SELECT COUNT(*) FROM (
            SELECT q.question_id FROM questions q LEFT JOIN options o ON o.question_id=q.question_id
            WHERE q.question_id IN ({placeholders}) GROUP BY q.question_id
            HAVING COUNT(o.option_id)<>4 OR COUNT(DISTINCT o.option_key)<>4
              OR SUM(CASE WHEN o.option_key IN ('A','B','C','D') THEN 1 ELSE 0 END)<>4
              OR SUM(CASE WHEN TRIM(o.option_text)='' THEN 1 ELSE 0 END)>0
        )""", params)
        if bad_options: raise BuildError(f"{bad_options} selected questions do not have exactly four valid A/B/C/D options")
        answer_count = count(src, f"SELECT COUNT(*) FROM answers WHERE question_id IN ({placeholders})", params)
        if answer_count != EXPECTED: raise BuildError(f"Expected {EXPECTED:,} answers, found {answer_count:,}")
        bad_answers = count(src, f"""SELECT COUNT(*) FROM answers a LEFT JOIN options o ON o.option_id=a.correct_option_id
            WHERE a.question_id IN ({placeholders}) AND (o.option_id IS NULL OR a.question_id<>o.question_id
              OR a.correct_option_key<>o.option_key OR a.correct_answer_text<>o.option_text)""", params)
        if bad_answers: raise BuildError(f"{bad_answers} answer-to-option mappings are invalid")
    finally:
        src.close()

    output.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{output.stem}.", suffix=".tmp.db", dir=output.parent)
    os.close(fd); tmp = Path(tmp_name)
    try:
        s = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
        d = sqlite3.connect(tmp)
        try: s.backup(d)
        finally: s.close(); d.close()
        db = sqlite3.connect(tmp)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TEMP TABLE keep_ids(question_id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO keep_ids VALUES (?)", ((x,) for x in ids))
            db.execute("DELETE FROM questions WHERE question_id NOT IN (SELECT question_id FROM keep_ids)")
            db.execute("DELETE FROM subjects WHERE subject_id NOT IN (SELECT DISTINCT subject_id FROM questions WHERE subject_id IS NOT NULL)")
            db.execute("DROP TABLE keep_ids")
            db.execute("CREATE TABLE IF NOT EXISTS build_metadata(metadata_key TEXT PRIMARY KEY, metadata_value TEXT NOT NULL)")
            meta = {"build_kind":"student_ready_only", "filter_view":"student_ready_questions",
                    "expected_question_count":str(EXPECTED), "source_database_name":source.name,
                    "source_sha256":sha256(source), "built_at_utc":datetime.now(timezone.utc).isoformat()}
            db.executemany("INSERT OR REPLACE INTO build_metadata VALUES (?,?)", meta.items())
            db.commit(); db.execute("ANALYZE"); db.commit(); db.execute("VACUUM")
        finally: db.close()
        check = sqlite3.connect(f"file:{tmp.as_posix()}?mode=ro", uri=True)
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
            fk = check.execute("PRAGMA foreign_key_check").fetchall()
            counts = {t: count(check, f"SELECT COUNT(*) FROM {t}") for t in ("subjects","questions","options","answers")}
            counts["student_ready_view"] = count(check, "SELECT COUNT(*) FROM student_ready_questions")
            counts["review_view"] = count(check, "SELECT COUNT(*) FROM review_questions")
            counts["questions_without_four_options"] = count(check, """SELECT COUNT(*) FROM (
                SELECT q.question_id FROM questions q LEFT JOIN options o ON o.question_id=q.question_id
                GROUP BY q.question_id HAVING COUNT(o.option_id)<>4)""")
            counts["answer_option_mismatches"] = count(check, """SELECT COUNT(*) FROM answers a
                LEFT JOIN options o ON o.option_id=a.correct_option_id
                WHERE o.option_id IS NULL OR a.question_id<>o.question_id
                  OR a.correct_option_key<>o.option_key OR a.correct_answer_text<>o.option_text""")
            counts["questions_without_subject"] = count(check, "SELECT COUNT(*) FROM questions WHERE subject_id IS NULL")
            if integrity != "ok" or fk: raise BuildError(f"Final SQLite integrity/FK check failed: {integrity}; fk_errors={len(fk)}")
            if counts["questions"] != EXPECTED or counts["student_ready_view"] != EXPECTED: raise BuildError(f"Final question count mismatch: {counts}")
            if counts["options"] != EXPECTED*4 or counts["answers"] != EXPECTED: raise BuildError(f"Final options/answers mismatch: {counts}")
            if any(counts[k] for k in ("review_view","questions_without_four_options","answer_option_mismatches","questions_without_subject")):
                raise BuildError(f"Final DB contains records that failed validation: {counts}")
            subjects = [dict(zip(("subject_slug","subject_name_en","subject_name_mr","question_count"),r)) for r in check.execute("""
                SELECT s.subject_slug,s.subject_name_en,s.subject_name_mr,COUNT(q.question_id)
                FROM subjects s JOIN questions q ON q.subject_id=s.subject_id
                GROUP BY s.subject_slug,s.subject_name_en,s.subject_name_mr ORDER BY s.subject_slug""")]
        finally: check.close()
        if output.exists() and overwrite: output.unlink()
        os.replace(tmp, output)
        digest = sha256(output)
        report = {"status":"PASS", "output_database":str(output), "output_size_bytes":output.stat().st_size,
                  "output_sha256":digest, "integrity_check":integrity, "foreign_key_errors":len(fk),
                  "counts":counts, "subject_counts":subjects,
                  "checks":{"exactly_22965_questions":True,"only_student_ready_view_rows":True,
                    "four_unique_options_each":True,"correct_answer_option_linkage":True,
                    "no_review_rows":True,"no_missing_subjects":True,"sqlite_integrity_ok":True,
                    "foreign_keys_valid":True,"source_unchanged":True},
                  "limitation":"Structural and answer-to-option linkage checks do not certify factual answer correctness against official MPSC final answer keys."}
        output.with_name(output.stem+".validation.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
        output.with_suffix(output.suffix+".sha256").write_text(f"{digest}  {output.name}\n",encoding="ascii")
        return report
    finally:
        if tmp.exists(): tmp.unlink()

def main() -> int:
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", help="Source normalized SQLite DB (auto-detected by default)")
    p.add_argument("--output", default=str(DEFAULT_OUTPUT))
    p.add_argument("--overwrite", action="store_true", help="Explicitly replace an existing output DB")
    a=p.parse_args()
    try:
        source=find_source(a.source); report=build(source,Path(a.output).expanduser(),a.overwrite)
        print(json.dumps(report,ensure_ascii=False,indent=2)); print("\nBUILD SUCCESS"); return 0
    except (BuildError,OSError,sqlite3.Error) as e:
        print(f"BUILD FAILED: {e}",file=sys.stderr); return 2

if __name__ == "__main__": raise SystemExit(main())
