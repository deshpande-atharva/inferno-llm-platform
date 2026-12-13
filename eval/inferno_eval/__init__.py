"""Inferno evaluation harness (Phase 7a): quality, speed and cost per model.

Stages, each reading only the files the previous one wrote:
  collect  answers through the gateway (or a bare llama-server)  -> results/eval/answers/<model>.jsonl
  grade    programmatic checks + LLM judge                       -> results/eval/grades/<model>.jsonl
  report   CSV, charts, SUMMARY.txt                              -> results/eval/

Entry point: python3 eval/cli.py --help
"""
