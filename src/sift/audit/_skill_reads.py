"""Static SKILL.md read attribution. Transcript commands are never executed."""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from dataclasses import dataclass, replace

from sift.audit._skill_body import Body, _TRUNCATED, declaration, text_of

READ_TOOLS = {"read", "bash", "shell", "exec", "exec_command"}
_READERS = {"cat", "nl", "sed", "head", "tail", "less", "more"}
_EOF = re.compile(r"\(End of file(?: at line (\d{1,9})|[^)]*?(\d{1,9})\s*lines?)?\)", re.I)


@dataclass(frozen=True)
class Read:
    path: str
    body: Body
    version: str = ""

    @property
    def skill(self):
        return self.path.split("/")[-2]


def _path(value):
    if not isinstance(value, str):
        return ""
    value = value.replace("\\", "/")
    if not re.search(r"(?:^|/)[\w.-]+/skill\.md$", value, re.I):
        return ""
    if value.split("/")[-2] in (".", "..") or re.search(r"[$`*?\[\]]", value):
        return ""
    return value


def _positive(value):
    return int(value) if re.fullmatch(r"[1-9]\d{0,8}", str(value)) else None


def _numbered(text, *, start=1, ranged=False, numbered=False):
    """Keep actual coordinates, never renumber gaps or infer EOF from a range."""
    truncated = bool(_TRUNCATED.search(text))
    lines = {}
    total = None
    plain = []
    for line in text.splitlines():
        end = _EOF.fullmatch(line.strip())
        if end:
            total = int(end[1] or end[2] or max(lines, default=0))
            continue
        match = re.match(r"^\s*(\d{1,9})(?:: ?|\t|→)(.*)$", line)
        if match:
            n = int(match[1])
            if n in lines and match[2] != lines[n]:
                return Body("conflict", text)
            lines[n] = match[2]
        elif line.strip():
            plain.append(line)
    if not lines:
        if numbered or truncated or not start:
            return Body("partial", text, truncated=truncated)
        lines = dict(enumerate(text.splitlines(), start))
    elif plain:
        truncated = True
    if not lines:
        return Body("missing")
    if 0 in lines:
        return Body("conflict", text)
    if not ranged and not truncated and total is None:
        total = max(lines)
    return _assemble(lines, total, truncated)


def _assemble(lines, total, truncated):
    ordered = tuple(sorted(lines.items()))
    raw = "\n".join(value for _, value in ordered)
    if total is not None and max(lines) > total:
        return Body("conflict", raw, lines=ordered, total=total)
    if not truncated and total == len(lines) and min(lines) == 1:
        return replace(declaration(raw), lines=ordered, total=total)
    return Body("partial", raw, truncated=truncated, lines=ordered, total=total)


def merge_reads(bodies: list[Body]) -> Body:
    """Caller groups fragments by session, scope, path and file version."""
    lines = {}
    totals = set()
    for body in bodies:
        if body.status == "conflict":
            return body
        if body.truncated or not body.lines:
            continue
        if body.total is not None:
            totals.add(body.total)
        for n, line in body.lines:
            if lines.setdefault(n, line) != line:
                return Body("conflict")
    if len(totals) > 1:
        return Body("conflict")
    return _assemble(lines, next(iter(totals), None), False) if lines else Body("partial")


def _read(args, output):
    path = _path(args.get("filePath") or args.get("file_path") or args.get("path"))
    if not path:
        return
    version = args.get("file_hash") or args.get("version")
    reported = re.search(r"<path>(.*?)</path>", output)
    envelope = re.search(r"<content>\r?\n?(.*?)</content>", output, re.S)
    if not output:
        body = Body("missing")
    elif reported and _path(reported[1]) != path:
        body = Body("conflict", output)
    elif "<content>" in output and not envelope:
        body = Body("partial", output, truncated=True)
    else:
        body = _numbered(envelope[1] if envelope else output, start=_positive(args.get("offset", 1)),
                         ranged=any(args.get(k) is not None for k in ("offset", "limit")))
        if args.get("offset") is not None and not _positive(args["offset"]):
            body = Body("partial", output)
        if _TRUNCATED.search(output):
            body = replace(body, status="partial", text="", truncated=True)
    yield Read(path, body, version if isinstance(version, str) else "")


def _commands(args):
    command = args.get("command") or args.get("cmd")
    if isinstance(command, list) and all(isinstance(s, str) for s in command):
        command = command[-1] if len(command) >= 3 and command[-2] in ("-c", "-lc") else shlex.join(command)
    if isinstance(command, str):
        yield command
    value = args.get("input")
    if isinstance(value, str):
        for m in re.finditer(r'exec_command\(\s*\{\s*"?cmd"?\s*:\s*("(?:[^"\\]|\\.)*")', value):
            try:
                yield json.loads(m[1])
            except ValueError:
                continue


