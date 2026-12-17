"""Redact names in supported email working copies."""
import base64
import binascii
import hashlib
import quopri
import re
from email import policy
from email.encoders import encode_base64
from email.parser import BytesParser
from pathlib import Path

from lxml import etree, html

from extract_content import IncompleteContent, MAX_BYTES, _html_email, extract_bytes
from redact_working_copy import _excel, _patterns, _replace, _word


def redact_email(data, names, folders, max_depth, *, ignore_excel_formulas=False,
                 assessed_images_sha256=None):
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        raise IncompleteContent("Email content is invalid or exceeds the size limit")
    allow_images = assessed_images_sha256 is not None
    if allow_images and hashlib.sha256(data).hexdigest() != assessed_images_sha256:
        raise IncompleteContent("Email image assessment does not match the content")
    message = BytesParser(policy=policy.default).parsebytes(data)
    if (not message.is_multipart() and message.get_content_type() == "text/plain"
            and message.get_content_disposition() is None and not message.get_filename()):
        return _redact_plain_email(data, names, folders, max_depth)
    patterns = _patterns(names)
    if any(pattern.search(folder) for pattern in patterns for folder in folders):
        raise IncompleteContent("A name requiring redaction appears in the source folder path")
    original_images = [] if allow_images else None
    extract_bytes("email.eml", data, max_depth, ignore_excel_formulas=ignore_excel_formulas,
                  assessment_images=original_images)
    counts = [0] * len(patterns)
    _redact_message(message, patterns, counts, 0, max_depth,
                    ignore_excel_formulas=ignore_excel_formulas, allow_images=allow_images)
    if any(count == 0 for count in counts):
        raise IncompleteContent("A name identified for redaction could not be removed exactly")
    result = message.as_bytes(policy=policy.SMTP)
    if len(result) > MAX_BYTES:
        raise IncompleteContent("Redacted email exceeds the size limit")
    output_images = [] if allow_images else None
    extracted = extract_bytes("email.eml", result, max_depth, ignore_excel_formulas=ignore_excel_formulas,
                              assessment_images=output_images)
    if output_images != original_images:
        raise IncompleteContent("Email images changed during redaction")
    if any(pattern.search(extracted) for pattern in patterns):
        raise IncompleteContent("A name remains in the redacted email")
    return result


def _check_headers(message, patterns):
    if message.defects:
        raise IncompleteContent("Email has malformed MIME content")
    if message.get_content_type() in {"multipart/signed", "multipart/encrypted"}:
        raise IncompleteContent("Signed or encrypted emails require review")
    for key in ("Content-Type", "Content-Transfer-Encoding", "Content-Disposition", "MIME-Version"):
        if len(message.get_all(key, [])) > 1:
            raise IncompleteContent("Duplicate MIME headers require review")
    for key, value in message.items():
        if (getattr(value, "defects", ())
                or key.casefold() == "content-md5"
                or key.casefold().startswith(("dkim-", "domainkey-", "arc-"))):
            raise IncompleteContent("Signed, malformed or unsupported email headers require review")
        if any(pattern.search(str(value)) for pattern in patterns):
            raise IncompleteContent("A name requiring redaction appears in an email header")


def _decoded_part(part):
    encoding = str(part.get("Content-Transfer-Encoding", "7bit")).strip().casefold()
    if encoding not in {"7bit", "8bit", "base64", "quoted-printable"}:
        raise IncompleteContent("Email transfer encoding cannot be safely redacted")
    payload = part.get_payload(decode=True)
    if payload is None or part.defects:
        raise IncompleteContent("Email body or attachment could not be decoded")
    raw = part.get_payload()
    if not isinstance(raw, str):
        raise IncompleteContent("Email body or attachment has an invalid payload")
    if encoding == "base64":
        try:
            compact = re.sub(rb"\s+", b"", raw.encode("ascii"))
            if base64.b64decode(compact, validate=True) != payload:
                raise IncompleteContent("Email base64 payload could not be verified")
        except (UnicodeEncodeError, binascii.Error) as error:
            raise IncompleteContent("Email base64 payload is invalid") from error
    elif encoding == "quoted-printable" and re.search(r"=(?![0-9A-Fa-f]{2}|\r?\n)", raw):
        raise IncompleteContent("Email quoted-printable payload is invalid")
    elif encoding == "7bit" and any(byte > 127 or byte == 0 for byte in payload):
        raise IncompleteContent("Invalid 7-bit email payload")
    return payload


