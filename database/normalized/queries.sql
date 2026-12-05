-- 1) Questions by subject and readiness
SELECT * FROM subject_question_counts ORDER BY subject_name_en;

-- 2) One question, all option IDs, and correct answer reference
SELECT q.question_id, s.subject_slug, q.question_text_mr,
       o.option_id, o.option_key, o.option_text,
       a.correct_option_id, a.correct_option_key, a.correct_answer_text
FROM questions q
LEFT JOIN subjects s ON s.subject_id=q.subject_id
JOIN options o ON o.question_id=q.question_id
JOIN answers a ON a.question_id=q.question_id
WHERE q.question_id='18556'
ORDER BY o.sort_order;

-- 3) Student-ready bank for a subject
SELECT * FROM student_ready_questions
WHERE subject_slug='history'
ORDER BY question_id;

-- 4) Questions requiring subject or MCQ review
SELECT question_id, subject_id, source_subject_slug,
       mcq_structure_status, duplicate_option_status,
       correct_answer_link_status, audit_warnings
FROM review_questions
ORDER BY question_id;

-- 5) Verify every answer points to the correct option row
SELECT COUNT(*) AS invalid_answer_references
FROM answers a
JOIN options o ON o.option_id=a.correct_option_id
WHERE a.question_id<>o.question_id
   OR a.correct_option_key<>o.option_key
   OR a.correct_answer_text<>o.option_text;