def _segments(command):
    # Mask <workspace> path components so shlex only treats real redirects as operators.
    if "\0" in command:
        return
    command = re.sub(r"""(?<![^/\s='"<>])<workspace>(?=/|$|[\s'";&|])""", "\0", command)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    words = []
    for token in lexer:
        if re.fullmatch("[;&|\n]+", token):
            if words:
                yield words, token.strip()
                words = []
        else:
            words.append(token)
    if words:
        yield words, ""


def _shell_body(words, output):
    head, *args = words
    if not output:
        return Body("missing")
    if _TRUNCATED.search(output):
        return Body("partial", output, truncated=True)
    if head in ("cat", "less", "more") and all(a == "--" or not a.startswith("-") for a in args):
        return declaration(output)
    if head == "nl" or (head == "cat" and "-n" in args):
        return _numbered(output, numbered=True, ranged=head == "nl" and "-ba" not in args)
    if head == "sed" and len(args) == 3 and args[0] == "-n":
        region = re.fullmatch(r"([1-9]\d{0,8})(?:,(\d{1,9}|\$))?p", args[1])
        if region:
            start = int(region[1])
            lines = dict(enumerate(output.splitlines(), start))
            if lines and (region[2] == "$" or max(lines) <= int(region[2] or region[1])):
                return _assemble(lines, max(lines) if region[2] == "$" else None, False)
    if head == "tail" and len(args) == 3 and args[0] == "-n" and args[1].startswith("+"):
        start = _positive(args[1][1:])
        if start:
            lines = dict(enumerate(output.splitlines(), start))
            if lines:
                return _assemble(lines, max(lines), False)
    if head == "head" and not any(a.startswith("-c") for a in args):
        lines = dict(enumerate(output.splitlines(), 1))
        if lines:
            return _assemble(lines, None, False)
    return Body("partial", output)


def _banner_position(output, marker, offset, following):
    """Distinguish a literal separator from the following SKILL.md YAML fences."""
    at = output.find(marker, offset)
    if not marker.strip() or at < 0 or (at and output[at - 1] != "\n"):
        return -1
    if output.count(marker) == 1:
        return at
    if marker != "---\n" or len(following) != 2 or following[0] != "cat":
        return -1
    path = _path(following[1].replace("\0", "<workspace>"))
    if not path:
        return -1
    name = re.escape(path.split("/")[-2])
    header = re.compile(rf"^---\n---\nname:[ \t]+{name}[ \t]*\n", re.M)
    match = header.match(output, at)
    if not match or header.search(output, at + 1) or not re.search(r"(?m)^---[ \t]*$", output[match.end():]):
        return -1
    return at


def _shell(command, output):
    try:
        parts = list(_segments(command))
    except ValueError:
        return
    if re.search(r"(?m)^Process exited with code [1-9]", output):
        output = ""
    if output.startswith("Chunk ID:") and "\nOutput:\n" in output:
        output = output.partition("\nOutput:\n")[2]
    # Attribute output between literal echo/printf banners in command order.
    cwd, variables = "", {}
    pending = []
    offset = 0
    mixed = False
    for index, (words, sep) in enumerate(parts):
        while words and re.match(r"^\w+=", words[0]):
            key, _, value = words.pop(0).partition("=")
            variables[key] = value
        if not words:
            continue
        words = [re.sub(r"\$\{?(\w+)\}?", lambda m: variables.get(m[1], m[0]), w) for w in words]
        head = words[0]
        if head == "cd" and len(words) == 2:
            cwd = posixpath.join(cwd, words[1])
            continue
        if head in ("echo", "printf") and len(words) == 2:
            marker = words[1].removesuffix("\\n") + "\n"
            following = parts[index + 1][0] if index + 1 < len(parts) else []
            at = _banner_position(output, marker, offset, following)
            if at >= 0:
                yield from _attribute(pending, output[offset:at], mixed)
                offset, pending, mixed = at + len(marker), [], False
                continue
        if head not in _READERS:
            mixed = True
            continue
        if sep in ("|", "||", "&") or any(">" in w for w in words):
            mixed = True
        files = []
        skip = False
        for word in words[1:]:
            if skip:
                skip = False
            elif ">" in word:
                skip = True
            elif word != "<":
                files.append(word)
        paths = [_path(posixpath.join(cwd, w).replace("\0", "<workspace>")) for w in files]
        operands = [w for w in files if not w.startswith("-")]
        if head in ("head", "tail") and files[:1] == ["-n"]:
            operands = operands[1:]
        if len(operands) > (2 if head == "sed" else 1):
            mixed = True
        if not any(paths):
            mixed = True
        pending.extend((p, words) for p in paths if p)
    yield from _attribute(pending, output[offset:], mixed)


def _attribute(targets, output, mixed):
    for path, words in targets:
        body = Body("missing") if mixed or len(targets) != 1 else _shell_body(words, output)
        yield Read(path, body)


def reads(tool, args, result):
    if tool == "read":
        yield from _read(args, text_of(result))
    else:
        commands = list(_commands(args))
        for command in commands:
            if "skill.md" not in command.lower():
                continue
            yield from _shell(command, text_of(result) if len(commands) == 1 else "")
