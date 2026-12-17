"""Reads emails into a plain structure for the rules engine.

.eml: standard library. .msg: needs the optional 'extract-msg' package.
Read-only; never opens attachment contents, only lists their names.
"""
import os
from email import policy
from email.parser import BytesParser


def parse_eml_bytes(data, max_depth=5):
    return _parse_eml(BytesParser(policy=policy.default).parsebytes(data), 0, max_depth)


def read_email(path, max_depth=5):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".eml":
        with open(path, "rb") as handle:
            return parse_eml_bytes(handle.read(), max_depth)
    if ext == ".msg":
        return _read_msg(path, max_depth)
    raise ValueError(f"Unsupported email type: {ext}")


def _parse_eml(msg, depth, max_depth):
    body = msg.get_body(preferencelist=("plain", "html"))
    attachments, embedded, truncated = [], [], False
    for part in msg.iter_attachments():
        if part.get_content_type() == "message/rfc822":
            if depth >= max_depth:
                truncated = True
            else:
                embedded.append(_parse_eml(part.get_content(), depth + 1, max_depth))
        else:
            attachments.append(part.get_filename() or "")
    return {
        "subject": str(msg["subject"] or ""),
        "from": str(msg["from"] or ""),
        "to": str(msg["to"] or ""),
        "date": str(msg["date"] or ""),
        "body": body.get_content() if body else "",
        "attachments": attachments,
        "embedded": embedded,
        "truncated": truncated,
    }


def _read_msg(path, max_depth):
    try:
        import extract_msg
    except ImportError:
        raise RuntimeError("Reading .msg needs: pip install extract-msg") from None
    msg = extract_msg.Message(path)
    try:
        return _parse_msg(msg, 0, max_depth, extract_msg)
    finally:
        msg.close()


def _parse_msg(msg, depth, max_depth, extract_msg):
    attachments, embedded, truncated = [], [], False
    for att in msg.attachments:
        data = getattr(att, "data", None)
        if isinstance(data, extract_msg.Message):
            if depth >= max_depth:
                truncated = True
            else:
                embedded.append(_parse_msg(data, depth + 1, max_depth, extract_msg))
        else:
            attachments.append(getattr(att, "longFilename", None) or getattr(att, "shortFilename", None) or "")
    return {
        "subject": msg.subject or "",
        "from": msg.sender or "",
        "to": msg.to or "",
        "date": str(msg.date or ""),
        "body": msg.body or "",
        "attachments": attachments,
        "embedded": embedded,
        "truncated": truncated,
    }


def walk(mail):
    """Yield the email and every embedded email beneath it."""
    yield mail
    for child in mail["embedded"]:
        yield from walk(child)


def is_truncated(mail):
    """True if any level hit the depth cap and left embedded emails unread."""
    return any(m["truncated"] for m in walk(mail))
