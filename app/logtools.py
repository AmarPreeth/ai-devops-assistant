"""
logtools.py - prepares a log BEFORE it is sent to the AI.

Why: a 2,000,000 character log is roughly 500,000 tokens. An AI model cannot
read that in one request (and free API plans allow far less), so we:
  1. redact()   hide passwords, keys and tokens.
  2. condense() group repeated lines and keep the most useful ones,
                until the text fits in the budget.
This is plain Python. No AI is used here.
"""

import os
import re
from collections import Counter

# How many characters of log are sent to the AI. 15,000 is about 5,000 tokens,
# which fits a free plan limit of 8,000 tokens per minute. Paid plans can raise
# it with the LOG_AI_CHARS setting.
DEFAULT_BUDGET = 15000
MAX_ENTRY_CHARS = 600
IP_ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def budget() -> int:
    return int(os.getenv("LOG_AI_CHARS") or DEFAULT_BUDGET)


# ---------------------------------------------------------------------------
# 1. Hiding secrets (best effort: it cannot recognise every kind of secret)
# ---------------------------------------------------------------------------

SECRET_PATTERNS = [
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"(?i)((?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|token)"
                r"[\"']?\s*[=:]\s*[\"']?)[^\s\"',;&]{4,}"), r"\1[REDACTED]"),
    (re.compile(r"(://[^/\s:@]+:)[^/\s@]+(@)"), r"\1[REDACTED]\2"),
    (re.compile(r"\b(?:gsk_|sk-|ghp_|github_pat_|AKIA)[A-Za-z0-9_-]{12,}"), "[REDACTED]"),
]


def redact(text: str) -> str:
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# ---------------------------------------------------------------------------
# 2. Condensing a large log
# ---------------------------------------------------------------------------

TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d|\b[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d|\d\d/[A-Z][a-z]{2}/\d{4}:")
SEVERE = re.compile(r"(?i)\b(error|critical|fatal|panic|exception|traceback|failed|failure)\b|Error:|Exception:")
WARNING = re.compile(r"(?i)\bwarn(ing)?\b")
# Lines that record a change often explain WHY something broke.
CHANGE = re.compile(r"(?i)\b(deploy\w*|release\w*|restart\w*|start(ed|ing)?|shutdown|config\w*|changed|"
                    r"update[ds]?|upgrade\w*|rollback|rule\w*|firewall|migration)\b")
# Extra words that matter for a particular task.
FOCUS = {
    "security": re.compile(r"(?i)denied|\bdeny\b|unauthori[sz]ed|forbidden|\b40[13]\b|failure|sudo|role|"
                           r"union|select\b|\.\./|%2e|%3c|<script"),
    "performance": re.compile(r"(?i)\d{3,}\s*ms\b|slow|time[d ]?out|latency|\bgc\b|memory|\bcpu\b"),
}


def split_entries(lines: list[str]) -> list[str]:
    """Join multi-line messages (such as Python tracebacks) into one entry."""
    stamped = sum(1 for line in lines[:500] if TIMESTAMP.search(line[:60]))
    if stamped < len(lines[:500]) / 2:
        return lines                       # no timestamps: one line = one entry
    entries: list[str] = []
    for line in lines:
        if entries and not TIMESTAMP.search(line[:60]):
            if len(entries[-1]) < MAX_ENTRY_CHARS:
                entries[-1] += "\n" + line
        else:
            entries.append(line)
    return entries


def shape_of(entry: str) -> str:
    """The entry with times and numbers removed, so repeats can be recognised."""
    without_time = TIMESTAMP.sub("", entry, count=1)
    return re.sub(r"\b[0-9a-f]{8,}\b|\d+", "#", without_time)


def condense(text: str, task: str = "root_cause", limit: int | None = None) -> tuple[str, str]:
    """Return (text_for_the_ai, note). The note is "" if nothing was changed."""
    limit = limit or budget()
    if len(text) <= limit:
        return text, ""

    lines = [line for line in text.splitlines() if line.strip()]
    entries = split_entries(lines)

    groups: dict[str, dict] = {}
    for position, entry in enumerate(entries):
        key = shape_of(entry)
        if key in groups:
            groups[key]["count"] += 1
            groups[key]["last"] = entry
        else:
            groups[key] = {"position": position, "count": 1, "first": entry, "last": entry, "ips": {}}
        for ip in IP_ADDRESS.findall(entry):          # a dict keeps the order
            groups[key]["ips"][ip] = None

    focus = FOCUS.get(task)
    tiers: list[list[dict]] = [[], [], [], []]   # errors, warnings, changes, other
    for group in groups.values():
        entry = group["first"]
        if SEVERE.search(entry) or (focus and focus.search(entry)):
            tiers[0].append(group)
        elif WARNING.search(entry):
            tiers[1].append(group)
        elif CHANGE.search(entry):
            tiers[2].append(group)
        else:
            tiers[3].append(group)
    tiers[3].sort(key=lambda g: (g["count"], g["position"]))   # rare lines first

    def render(group: dict) -> str:
        shown = group["first"][:MAX_ENTRY_CHARS]
        if group["count"] > 1:
            last_line = group["last"].splitlines()[0][:200]
            shown += f"\n  [similar entry occurred {group['count']} times; last one: {last_line}]"
            if len(group["ips"]) > 1:
                shown += f"\n  [{len(group['ips'])} different IP addresses, e.g. {', '.join(list(group['ips'])[:5])}]"
        return shown

    levels = Counter(m.group(1).upper() for line in lines
                     if (m := re.search(r"\b(DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL|FATAL)\b", line)))
    header = (f"CONDENSED LOG. Original: {len(lines):,} lines, {len(text):,} characters. "
              f"Levels: {dict(levels) or 'not marked'}.\n"
              f"First line: {lines[0][:200]}\nLast line: {lines[-1][:200]}\n"
              "Similar lines are grouped with exact counts. Some lines are left out.\n---")

    chosen: dict[int, str] = {}
    room = limit - len(header) - 1

    def take(group: dict, allowance: int) -> int:
        block = render(group)
        if group["position"] in chosen or len(block) + 1 > allowance:
            return 0
        chosen[group["position"]] = block
        return len(block) + 1

    # First give each tier its own share, so a flood of errors cannot push out
    # the one "release deployed" line that explains them.
    for tier, share in zip(tiers, (0.55, 0.15, 0.2, 0.1)):
        allowance = int((limit - len(header)) * share)
        average = sum(len(render(g)) + 1 for g in tier) / len(tier) if tier else 1
        # Too many to fit: sample evenly across the whole time range.
        step = max(1, int(len(tier) * average / max(allowance, 1)) + 1)
        for group in tier[::step]:
            used = take(group, min(allowance, room))
            allowance -= used
            room -= used
    for tier in tiers:                       # fill any space still free
        for group in tier:
            room -= take(group, room)

    # Still room left? Add more individual lines, errors first, spread over time.
    for tier in tiers[:3]:
        shapes = {shape_of(group["first"]) for group in tier}
        extra = [(i, e) for i, e in enumerate(entries) if i not in chosen and shape_of(e) in shapes]
        if not extra:
            continue
        average = sum(len(e) + 1 for _, e in extra) / len(extra)
        step = max(1, int(len(extra) * average / max(room, 1)) + 1)
        for position, entry in extra[::step]:
            block = entry[:MAX_ENTRY_CHARS]
            if len(block) + 1 <= room:
                chosen[position] = block
                room -= len(block) + 1

    body = "\n".join(chosen[position] for position in sorted(chosen))
    note = (f"Large log condensed: {len(lines):,} lines ({len(text):,} characters) "
            f"reduced to {len(body):,} characters before analysis. Some lines were not seen by the AI.")
    return f"{header}\n{body}", note
