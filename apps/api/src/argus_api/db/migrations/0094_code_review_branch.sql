-- A code_review of a branch held by `review.before_pr` has no PR yet (settings spec
-- 3.14): its input names the pushed branch the reviewer checks out instead.
UPDATE task_kinds SET
    input_schema = json_set(
        input_schema,
        '$.properties.branch',
        json('{"type":"string","minLength":1,"maxLength":255}')
    )
WHERE name = 'code_review';
