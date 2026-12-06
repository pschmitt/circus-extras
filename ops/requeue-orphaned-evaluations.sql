-- Requeue the evaluations a dead circus-evaluator left in 'running'.
--
-- Runs before circus-evaluator starts. With one evaluator per database
-- nothing can be evaluating at that moment, so every 'running' row is an
-- orphan. Circus requeues those itself (sweep_orphaned in
-- queries/evaluations.sql), but only once they are older than
-- git_timeout + nix_timeout + 5 min (75 min here); until then the evaluator
-- also skips new polls of the same commit. This is the same statement
-- without the age limit, including its give-up after the third orphaning.

UPDATE evaluations
SET status = CASE WHEN orphaned_count >= 2 THEN 'failed' ELSE 'pending' END,
    error_message = CASE WHEN orphaned_count >= 2
      THEN 'evaluation orphaned repeatedly, giving up' END,
    orphaned_count = orphaned_count + 1,
    started_at = NULL, inputs_hash = NULL, evaluation_time = NOW()
WHERE status = 'running'
RETURNING id, jobset_id, commit_hash, status, orphaned_count;
