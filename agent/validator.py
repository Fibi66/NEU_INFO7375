"""Code checks that run on every draft reply before the traveler sees it.

Implements the A2 self-check and the A3 rule that every number in a reply must match a
retrieved record: prices, travel times and opening hours are compared with tool results,
the trip record and the traveler's own messages. Plan times chosen by the agent are not facts
and are not checked.
"""
import re

MONEY = re.compile(r"\$\s?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)")
NUMBER = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)")
DURATION = re.compile(r"\b(\d{1,3})(?:\s|-)?(?:min|mins|minute|minutes)\b", re.I)
CLOCK = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\s?([ap]\.?m\.?)?", re.I)
HOURS_WORD = re.compile(r"\b(open|opens|opening|close|closes|closing|until|last entry)\b", re.I)
BOOKING_CLAIM = re.compile(r"\b(i(?:'ve| have) (?:just )?booked|(?:is|are|now) booked|booking (?:is )?confirmed|confirmation (?:no\.?|number|code))", re.I)
RULE_NUMBERS = {20}  # the 20-minute buffer from the system prompt


def _money(raw: str) -> str:
    return f"{float(raw.replace(',', '')):.2f}"


def _clock(h, m, ampm) -> str:
    h = int(h)
    if ampm:
        ampm = ampm.lower().replace(".", "")
        if ampm == "pm" and h < 12:
            h += 12
        if ampm == "am" and h == 12:
            h = 0
    return f"{h:02d}:{int(m):02d}"


def evidence_sets(texts):
    money, ints, clocks = set(), set(RULE_NUMBERS), set()
    for text in texts:
        for raw in NUMBER.findall(text):
            try:
                value = float(raw.replace(",", ""))
            except ValueError:
                continue
            money.add(f"{value:.2f}")
            if value.is_integer():
                ints.add(int(value))
        for h, m, ampm in CLOCK.findall(text):
            clocks.add(_clock(h, m, ampm))
    return money, ints, clocks


def collect_evidence(messages) -> list:
    """Tool results, Anthropic web_search results, plus traveler messages (carrying state block)."""
    out = []
    for msg in messages:
        kind = getattr(msg, "type", "")
        extra = getattr(msg, "additional_kwargs", {}) or {}
        if kind == "tool" or (kind == "human" and not extra.get("app_feedback")):
            content = msg.content if isinstance(msg.content, str) else " ".join(
                b.get("text", "") if isinstance(b, dict) else str(b) for b in msg.content)
            out.append(content)
        elif kind == "ai" and isinstance(msg.content, list):
            # Also collect server-side web_search_tool_result blocks returned by Anthropic native web search
            for b in msg.content:
                if isinstance(b, dict) and b.get("type") == "web_search_tool_result":
                    out.append(str(b.get("content", "")))
    return out


def check_reply(reply: str, evidence_texts: list, stage: str = "plan") -> dict:
    money_ev, int_ev, clock_ev = evidence_sets(evidence_texts)
    unverified, counts = [], {"money": 0, "durations": 0, "hours": 0}
    for line in reply.splitlines():
        low = line.lower()
        if "not verified" in low or "(est" in low or "approx" in low or low.strip().startswith(("verified:", "**verified")):
            continue  # labelled as unverified/estimate, or the source line itself
        for m in MONEY.finditer(line):
            counts["money"] += 1
            if _money(m.group(1)) not in money_ev and _money(m.group(1)) != "0.00":
                unverified.append("$" + m.group(1))
        for m in DURATION.finditer(line):
            counts["durations"] += 1
            if int(m.group(1)) not in int_ev:
                unverified.append(m.group(0))
        for w in HOURS_WORD.finditer(line):
            for h, mi, ampm in CLOCK.findall(line[w.end(): w.end() + 30]):
                counts["hours"] += 1
                if _clock(h, mi, ampm) not in clock_ev:
                    unverified.append(_clock(h, mi, ampm))
    facts = sum(counts.values())
    unverified = list(dict.fromkeys(unverified))
    problems = []
    if unverified:
        problems.append("not found in any tool result or the trip record: " + ", ".join(unverified))
    limit = 3 if stage == "intake" else 1
    questions = reply.count("?")
    if questions > limit:
        problems.append(f"{questions} questions; ask at most {limit}")
    has_table = any(line.strip().startswith("|") for line in reply.splitlines())
    words = len(reply.split())
    max_words = 350 if stage in ("plan", "compare") else 220
    if not has_table and words > max_words:
        problems.append(f"{words} words; keep it under {max_words}")
    needs_sources = (counts["money"] or counts["hours"]) and stage != "intake"
    if needs_sources and "verified:" not in reply.lower():
        problems.append('add a "Verified:" line with each source and its fetched time')
    if BOOKING_CLAIM.search(reply) and not any("BOOKED" in t or '"status":"confirmed"' in t.replace(" ", "") for t in evidence_texts):
        problems.append("says something is booked, but no tool result shows a confirmed booking")
    return {"ok": not problems, "problems": problems, "facts_checked": facts, "unverified": unverified,
            "words": words, "questions": questions}
