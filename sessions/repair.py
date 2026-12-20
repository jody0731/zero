"""Repair receipts for damaged session logs."""

from core import attribution, entries, timeline
from sessions.entries import build_record, encode_record


def record_failure(log, inbox, error, *, prefix=None, ending=None, reserved=False):
    """Find or durably append the one terminal receipt for a damaged turn."""
    log.check_lock()
    prefix = log.read_prefix() if prefix is None else prefix
    if receipt := sealed_receipt(prefix, inbox, ending):
        return receipt
    fields = dict(ending or {"outcome": "crashed", "error": error})
    fields["inbox"] = inbox
    receipt_id = prefix.receipt_id_for(log.path.stem, inbox, fields, reserved=reserved)

    def matches(record):
        return record.entry.id == receipt_id and timeline.matches_repair_receipt(
            record, log.path.stem, inbox, prefix,
        )

    return write_repair(log, prefix, "turn_end", receipt_id, fields, matches)


def sealed_receipt(prefix, inbox, ending):
    # Only a sealed tail can be a retry. Earlier damage may belong to
    # another caller with the same inbox ID.
    if prefix.invalid_offset is not None or not prefix.spans:
        return None
    receipt = prefix.spans[-1].receipt
    if (receipt != prefix.last or not entries.has(receipt.entry, "turn_end")
            or receipt.entry.get("inbox") != inbox):
        return None
    if ending and ending.get("actor"):
        # A lost opening supplies its submitter on the end. The prior end
        # may instead name a stopper, so prefer its surviving opening.
        pending = timeline.unfinished_turn(timeline.branch(prefix.records[:-1]))
        owner = pending[0].entry if pending else receipt.entry
        if attribution.entry_owner_key(ending) != attribution.entry_owner_key(owner):
            return None
    return receipt


def seal_damage(log, prefix, terminal):
    """Close a damaged span without writing another end for a settled turn."""
    record = repair_boundary(log.path.stem, prefix, terminal)
    return append_repair_record(log, prefix, record, lambda record: timeline.matches_repair_boundary(
        record, log.path.stem, terminal, prefix,
    ))


def repair_boundary(session, prefix, terminal):
    return repair_record(prefix, "note", timeline.repair_boundary_id(session, prefix),
                         {"kind": timeline.REPAIR_BOUNDARY, "terminal": terminal.entry.id})


def restore_header(log, prefix, *, fields, recorded_at):
    """Seal damage before the first trusted record with a native header."""
    entry = entries.make("header", id=timeline.repair_header_id(log.path.stem))
    header = timeline.validate_record(build_record(
        1, "session", 0, recorded_at=recorded_at, fields={**fields, "entry": entry},
    ))
    return append_repair_record(log, prefix, header, lambda record: timeline.matches_repair_header(
        record, log.path.stem,
    ))


def write_repair(log, prefix, kind, repair_id, fields, matches):
    return append_repair_record(log, prefix, repair_record(prefix, kind, repair_id, fields), matches)


def repair_record(prefix, kind, repair_id, fields):
    recorded_at = fields.pop("time", None) or prefix.cutoff_at
    if prefix.last is not None and recorded_at != prefix.cutoff_at:
        fields["repair_cutoff_at"] = prefix.cutoff_at
    last = prefix.last
    links = (entries.Link(timeline.LOG_REPAIR, last.entry.id),) if last else None
    entry = entries.make(kind, id=repair_id, links=links)
    parent = last.seq if last else 0
    return timeline.validate_transition(last, timeline.validate_record(build_record(
        parent + 1, kind, parent, recorded_at=recorded_at, fields={**fields, "entry": entry},
    )))


def append_repair_record(log, prefix, record, matches):
    tail = b""
    if prefix.invalid_offset is not None:
        with log.path.open("rb") as stream:
            tail = read_partial_line(stream, prefix.invalid_offset)
    if tail:
        try:
            candidate = timeline.read_line(tail, prefix.last)
        except (ValueError, TypeError, KeyError, RecursionError):
            candidate = None
        if (candidate is not None and encode_record(candidate)[:-1] == tail
                and matches(candidate)):
            log.append_repair(b"\n")
            return candidate
    # A complete JSON object without its newline was never a trusted record.
    log.append_repair((b"\x00\n" if tail else b"") + encode_record(record))
    return record


def read_partial_line(stream, offset):
    stream.seek(offset)
    return stream.read().rsplit(b"\n", 1)[-1]