def _set_encoded_payload(part, payload):
    part.set_payload(payload)
    if part.get("Content-Transfer-Encoding") is not None:
        del part["Content-Transfer-Encoding"]
    encode_base64(part)


def _redact_html(value, patterns, counts):
    _html_email(value)
    try:
        parser = html.HTMLParser(encoding="utf-8", no_network=True, recover=False)
        root = html.document_fromstring(value.encode("utf-8"), parser=parser)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError) as error:
        raise IncompleteContent("HTML email could not be safely rebuilt") from error

    fields = []

    def collect(node):
        if not isinstance(node.tag, str):
            node.text = _replace(node.text or "", patterns, counts)
            return
        if node.text:
            fields.append((node, "text"))
        for key, value in list(node.attrib.items()):
            node.set(key, _replace(value, patterns, counts))
        for child in node:
            collect(child)
            if child.tail:
                fields.append((child, "tail"))

    collect(root)
    for index, pattern in enumerate(patterns):
        values = [getattr(node, attr) or "" for node, attr in fields]
        text = "".join(values)
        for match in reversed(list(pattern.finditer(text))):
            offsets = []
            offset = 0
            for value in values:
                offsets.append((offset, offset + len(value)))
                offset += len(value)
            first = next(i for i, (_, end) in enumerate(offsets) if end > match.start())
            last = next(i for i, (_, end) in enumerate(offsets) if end >= match.end())
            before = values[first][:match.start() - offsets[first][0]]
            after = values[last][match.end() - offsets[last][0]:]
            values[first] = before + "[REDACTED]" + (after if first == last else "")
            for i in range(first + 1, last):
                values[i] = ""
            if last != first:
                values[last] = after
            counts[index] += 1
        for (node, attr), value in zip(fields, values):
            setattr(node, attr, value)
    output = html.tostring(root, encoding="unicode", method="html")
    checked = _html_email(output)
    if any(pattern.search(checked) for pattern in patterns):
        raise IncompleteContent("A name remains in the rebuilt HTML email")
    return output


def _redact_message(message, patterns, counts, depth, max_depth, *,
                    ignore_excel_formulas=False, allow_images=False):
    _check_headers(message, patterns)
    content_type = message.get_content_type()
    if content_type == "message/rfc822":
        if depth >= max_depth:
            raise IncompleteContent("Embedded email exceeds the depth limit")
        children = message.get_payload()
        if not isinstance(children, list) or not children:
            raise IncompleteContent("Embedded email cannot be read")
        for child in children:
            _redact_message(child, patterns, counts, depth + 1, max_depth,
                            ignore_excel_formulas=ignore_excel_formulas, allow_images=allow_images)
        return
    if message.is_multipart():
        for child in message.iter_parts():
            _redact_message(child, patterns, counts, depth, max_depth,
                            ignore_excel_formulas=ignore_excel_formulas, allow_images=allow_images)
        return

    payload = _decoded_part(message)
    filename = message.get_filename()
    if message.get_content_disposition() == "attachment" or filename:
        if not filename:
            raise IncompleteContent("Unnamed attachment requires review")
        extension = Path(filename).suffix.lower()
        if extension == ".txt":
            try:
                payload = _replace(payload.decode("utf-8-sig"), patterns, counts).encode("utf-8")
            except UnicodeError as error:
                raise IncompleteContent("Text attachment encoding is unsupported") from error
        elif extension == ".docx":
            payload = _word(payload, patterns, counts, allow_images=allow_images)
        elif extension == ".xlsx":
            payload = _excel(payload, patterns, counts, ignore_formulas=ignore_excel_formulas,
                             allow_images=allow_images)
        elif extension == ".pptx":
            from powerpoint_document import redact_powerpoint
            payload = redact_powerpoint(payload, patterns, counts, allow_images=allow_images)
        elif extension == ".eml":
            if depth >= max_depth:
                raise IncompleteContent("Embedded email exceeds the depth limit")
            child = BytesParser(policy=policy.default).parsebytes(payload)
            _redact_message(child, patterns, counts, depth + 1, max_depth,
                            ignore_excel_formulas=ignore_excel_formulas, allow_images=allow_images)
            payload = child.as_bytes(policy=policy.SMTP)
        else:
            raise IncompleteContent(f"Attachment redaction is unsupported: {extension or '(none)'}")
    elif content_type in {"text/plain", "text/html"}:
        charset = message.get_content_charset() or "ascii"
        try:
            value = payload.decode(charset, errors="strict")
            if content_type == "text/html":
                value = _redact_html(value, patterns, counts)
            else:
                value = _replace(value, patterns, counts)
            payload = value.encode(charset, errors="strict")
        except (UnicodeError, LookupError) as error:
            raise IncompleteContent("Email body character encoding is unsupported") from error
    else:
        raise IncompleteContent(f"Unsupported email content type: {content_type}")
    _set_encoded_payload(message, payload)


