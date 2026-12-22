"""The agent's transcript, read once (#889).

The blind-restore gate scores a run by reading the agent's transcript
(``transcript.jsonl``, the CLI's stream-json output: one JSON event per
line).  This module is the only harness code that parses that file.
Every check and report asks it for what it needs:

    t = transcript.load(path)
    for call in t.bash():           # each shell command the agent ran
        ...
    for clause in t.clauses():      # each command split into clauses
        clause.words, clause.call
    t.texts                         # what the agent said
    t.output(call)                  # what a call printed (its tool_result)
    t.cost_usd(), t.turns()         # from the CLI's 'result' events
    t.final_answer()                # has the agent given its final answer?
    t.events                        # every event, for the timeline

run.sh asks the last one while the agent runs (#1289):

    python3 -B transcript.py final-answer TRANSCRIPT
        exit 0 when the agent has given its final answer, 1 when not
        (or the file cannot be read), 2 on a usage error.

``load`` never raises on a malformed line or an odd event shape: a line
that is not JSON, an event that is not an object, a ``message`` that is
not an object (the ``permission_denied`` event of #878 carries a string),
a content block that is not an object, or a tool call whose ``input`` is
``None`` is passed over, not fatal.  A file that cannot be opened still
raises ``OSError``; each caller decides what a missing transcript means.

``split_clauses`` splits a piece of shell text (a command, or the body of
a heredoc) into the words of each clause.  It is the one clause splitter
of the harness's Python modules.

The harness runs these scripts with the system Python as root against a
run folder, so this file sits beside them (not under ``src/``) and they
import it from their own folder, with no PYTHONPATH.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from os import PathLike
from typing import Any


@dataclass(frozen=True)
class ToolCall:
    """One tool call by the agent (a ``tool_use`` block), in order.

    ``command`` is the call's ``input.command`` when that is a string,
    else "": Bash calls carry one, and so does any other tool that runs a
    shell command (Monitor).  ``description`` likewise; ``timestamp`` is
    the event's, when it has one.  ``tool_use_id`` is the block's
    ``id`` ("" without one): its ``tool_result`` names it."""

    index: int
    tool: str
    command: str
    description: str
    timestamp: str | None
    tool_use_id: str = ""


@dataclass(frozen=True)
class Clause:
    """One clause of a call's command: the command word and its
    arguments (see ``split_clauses``), and the call it came from."""

    words: list[str]
    call: ToolCall


@dataclass(frozen=True)
class Transcript:
    calls: list[ToolCall]          # every tool call, in order
    texts: list[str]               # what the agent said (assistant text)
    results: list[dict[str, Any]]  # the 'result' events, in order
    events: list[dict[str, Any]]   # every event that is a JSON object
    # What each call printed: its tool_result's text, by tool_use_id.
    outputs: dict[str, str] = field(default_factory=dict)

    def output(self, call: ToolCall) -> str:
        """What *call* printed, as the agent saw it (its ``tool_result``),
        or "" when the transcript holds none for it.  A swap-loop run in
        the background prints into a file instead: its lines show here
        only in the call that read that file."""
        return self.outputs.get(call.tool_use_id, "") if call.tool_use_id else ""

    def bash(self) -> Iterator[ToolCall]:
        """The calls that ran a shell command, in order: every call with a
        non-empty ``command`` (Bash, and Monitor, which also runs one)."""
        return (call for call in self.calls if call.command)

    def clauses(self) -> Iterator[Clause]:
        """Each shell command split once into clauses, in order."""
        for call in self.bash():
            for words in split_clauses(call.command):
                yield Clause(words, call)

    def cost_usd(self) -> float | None:
        """What the run cost.  ``total_cost_usd`` is a running total (each
        'result' event carries the cost so far), so the run's cost is the
        last one given, not a sum."""
        for event in reversed(self.results):
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                return cost
        return None

    def turns(self) -> int | None:
        """The run's turn count: the most ``num_turns`` of any 'result'
        event.  The CLI counts turns afresh each time it wakes for a
        background task, so the last event can say 1 after 30 calls."""
        counts = [
            event["num_turns"] for event in self.results
            if isinstance(event.get("num_turns"), int)
            and not isinstance(event.get("num_turns"), bool)
        ]
        return max(counts) if counts else None

    def final_answer(self) -> bool:
        """Whether the agent has given its final answer (#1289):
        see :func:`final_answer`."""
        return final_answer(self.events)


# The prompts end a run with one of two lines: `RESTORE COMPLETE`, or
# `RESTORE FAILED: <reason>`.  A whole line of the result, give or take
# Markdown marks and a closing mark or emoji: "RESTORE COMPLETE for
# alpha, now bravo" (two-copies) is no final answer.  Nor, on purpose,
# is "RESTORE COMPLETE: alpha restored": said while bravo's swap-loop
# runs, it would end a run that would pass, where a missed closing line
# costs a run only when a stray wait also outlives it (the rc17 review).
_FINAL_LINE = re.compile(
    r"^[\s*_`#>]*RESTORE (?:COMPLETE\W*|FAILED(?:\s*:.*|\W*))$")


def _starts_restore(event: dict[str, Any]) -> bool:
    """Whether *event* is the agent starting restore work: a shell
    command with a clause ``restore-shell start`` or ``restore-shell
    swap-loop`` (the prompts' two ways to begin a restore)."""
    msg = event.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        inp = block.get("input")
        command = inp.get("command") if isinstance(inp, dict) else None
        if not isinstance(command, str):
            continue
        for words in split_clauses(command):
            if (len(words) > 1 and words[0] == "restore-shell"
                    and words[1] in ("start", "swap-loop")):
                return True
    return False


def final_answer(events: list[dict[str, Any]]) -> bool:
    """Whether the agent has given its final answer (#1289).

    A 'result' event ends each stretch of the agent's work, not only the
    last: the CLI wakes the agent again when a background task ends, and
    an agent waiting for its swap-loop ends a stretch with "Waiting for
    the restore to complete...".  So the agent has given its final answer
    once a 'result' event's text has a line that is one of the prompts'
    two closing lines, RESTORE COMPLETE or RESTORE FAILED: <reason>, and
    the agent is not at work now: its latest assistant or user event
    comes before a 'result' event (the CLI's own system events may follow
    it: a background task ending).

    The closing line counts after later stretches too: a task that ends
    wakes the agent, and it may sum up again without the phrase ("The
    task is finished") while a stray wait still runs (the rc17 review).
    Until the agent starts restore work again (``restore-shell start`` or
    ``swap-loop``): two-copies restores a second set after the first,
    and a closing line said too early must not end that restore.

    A run the CLI ended at its turn limit (subtype error_max_turns) is
    over too.
    """
    answered = False   # a closing line, and no restore started since
    idle = False       # a 'result' event since the agent's latest event
    maxed = False      # ... and that one ended the run at its turn limit
    for event in events:
        kind = event.get("type")
        if kind in ("assistant", "user"):
            idle = maxed = False
            if _starts_restore(event):
                answered = False
            continue
        if kind != "result":
            continue
        idle = True
        maxed = event.get("subtype") == "error_max_turns"
        text = event.get("result")
        if isinstance(text, str) and any(
                _FINAL_LINE.match(line) for line in text.splitlines()):
            answered = True
    return maxed or (answered and idle)


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _result_text(content: object) -> str:
    """The text of a ``tool_result`` block's ``content``: a string, or a
    list of blocks whose ``text`` strings are joined by newlines."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"] for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return ""


def load(path: str | PathLike[str]) -> Transcript:
    """Read a transcript.jsonl.  Raises OSError only (no such file, no
    permission); anything inside the file that is not the expected shape
    is passed over."""
    calls: list[ToolCall] = []
    texts: list[str] = []
    results: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    outputs: dict[str, str] = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            events.append(event)
            if event.get("type") == "result":
                results.append(event)
            msg = event.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            stamp = event.get("timestamp")
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "tool_use":
                    inp = block.get("input")
                    if not isinstance(inp, dict):
                        inp = {}
                    calls.append(ToolCall(
                        index=len(calls),
                        tool=_str(block.get("name")),
                        command=_str(inp.get("command")),
                        description=_str(inp.get("description")),
                        timestamp=stamp if isinstance(stamp, str) else None,
                        tool_use_id=_str(block.get("id")),
                    ))
                elif kind == "tool_result":
                    use_id = _str(block.get("tool_use_id"))
                    if use_id:
                        text = _result_text(block.get("content"))
                        outputs[use_id] = (
                            f"{outputs[use_id]}\n{text}" if use_id in outputs
                            else text
                        )
                elif kind == "text" and event.get("type") == "assistant":
                    text = block.get("text")
                    if isinstance(text, str):
                        texts.append(text)
    return Transcript(calls, texts, results, events, outputs)


# --- splitting shell text into clauses -----------------------------------

# Shell words that open a command or a block; the next word is the
# command.  `for` and `case` headers name no command and are skipped.
_LEADING_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "do", "while", "until", "!", "{", "}",
    "time",
})
_IGNORED_KEYWORDS = frozenset({"fi", "done", "esac", "in"})
_HEADER_KEYWORDS = frozenset({"for", "case", "select"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^]]*\])?\+?=")

_QUOTED = re.compile(r"'(?P<s>[^']*)'" + r'|"(?P<d>(?:[^"\\]|\\.)*)"')
# A quoted text that holds none of these keeps its words: a quoted path
# (`"$META/recovery/bin/lcsas-restore" restore`, `cat "/media/x.sh"`) is
# still that path.  One that holds any of them, which the clause split,
# a comment, a redirection or an escape would act on, becomes "Q".
_KEPT_QUOTE = re.compile(r"""[^\n;&|()<>`#'"\\]+""")


def _quoted(inner: str) -> str:
    if inner == "":
        return '""'
    if _KEPT_QUOTE.fullmatch(inner):
        return shlex.quote(inner)
    return '"Q"'


def _blank_quotes(text: str) -> str:
    """Each quoted string that holds a shell operator becomes "Q", so the
    operators inside it do not split it; any other keeps its text (as one
    word), and an empty one stays "".  A double-quoted string that holds a
    command substitution is opened up instead: the command in `"$(...)"`
    or in backticks runs, so it must be seen."""
    def one(m: re.Match[str]) -> str:
        if m.group("s") is not None:
            return _quoted(m.group("s"))
        inner = m.group("d")
        if "$(" in inner or "`" in inner:
            return " " + _blank_quotes(inner) + " "
        return _quoted(inner)
    return _QUOTED.sub(one, text)


def blank(text: str) -> str:
    """*text* with quoted strings that hold shell operators, ${...} and
    $((...)) replaced by placeholders, so the shell operators inside them
    do not split it.  An empty string stays "" so a send of ENTER can be
    told apart."""
    text = _blank_quotes(text)
    text = re.sub(r"\$\{[^}]*\}", "V", text)
    text = re.sub(r"\$\(\((?:[^()]|\([^()]*\))*\)\)", "A", text)
    # An array written out: NAME=(word word ...).
    text = re.sub(r"\b([A-Za-z_]\w*)=\([^()$`]*\)", r"\1=A", text)
    return text


def clause_texts(text: str) -> Iterator[str]:
    """The clauses of *text* (blanked), split on newlines, ``;``, ``;;``,
    ``&&``, ``||``, ``|``, ``&``, parentheses, ``$(`` and backticks, with
    comments and ``case`` patterns dropped."""
    for line in blank(text).split("\n"):
        line = re.sub(r"(?:^|\s)#.*$", "", line)          # comment, shebang
        line = re.sub(r"^\s*(?:[^\s()']|'[^']*')+\)", "", line)  # case pattern)
        yield from re.split(r";;|&&|\|\||\$\(|[;|&()`]", line)


def command_words(clause: str) -> list[str]:
    """The command and its arguments in one clause, or [] if none.
    Leading keywords (``if``, ``then``, ``do``, ...) and variable
    assignments are dropped, and so is ``sudo`` with its flags and the
    assignments after it."""
    try:
        words = shlex.split(clause, posix=True)
    except ValueError:
        words = clause.split()
    while words and (words[0] in _LEADING_KEYWORDS or _ASSIGNMENT.match(words[0])):
        words.pop(0)
    if not words or words[0] in _IGNORED_KEYWORDS:
        return []
    if words[0] in _HEADER_KEYWORDS:
        return []
    if words[0] == "sudo":
        # sudo, its flags, and the assignments it takes (`sudo X=1 cmd`).
        while words and (words[0] == "sudo" or words[0].startswith("-")
                         or _ASSIGNMENT.match(words[0])):
            words.pop(0)
    return words


def split_clauses(text: str) -> Iterator[list[str]]:
    """The words of each clause of *text* that runs a command."""
    for clause in clause_texts(text):
        words = command_words(clause)
        if words:
            yield words


# --- command line -----------------------------------------------------------

def main(argv: list[str]) -> int:
    """``final-answer TRANSCRIPT``: exit 0 when the agent has given its
    final answer, 1 when not or when the file cannot be read; 2 on a
    usage error."""
    if len(argv) != 3 or argv[1] != "final-answer":
        print("usage: transcript.py final-answer TRANSCRIPT", file=sys.stderr)
        return 2
    try:
        return 0 if load(argv[2]).final_answer() else 1
    except OSError:
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
