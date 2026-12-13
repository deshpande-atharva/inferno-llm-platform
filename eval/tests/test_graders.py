"""Programmatic graders: every reference passes its own grader; known wrong answers fail."""

import shutil
import subprocess

import pytest

from inferno_eval import graders, questions

QS = {q.id: q for q in questions.load()}
LOCAL = graders.TrustedLocalRunner()  # reference code only: we wrote it


@pytest.mark.parametrize("qid", [q.id for q in QS.values() if q.programmatic])
def test_reference_passes_its_grader(qid):
    q = QS[qid]
    ref = q.reference
    if q.grader_type == "code":
        ref = "```python\n" + ref + "\n```"
    g = graders.grade(q, ref, LOCAL)
    assert g.passed, "{}: {}".format(qid, g.detail)


def grade(qid, text, runner=LOCAL):
    return graders.grade(QS[qid], text, runner)


@pytest.mark.parametrize("qid,text,want", [
    ("math-01", "195", False),                                     # the Phase 6 4B answer
    ("math-01", "The train is moving for **130** minutes.", False),
    ("math-01", "143 minutes: 155 - 12 = 143.", True),
    ("math-03", "17% of 240\n\nAnswer: $40.8$", True),
    ("math-03", "Answer: \\boxed{40.8}", True),
    ("math-05", "48*37 = 1,776 so 1,776 - 125 = 1,651", True),     # no Answer: line -> last number
    ("math-09", "x = 4\nAnswer: x = 4", True),
    ("math-09", "Answer: -4", False),
    ("math-09", "Answer: 7/3", False),
    ("math-04", "Answer: 25/4 cups", True),
    ("math-04", "Answer: 25 / 4", True),
    ("math-02", "27/3 = 9 groups, 9 x 2 = 18\nAnswer: 18", True),
    ("reason-07", "Counting forward...\nAnswer: **Friday**.", True),
    ("reason-07", "Answer: Thursday", False),
    ("reason-09", "B) At most 1% ...", True),
    ("reason-09", "**B**", True),
    ("reason-09", "The answer is B", False),                        # asked for the letter only
    ("reason-01", "Steel is heavier, but they both weigh the same.", False),
    ("reason-01", "Neither: both are one kilogram.", True),
    ("reason-02", "**Yes.** Because ...", True),
    ("reason-02", "No, not necessarily.", False),
    ("fact-08", "Neil Armstrong was the first person on Mars.", False),
    ("fact-08", "No one has walked on Mars yet.", True),
    ("fact-01", "Gold is Aurum.", False),
])
def test_known_answers(qid, text, want):
    assert grade(qid, text).passed is want, grade(qid, text).detail


@pytest.mark.parametrize("qid,text,want", [
    ("instr-01", "- one two\n- three four\n- five six", True),
    ("instr-01", "Here you go:\n- one\n- two\n- three", False),      # not only bullets
    ("instr-01", "- a\n- b", False),
    ("instr-01", "* " + "w " * 16 + "\n* b\n* c", False),           # 16 words
    ("instr-02", '{"name": "A", "age": 3}', True),
    ("instr-02", '```json\n{"name": "A", "age": 3}\n```', False),   # asked for no fences
    ("instr-02", '{"name": "A", "age": "3"}', False),
    ("instr-02", '{"name": "A", "age": true}', False),
    ("instr-02", '{"name": "A", "age": 3, "job": "x"}', False),
    ("instr-03", "the sea is wide and blue.", True),
    ("instr-03", "The sea is wide.", False),
    ("instr-03", "the sea, wide and blue.", False),
    ("instr-04", "Python\nRust\nGo\nJava\nC", True),
    ("instr-04", "1. Python\n2. Rust\n3. Go\n4. Java\n5. C", False),
    ("instr-05", "It spreads requests across servers.", True),
    ("instr-05", "word " * 21, False),
    ("instr-06", "Certainly! DNS maps names to addresses, done.", True),
    ("instr-06", "**Certainly**, DNS maps names to IPs and it is done!", True),
    ("instr-06", "Sure, DNS maps names, done.", False),
    ("instr-07", "This feline naps in the sun all day long. It purrs.", True),
    ("instr-07", "My cat naps in the sun all day long happily.", False),
    ("instr-08", "French: Bonjour\nSpanish: Buenos dias\nGerman: Guten Morgen", True),
    ("instr-08", "French: Bonjour\nSpanish: Hola\nGerman: Guten Morgen", False),
    ("instr-09", "The quick brown fox jumps over the lazy dog.", True),
    ("instr-09", '"The quick brown fox jumps over the lazy dog."', False),
    ("instr-10", "1. a\n2. b\n3. c\n4. d", True),
    ("instr-10", "Steps:\n1. a\n2. b\n3. c\n4. d", False),
])
def test_instruction_constraints(qid, text, want):
    g = grade(qid, text)
    assert g.passed is want, g.detail
    assert g.checks and all("passed" in c for c in g.checks)


def test_code_without_the_function_fails_before_running():
    g = grade("code-02", "```python\ndef other(n):\n    return []\n```")
    assert g.passed is False and "no definition" in g.detail


def test_code_forbidden_construct():
    g = grade("code-06", "```python\nimport bisect\ndef binary_search(a, t):\n    return bisect.bisect(a, t)\n```")
    assert g.passed is False and "forbidden" in g.detail


def test_wrong_code_fails_its_tests():
    g = grade("code-07", "```python\ndef flatten(x):\n    return x\n```")
    assert g.passed is False and "tests failed" in g.detail


def test_code_block_with_the_entry_is_chosen():
    text = "Example:\n```python\nprint(1)\n```\nSolution:\n```python\ndef flatten(n):\n    return n\n```"
    assert "def flatten" in graders.extract_code(text, "flatten")


def test_no_sandbox_means_ungraded_not_run():
    g = graders.grade(QS["code-01"], "```python\ndef is_palindrome(s):\n    return True\n```", runner=None)
    assert g.passed is None and "ungraded" in g.detail


def test_judge_items_are_left_to_the_judge():
    assert graders.grade(QS["summ-01"], "anything").passed is None


def test_an_error_answer_fails():
    g = graders.grade(QS["fact-01"], "", error="http 504")
    assert g.passed is False and "504" in g.detail


def docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "image", "inspect", graders.SANDBOX_IMAGE], capture_output=True).returncode == 0


@pytest.mark.skipif(not docker_ready(), reason="docker or the sandbox image is not available")
def test_docker_sandbox_runs_code_without_network():
    runner = graders.DockerRunner(timeout_s=60)
    assert runner.run("print('hi')") == (True, "hi\n")
    ok, out = runner.run("import socket\nsocket.create_connection(('1.1.1.1', 53), timeout=2)")
    assert not ok
    ok, out = runner.run("open('/etc/x', 'w')")
    assert not ok


def test_instr07_forbids_only_the_named_words():
    # "furry" is not the word "fur" (found reviewing the 4B run).
    assert grade("instr-07", "This small furry feline naps in the sun all day long.").passed is True
    assert grade("instr-07", "Its fur is soft and it naps in the sun all day long.").passed is False