def _redact_plain_email(data, names, folders, max_depth):
    patterns = _patterns(names)
    if any(pattern.search(folder) for pattern in patterns for folder in folders):
        raise IncompleteContent("A name requiring redaction appears in the source folder path")
    if not isinstance(data, bytes) or len(data) > MAX_BYTES:
        raise IncompleteContent("Email content is invalid or exceeds the size limit")
    message = BytesParser(policy=policy.default).parsebytes(data)
    if (message.defects or message.is_multipart() or message.get_content_type() != "text/plain"
            or message.get_content_disposition() is not None or message.get_filename()):
        raise IncompleteContent("Only single-part plain-text emails without attachments can be redacted")
    for key in ("Content-Type", "Content-Transfer-Encoding", "MIME-Version"):
        if len(message.get_all(key, [])) > 1:
            raise IncompleteContent("Duplicate MIME headers require review")
    for key, value in message.items():
        lower = key.casefold()
        if (getattr(value, "defects", ())
                or lower.startswith(("dkim-", "domainkey-", "arc-"))
                or (lower.startswith("content-") and lower not in {
                    "content-type", "content-transfer-encoding"})):
            raise IncompleteContent("Signed, malformed or unsupported email headers require review")
        if any(pattern.search(str(value)) for pattern in patterns):
            raise IncompleteContent("A name requiring redaction appears in an email header")
    separators = [(data.find(value), value) for value in (b"\r\n\r\n", b"\n\n")]
    separators = [(offset, value) for offset, value in separators if offset >= 0]
    if not separators:
        raise IncompleteContent("Email header and body could not be separated")
    _, separator = min(separators)
    headers, raw_body = data.split(separator, 1)
    encoding = str(message.get("Content-Transfer-Encoding", "7bit")).strip().casefold()
    if encoding not in {"7bit", "base64", "quoted-printable"}:
        raise IncompleteContent("Email transfer encoding cannot be safely redacted")
    payload = message.get_payload(decode=True)
    if payload is None or message.defects:
        raise IncompleteContent("Email body could not be decoded")
    if encoding == "base64":
        try:
            compact = raw_body.translate(None, b" \t\r\n")
            if base64.b64decode(compact, validate=True) != payload:
                raise IncompleteContent("Email base64 body could not be verified")
        except binascii.Error as error:
            raise IncompleteContent("Email base64 body is invalid") from error
    elif encoding == "quoted-printable" and re.search(rb"=(?![0-9A-Fa-f]{2}|\r?\n)", raw_body):
        raise IncompleteContent("Email quoted-printable body is invalid")
    try:
        text = payload.decode(message.get_content_charset() or "ascii", errors="strict")
        counts = [0] * len(patterns)
        redacted = _replace(text, patterns, counts)
        encoded = redacted.encode(message.get_content_charset() or "ascii", errors="strict")
    except (UnicodeError, LookupError) as error:
        raise IncompleteContent("Email body character encoding is unsupported") from error
    if any(count == 0 for count in counts) or any(pattern.search(redacted) for pattern in patterns):
        raise IncompleteContent("A name identified for redaction could not be removed exactly")
    if encoding == "7bit":
        if any(byte > 127 or byte == 0 for byte in encoded):
            raise IncompleteContent("Invalid 7-bit email body")
        body = encoded
    elif encoding == "base64":
        body = base64.encodebytes(encoded).replace(b"\n", b"\r\n")
    else:
        body = quopri.encodestring(encoded, quotetabs=True)
    result = headers + separator + body
    if len(result) > MAX_BYTES:
        raise IncompleteContent("Redacted email exceeds the size limit")
    verified = BytesParser(policy=policy.default).parsebytes(result)
    verified_payload = verified.get_payload(decode=True)
    if verified.defects or verified_payload != encoded:
        raise IncompleteContent("Redacted email body could not be verified")
    extracted = extract_bytes("email.eml", result, max_depth)
    if any(pattern.search(extracted) for pattern in patterns):
        raise IncompleteContent("A name remains in the redacted email")
    return result
