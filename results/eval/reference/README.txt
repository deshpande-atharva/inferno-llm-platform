reference grader: Claude (a stronger model), not human.

The user chose not to hand-grade (2026-12-13). The 10 blind items in
results/eval/human/to_grade.txt (codes H01-H10, model names hidden) were scored
by Claude (claude-opus-5-5, the coding assistant on this project) with the same
1-5 rubric as eval/judge_prompt.txt, BEFORE any 9B judge verdict or the key
(results/eval/human/key.json) was opened. reference_scores.csv was written
first and not edited after the judge results were read.

This is NOT human validation. It checks the 9B judge against a stronger model,
which has its own biases (e.g. toward longer, more polished answers).

Files: the blind items are results/eval/blind/to_grade.txt (unchanged since the
reference grader read it; its header still names the old human_scores.csv) and
blind/key.json (item -> model, question; opened only after scoring).
Scores written 2026-12-13T23:17:50Z, sha256 of reference_scores.csv:
2189a1a4976c4e316d0cb0467b85963f498d5d1b2a3f9f958d604aebd8b23cdb
