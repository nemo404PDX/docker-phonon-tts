"""Fixed agent-output cleanup before Phonon's own speech normalization."""

import re


_SOURCE_TAIL = re.compile(r"[ \t]*---[ \t]*SOURCE LINKS[ \t]*---[ \t]*", re.I)
_MARKER_LINE = re.compile(
    r"[ \t]*(?:\[terminal\](?:[ \t].*)?|"
    r"\[OUT-OF-BAND USER MESSAGE(?: — [^\]]+)?\]|\[/OUT-OF-BAND USER MESSAGE\])[ \t]*", re.I,
)
_CODE_FENCE = re.compile(r"[ ]{0,3}(`{3,}|~{3,})(.*)")
_CODE_NOTICE = "See the code in the conversation history."
_LINK_TOKEN = re.compile(r"\\([!-/:-@\[-`{-~])|[\[\]()]")
_CITATION_OPEN = "\ue200cite\ue202"
_CITATION_CLOSE = "\ue201"
_RULE_LINE = re.compile(r"(?m)^[ \t]*[-*_]{3,}[ \t]*(?:\n|$)")
_PIPE = re.compile(r"\\.|(\|)")
_TABLE_SEPARATOR = re.compile(r":?-+:?")
_TABLE_NOTICE = "Table omitted; see the conversation."


def _strip_scaffolding(text: str) -> str:
    lines = []
    fence = ""
    last_was_notice = False
    for line in text.split("\n"):
        match = _CODE_FENCE.fullmatch(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
            continue
        if match and (match[1][0] != "`" or "`" not in match[2]):
            fence = match[1]
            if not last_was_notice:
                lines.append(_CODE_NOTICE)
                last_was_notice = True
        elif _SOURCE_TAIL.fullmatch(line):
            break
        elif not _MARKER_LINE.fullmatch(line):
            lines.append(line)
            if line.strip():
                last_was_notice = False
    return "\n".join(lines)


def _strip_link_destinations(line: str) -> str | None:
    # Pair unescaped parentheses once per line; malformed links cannot rescan a suffix.
    openings = []
    endings = {}
    labels = []
    label_start = None
    for token in _LINK_TOKEN.finditer(line):
        pos = token.start()
        if token[0] == "(":
            openings.append(pos)
        elif token[0] == ")" and openings:
            endings[openings.pop()] = pos
        elif token[0] == "[":
            label_start = pos
        elif token[0] == "]" and label_start is not None:
            if line.startswith("(", pos + 1):
                labels.append((label_start, pos))
            label_start = None

    if not labels:
        return line
    pieces = []
    cursor = 0
    image_start = len(line) - len(line.lstrip(" \t"))
    for start, label_end in labels:
        end = endings.get(label_end + 1)
        if start < cursor or end is None:
            continue
        if start == image_start + 1 and line[image_start] == "!" and end == len(line.rstrip(" \t")) - 1:
            return None  # Omit standalone images, including those with empty alt text.
        if label_end == start + 1:
            continue
        label = _LINK_TOKEN.sub(lambda token: token[1] or token[0], line[start + 1:label_end])
        pieces.extend((line[cursor:start], label))
        cursor = end + 1
    pieces.append(line[cursor:])
    return "".join(pieces)


def _strip_native_citations(line: str) -> str:
    pieces = []
    cursor = 0
    while (start := line.find(_CITATION_OPEN, cursor)) != -1:
        end = line.find(_CITATION_CLOSE, start + len(_CITATION_OPEN))
        if end == -1:
            break  # No later opener on this line can have a closer either.
        pieces.append(line[cursor:start])
        cursor = end + 1
    pieces.append(line[cursor:])
    return "".join(pieces)


def _pipe_cells(line: str) -> list[str]:
    line = line.strip()
    pipes = [match.start() for match in _PIPE.finditer(line) if match[1]]
    if not pipes:
        return []
    edges = [-1, *pipes, len(line)]
    if pipes[0] == 0:
        edges = edges[1:]
    if pipes[-1] == len(line) - 1:
        edges = edges[:-1]
    return [line[start + 1:end].strip() for start, end in zip(edges, edges[1:])]


def _omit_tables(text: str) -> str:
    lines = text.split("\n")
    cells = [_pipe_cells(line) for line in lines]
    result = []
    last_was_notice = False
    i = 0
    while i < len(lines):
        if (cells[i] and i + 1 < len(lines) and len(cells[i]) == len(cells[i + 1])
                and all(_TABLE_SEPARATOR.fullmatch(cell) for cell in cells[i + 1])):
            if not last_was_notice:
                result.append(_TABLE_NOTICE)
                last_was_notice = True
            i += 2
            while i < len(lines) and cells[i]:
                i += 1
        else:
            result.append(lines[i])
            if lines[i].strip():
                last_was_notice = False
            i += 1
    return "\n".join(result)


def clean_agent_text(text: str) -> str:
    """Strip transcript scaffolding; leave linguistic rewrites to Phonon."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _strip_scaffolding(text)
    text = "\n".join(_strip_native_citations(line) for line in text.split("\n"))
    text = _RULE_LINE.sub("", text)

    text = _omit_tables(text)
    text = "\n".join(cleaned for line in text.split("\n")
                     if (cleaned := _strip_link_destinations(line)) is not None)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"(?m)^[ \t]*(?:>\s*|[-*+]\s+|\d+\.\s+)", "", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"\1", text)
    text = re.sub(r"(?<!\w)\[\d+\]", "", text)
    text = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]\uFE0F?", "", text)
    text = text.replace("`", "")
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
