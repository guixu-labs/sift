"""Model-free declaration recovery. Never fill gaps from the current checkout."""

from __future__ import annotations

import json
import re
from bisect import bisect_left
from dataclasses import dataclass
from hashlib import sha256

from sift.audit.text_coverage import _normalize, split_declaration_units

BODY_VERSION = 1
UNIT_VERSION = 1
_FOOTER = re.compile(r"(?m)^Base directory for this skill: (.+?)\r?\nRelative paths in this skill[^\n]*")
_TRUNCATED = re.compile(
    r"output truncated|truncated output|full output saved to:|content (?:was )?truncat|"
    r"only showing (?:the )?first \d+ lines|lines? (?:hidden|omitted|not shown|truncated)|"
    r"file is (?:too )?large|showing lines? \d+[-–]\d+ of \d+|<persisted-output>", re.I,
)


def text_of(value) -> str:
    """Lake also serializes arrays of text blocks inside a string."""
    original = value if isinstance(value, str) else None
    if original is not None:
        if not original.lstrip().startswith("["):
            return original
        try:
            value = json.loads(original)
        except (ValueError, RecursionError):
            return original
    if not isinstance(value, list):
        return original or ""
    texts = [b["text"] for b in value if isinstance(b, dict)
             and b.get("type") == "text" and isinstance(b.get("text"), str)]
    # Only a nonempty array of text blocks identifies a serialized Lake envelope.
    if original is not None and (not texts or len(texts) != len(value)):
        return original
    return "\n".join(texts)


def _digest(text):
    return sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Unit:
    kind: str
    text: str
    start_line: int
    end_line: int
    text_hash: str
    paragraph_key: str


@dataclass(frozen=True)
class Body:
    status: str
    raw: str = ""
    text: str = ""
    offset: int = 1
    truncated: bool = False
    lines: tuple[tuple[int, str], ...] = ()
    total: int | None = None

    @property
    def file_hash(self):
        # Only identify a recovered file if its frontmatter survived the transport.
        if self.status == "complete" and self.offset > 1 and self.raw.startswith("---"):
            return _digest(self.raw)
        return None

    @property
    def body_hash(self):
        return _digest(self.text) if self.status == "complete" else None

    def units(self) -> list[Unit]:
        if self.status != "complete":
            return []
        breaks = [m.start() for m in re.finditer("\n", self.text)]
        units = []
        for u in split_declaration_units(self.text):
            start = self.offset + bisect_left(breaks, u.start)
            units.append(Unit(u.kind, u.text, start, start + u.text.count("\n"),
                              _digest(_normalize(u.text)), " ".join(u.text.split())))
        return units


def declaration(raw: str) -> Body:
    """Offsets refer to the recovered declaration, including any frontmatter."""
    text = raw.replace("\r\n", "\n")
    header = re.match(r"\A---[ \t]*\n.*?^---[ \t]*(?:\n|$)", text, re.M | re.S)
    rest = text[header.end():] if header else text
    start = len(text) - len(rest.lstrip())
    if not header and text.startswith("---\n"):
        return Body("partial", raw)
    if not rest.strip():
        return Body("missing", raw)
    if _TRUNCATED.search(text):
        return Body("partial", raw, truncated=True)
    return Body("complete", raw, rest.strip(), 1 + text.count("\n", 0, start))


def explicit_body(skill: str, output) -> Body:
    text = text_of(output)
    if _TRUNCATED.search(text):
        return Body("partial", text, truncated=True)
    matches = re.findall(r'<skill_content\s+name=["\']([^"\']+)["\']\s*>(.*?)</skill_content>', text, re.S)
    if not matches:
        return Body("partial" if "<skill_content" in text else "missing", text)
    if len(matches) != 1 or matches[0][0] != skill or text.count("<skill_content") != 1:
        return Body("conflict", text)
    raw = matches[0][1].lstrip("\r\n")
    raw = re.sub(r"^# Skill: " + re.escape(skill) + r"\r?\n(?:\r?\n)?", "", raw)
    tail = _FOOTER.search(raw)
    if tail:
        if tail[1].strip().rstrip("/").rsplit("/", 1)[-1] not in (skill, "."):
            return Body("conflict", raw)
        raw = raw[:tail.start()]
    return declaration(raw)


def injection(text: str, command: str | None):
    """A slash command needs an adjacent system turn. Lake has one inline first turn."""
    text = text.replace("\r\n", "\n")
    footer = _FOOTER.search(text)
    if footer:
        path, raw = footer[1], text[:footer.start()]
    elif command and text.startswith("Base directory for this skill: "):
        path, _, raw = text.partition("\n")
        path = path.removeprefix("Base directory for this skill: ")
        raw = raw.lstrip("\n")
    else:
        return None
    path = path.strip().rstrip("/")
    name = path.rsplit("/", 1)[-1]
    if "/" not in path or not re.fullmatch(r"[\w.-]+", name) or name in (".", ".."):
        return None
    if command is not None:
        if command != name:
            return None
    elif not raw.startswith("# " + name + "\n") or not raw.partition("\n")[2].strip():
        return None
    return name, path + "/SKILL.md", declaration(raw)
