# Official SWE-bench Lite evaluation

The original official run submitted all ten published prediction IDs and yielded 5 resolved, 2 unresolved, 1 empty patch and 2 infrastructure errors (Docker image-build read timeouts). A one-worker official retry reused the original predictions and selected only Seaborn-3407 and Requests-2674. Seaborn resolved and Requests was graded unresolved. Original and retry evaluator reports are retained unchanged.

The reconciled result is 6/10 resolved (60%), 3 unresolved, 1 empty patch and 0 evaluation errors. This is a reconciliation, not a new full evaluation. Original evaluation wall time: 394 seconds; retry wall time: 221 seconds. No settled inference cost was verified, and no new patches or inference were generated.
