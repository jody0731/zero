"""Speak the answer in reading order. Only live listeners receive playback events."""

import re
import threading

from components.media.speech import clean_speech_text

LEAD_CHARS = 160
SECTION_CHARS = 480
SENTENCE = re.compile(r'(?<=[.!?。！？])(?:["”’)]*)\s+|(?<=[。！？])')
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
CONTAINER = re.compile(r" {0,3}(?:(>)[ \t]?|(?:[-*+]|\d+[.)])[ \t])")
TABLE = re.compile(r"^\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?$")


def block_content(line):
    # Consume only the separator after each marker. Four more spaces
    # still identify an indented code block inside a quote or a list.
    prefix = []
    start = 0
    while match := CONTAINER.match(line, start):
        # Quotes repeat their marker. Lists continue at the content column.
        prefix.append(match[1] or match.end() - start)
        start = match.end()
    return line[start:], prefix


def closes_fence(line, marker, prefix):
    # Anything beyond the opening containers is literal code, including
    # an example of a fenced block nested inside a quote.
    start = 0
    for part in prefix:
        if part == ">":
            quote = CONTAINER.match(line, start)
            if not quote or not quote[1]:
                return False
            start = quote.end()
        else:
            if not line.startswith(" " * part, start):
                return False
            start += part
    closing = FENCE.fullmatch(line.rstrip(" \t"), start)
    return closing is not None and closing[1].startswith(marker)


def paragraphs(text):
    """Keep prose and link labels, skipping code blocks and Markdown tables."""
    lines = text.splitlines()
    fence = None
    table = False
    words = []
    for index, line in enumerate(lines):
        if fence:
            if closes_fence(line, *fence):
                fence = None
            continue
        line, prefix = block_content(line)
        marker = FENCE.match(line)
        if marker:
            fence = marker[1], prefix
        value = line.strip()
        if "|" not in value:
            table = False
        elif index + 1 < len(lines) and TABLE.fullmatch(block_content(lines[index + 1])[0].strip()):
            table = True
        if (not value or fence or table or line.startswith(("    ", "\t"))
                or (value.startswith("|") and value.endswith("|"))
                or re.fullmatch(r"([-*_])\1{2,}", value)):
            if words:
                yield " ".join(words)
                words.clear()
            continue
        value = re.sub(r"^#{1,6}\s+", "", value)
        value = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", value)
        value = clean_speech_text(value)
        value = re.sub(r"(\*{1,2}|__|~~)(.+?)\1", r"\2", value)
        if value:
            words.append(value)
    if words:
        yield " ".join(words)


def sections(text):
    """Give the lead its own request. Group short lines to avoid a call per bullet."""
    lead = True
    section = ""
    for part in _parts(text):
        if lead:
            yield part
            lead = False
        else:
            if len(section) + 1 + len(part) > SECTION_CHARS and section:
                yield section
                section = ""
            section = section + " " + part if section else part
    if section:
        yield section


def _parts(text):
    limit = LEAD_CHARS
    for paragraph in paragraphs(text):
        start = 0
        while start < len(paragraph):
            end = start + limit
            stops = SENTENCE.finditer(paragraph, start, end + 1)
            if limit == LEAD_CHARS and (lead := next(stops, None)):
                end = lead.end()
            elif end < len(paragraph):
                end = max((match.end() for match in stops), default=paragraph.rfind(" ", start, end + 1))
                if end <= start:
                    end = start + limit
            chunk = paragraph[start:end].strip()
            if chunk:
                yield chunk
                limit = SECTION_CHARS
            start = end
            while start < len(paragraph) and paragraph[start].isspace():
                start += 1


class Narration:
    """One producer per session. A cancelled in-flight call may still fill
    the Listen cache, but cannot queue playback or start another section.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.closed = False

    def pending(self):
        with self.lock:
            return list(self.active)

    def shutdown(self):
        with self.lock:
            self.closed = True
            self.active.clear()

    def stop(self, sid, reply=None):
        with self.lock:
            if sid in self.active and (reply is None or self.active[sid][0] == reply):
                del self.active[sid]
                return True
        return False

    def start(self, sid, turn_seq, reply, text, synthesize, publish, listening):
        token = (reply, turn_seq)
        with self.lock:
            if self.closed or self.active.get(sid) == token:
                return
            self.active[sid] = token

        def current():
            with self.lock:
                selected = self.active.get(sid) is token
            return selected and listening()

        def report(phase, **fields):
            publish(sid, {"auto_speak": {
                "phase": phase, "reply_entry_id": reply, "turn_seq": turn_seq, **fields,
            }}, turn_seq=turn_seq)

        def produce():
            try:
                parts = sections(text)
                first = next(parts, None)
                if first is None or not current():
                    return
                report("preparing")
                part = first
                while part and current():
                    audio = synthesize(part, current)
                    if audio is None or not current():
                        return
                    report("audio", attachment_id=audio["attachment_id"], media_type=audio["media_type"])
                    part = next(parts, None)
                if current():
                    report("finished")
            except Exception as error:
                if current():
                    report("failed", error=str(error))
            finally:
                with self.lock:
                    if self.active.get(sid) is token:
                        del self.active[sid]

        try:
            threading.Thread(target=produce, name=f"auto-speak-{sid}", daemon=True).start()
        except RuntimeError as error:
            if self.stop(sid, reply):
                report("failed", error=str(error))
