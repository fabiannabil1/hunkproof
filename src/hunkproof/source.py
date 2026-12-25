"""Just enough C parsing to say which function a line belongs to.

Kernel code keeps the braces of functions, structs and tables in the first column. That is
more dependable here than a real parser, which stumbles over macros and #ifdef branches.
"""

import re
from bisect import bisect_right
from dataclasses import dataclass
from functools import cached_property

_TOKEN = re.compile(r"""/\*.*?(?:\*/|\Z)|//[^\n]*|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""", re.S)
_LABEL = re.compile(r"^ ?([A-Za-z_]\w*)\s*:(?!:)")
_SYSCALL = re.compile(r"((?:COMPAT_)?SYSCALL_DEFINE)\d\s*\(\s*(\w+)")
_AGGREGATE = re.compile(r"^(?:typedef\s+)?(struct|union|enum)\s+(\w+)\s*\{?\s*$")


def blank_comments(text):
    """Replaces comments and strings with spaces, keeping every line where it is."""
    return _TOKEN.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), text)


def name_of(header):
    """The name a definition introduces, or None if this is not the start of one."""
    header = " ".join(header.split())
    if not re.match(r"[A-Za-z_]", header) or header.endswith(";"):
        return None
    if match := _SYSCALL.search(header):
        return f"{match[1]}({match[2]})"
    if match := _AGGREGATE.match(header):
        return f"{match[1]} {match[2]}"
    if "=" in header:
        match = (re.search(r"(\w+)\s*(?:\[[^]]*\]\s*)*(?:__\w+\s*)*=", header)
                 or re.search(r"\(\s*\*\s*(?:const\s+)?(\w+)", header))  # table of functions
        return match[1] if match else None
    if match := re.search(r"(\w+)\s*\(", header):
        return match[1]
    return None


@dataclass(frozen=True)
class Span:
    name: str
    first: int  # first line of the header, counting from 1
    open: int  # line with the opening brace
    last: int  # line with the closing brace


@dataclass(frozen=True)
class Place:
    """Where a line would end up if it were inserted before `line`."""

    line: int
    name: str | None  # enclosing definition, None at file level
    after: str | None  # at file level: the definition before it
    label: str | None = None  # last goto label above it in the same function
    comment: bool = False

    def __str__(self):
        if self.comment:
            return "a comment"
        if self.name:
            return self.name + ("()" if re.fullmatch(r"\w+", self.name) else "")
        return f"file level, after {self.after}" if self.after else "file level"


class Source:
    def __init__(self, text):
        self.lines = text.split("\n")
        self.code = blank_comments(text).split("\n")
        self._text = text

    @cached_property
    def spans(self):
        spans, line, count = [], 0, len(self.code)
        while line < count:
            text = self.code[line]
            opens = text.startswith("{") or (re.match(r"[A-Za-z_]", text) and text.rstrip().endswith("{"))
            if not opens:
                line += 1
                continue
            first = line
            while first and self._continues_header(first - 1):
                first -= 1
            last = next((i for i in range(line + 1, count) if self.code[i].startswith("}")), None)
            name = name_of(" ".join(self.code[first:line + 1]).split("{")[0] or "")
            if text.startswith("{") and "}" in text or last is None:
                line += 1
                continue
            if name:
                spans.append(Span(name, first + 1, line + 1, last + 1))
            line = last + 1
        return spans

    def _continues_header(self, index):
        text = self.code[index].rstrip()
        return bool(text) and text[0] not in "}#{" and not text.endswith((";", "}", "\\"))

    @cached_property
    def _starts(self):
        return [span.first for span in self.spans]

    @cached_property
    def _comment_lines(self):
        """Lines that begin inside a block comment."""
        inside, line, position = set(), 1, 0
        for match in _TOKEN.finditer(self._text):
            line += self._text.count("\n", position, match.start())
            height = match[0].count("\n")
            if match[0].startswith("/*"):
                inside.update(range(line + 1, line + height + 1))
            line += height
            position = match.end()
        return inside

    def place(self, line):
        number = bisect_right(self._starts, line - 1) - 1
        comment = line in self._comment_lines
        if number < 0:
            return Place(line, None, None, comment=comment)
        span = self.spans[number]
        if line > span.last:
            return Place(line, None, span.name, comment=comment)
        label = None
        for index in range(span.open, line - 1):
            if (match := _LABEL.match(self.code[index])) and match[1] != "default":
                label = match[1]
        return Place(line, span.name, None, label, comment)

    def find(self, name):
        return [span for span in self.spans if span.name == name]
