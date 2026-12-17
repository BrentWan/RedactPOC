"""Extract supported POC files. Unsupported or incomplete content is held."""
import io
import os
import posixpath
import re
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path
from dataclasses import dataclass
from urllib.parse import unquote
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries


MAX_BYTES = 5 * 1024 * 1024
MAX_TEXT = 100_000
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
HYPERLINK_RELATIONSHIPS = {
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
    "http://purl.oclc.org/ooxml/officeDocument/relationships/hyperlink",
}
SIMPLE_COUNT_FORMULA = re.compile(
    r'^=(COUNTA|COUNTIF)\((?:(?:\'((?:[^\']|\'\')+)\')|([A-Za-z0-9_]+))!'
    r'(\$?[A-Za-z]{1,3}\$?[1-9][0-9]*:\$?[A-Za-z]{1,3}\$?[1-9][0-9]*)'
    r'(?:,"([A-Za-z0-9 ]+)")?\)$', re.IGNORECASE)


class IncompleteContent(Exception):
    pass


@dataclass
class FormulaReport:
    workbooks: int = 0
    formulas_present: bool = False
    inspection_incomplete: bool = False
    external_links_present: bool = False

    @property
    def presence(self):
        return True if self.formulas_present else None if self.inspection_incomplete else False


def _check_size(data):
    if len(data) > MAX_BYTES:
        raise IncompleteContent("File or attachment exceeds the POC size limit "
                                f"({len(data)} bytes; maximum {MAX_BYTES})")


def _check_zip(data):
    _check_size(data)
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            expanded = sum(item.file_size for item in archive.infolist())
            if expanded > MAX_BYTES * 4:
                raise IncompleteContent("Expanded document exceeds the POC size limit "
                                        f"({expanded} bytes; maximum {MAX_BYTES * 4})")
            return set(archive.namelist())
    except BadZipFile as error:
        raise IncompleteContent("Invalid document format") from error


def _external_hyperlink_target(node):
    if node.get("TargetMode", "").casefold() != "external":
        return None
    if node.get("Type") not in HYPERLINK_RELATIONSHIPS:
        raise IncompleteContent("External document relationship requires review")
    target = node.get("Target")
    if not isinstance(target, str) or not target:
        raise IncompleteContent("External hyperlink target is missing")
    decoded = target
    for _ in range(32):
        value = unquote(decoded)
        if value == decoded:
            return decoded
        decoded = value
    raise IncompleteContent("Hyperlink target is excessively encoded")


def _relationship_text(data):
    root = ElementTree.fromstring(data)
    text = []
    for node in root.iter():
        decoded = _external_hyperlink_target(node)
        if decoded is not None:
            target = node.get("Target")
            text.append(target)
            if decoded != target:
                text.append(decoded)
            if "+" in decoded:
                text.append(decoded.replace("+", " "))
    return text


def _word(data):
    from word_shapes import validate_word_drawings, word_shape_cache_text, word_shape_metadata, word_text_blocks

    names = _check_zip(data)
    if any(n.startswith(("word/media/", "word/embeddings/", "word/activeX/")) for n in names):
        raise IncompleteContent("Word images or embedded objects are not supported")
    text = []
    with ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) != len(names):
            raise IncompleteContent("Word contains duplicate package components")
        cache_budget = [sum(info.file_size for info in archive.infolist())]
        for name in sorted(names):
            if name.endswith(".rels"):
                text.extend(_relationship_text(archive.read(name)))
            if name.startswith("word/") and name.endswith(".xml") and (
                name == "word/document.xml"
                or name.startswith(("word/header", "word/footer", "word/footnotes",
                                    "word/endnotes", "word/comments"))
            ):
                root = ElementTree.fromstring(archive.read(name))
                if any(node.tag in {WORD_NS + "object", WORD_NS + "altChunk"}
                       for node in root.iter()):
                    raise IncompleteContent("Word drawing or embedded content requires review")
                validate_word_drawings(root)
                text.extend(word_shape_cache_text(archive, root, cache_budget))
                text.extend("".join(node.text or "" for node in block) for block in word_text_blocks(root))
                text.extend(word_shape_metadata(root))
    if not text:
        raise IncompleteContent("No readable Word content")
    return "\n".join(text)


def _count_formula(workbook, cell):
    if not isinstance(cell.value, str):
        raise IncompleteContent("Workbook formula results cannot yet be verified")
    match = SIMPLE_COUNT_FORMULA.fullmatch(cell.value)
    if not match:
        raise IncompleteContent("Workbook formula results cannot yet be verified")
    function, quoted, plain, area, criterion = match.groups()
    function = function.upper()
    if (function == "COUNTA") != (criterion is None):
        raise IncompleteContent("Workbook formula results cannot yet be verified")
    name = quoted.replace("''", "'") if quoted else plain
    if name not in workbook.sheetnames:
        raise IncompleteContent("Workbook formula refers to a missing worksheet")
    try:
        left, top, right, bottom = range_boundaries(area.replace("$", ""))
    except ValueError as error:
        raise IncompleteContent("Workbook formula range is invalid") from error
    if (left > right or top > bottom or right > 16384 or bottom > 1048576
            or (right - left + 1) * (bottom - top + 1) > 10000):
        raise IncompleteContent("Workbook formula range is invalid or too large")
    values = []
    for row in workbook[name].iter_rows(min_row=top, max_row=bottom, min_col=left, max_col=right):
        for referenced in row:
            if referenced.data_type in {"f", "e"}:
                raise IncompleteContent("Workbook formula depends on another formula or error")
            value = referenced.value
            if value == "" or (value is None and referenced.data_type in {"s", "inlineStr"}):
                raise IncompleteContent("Workbook formula depends on an ambiguous empty value")
            values.append(value)
    if function == "COUNTA":
        return sum(value is not None for value in values)
    if any(isinstance(value, str) and not value.isascii() for value in values):
        raise IncompleteContent("Workbook COUNTIF text comparison cannot be verified")
    return sum(isinstance(value, str) and value.lower() == criterion.lower() for value in values)


def excel_ignores_formulas(settings):
    excel = settings.get("excel", {})
    if not isinstance(excel, dict) or type(excel.get("ignore_formulas", False)) is not bool:
        raise ValueError("Excel ignore_formulas must be a boolean")
    return excel.get("ignore_formulas", False)


def excel_ignores_external_links(settings):
    excel = settings.get("excel", {})
    if not isinstance(excel, dict) or type(excel.get("ignore_external_links", False)) is not bool:
        raise ValueError("Excel ignore_external_links must be a boolean")
    return excel.get("ignore_external_links", False)


def _other_excel_formulas(data, names):
    namespace = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    tags = {namespace + name for name in
            ("formula", "formula1", "formula2", "calculatedColumnFormula", "totalsRowFormula")}
    formulas = []
    incomplete = any(name.startswith(("xl/pivot", "xl/slicer", "xl/charts/",
                                      "xl/queryTables/", "xl/connections"))
                     for name in names)
    with ZipFile(io.BytesIO(data)) as archive:
        for name in sorted(names):
            if not name.endswith(".xml") or not (
                    name == "xl/workbook.xml" or name.startswith(("xl/worksheets/", "xl/tables/"))):
                continue
            try:
                root = ElementTree.fromstring(archive.read(name))
            except ElementTree.ParseError as error:
                raise IncompleteContent("Workbook formula metadata could not be inspected") from error
            for node in root.iter():
                if node.tag.rsplit("}", 1)[-1] == "extLst":
                    incomplete = True
                if node.tag in tags:
                    formulas.append(f"Other workbook formula ({name}): {node.text or '[unavailable]'}")
    return formulas, incomplete


def _excel_images(data, names, *, comment_vml=()):
    from word_image_assessment import _assessable_image

    media = sorted(name for name in names if name.startswith("xl/media/") and not name.endswith("/"))
    if len(media) > 20:
        raise IncompleteContent("Workbook has too many images for assessment")
    text = []
    with ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) != len(names):
            raise IncompleteContent("Workbook contains duplicate package components")
        images = [_assessable_image(archive.read(name)) for name in media]
        drawing_ns = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
        art_ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
        rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
        for name in sorted(names):
            if not name.startswith("xl/drawings/") or name.endswith(("/", ".rels")):
                continue
            if name in comment_vml:
                continue
            if not name.endswith(".xml"):
                raise IncompleteContent("Workbook drawing format requires review")
            root = ElementTree.fromstring(archive.read(name))
            if root.tag != drawing_ns + "wsDr":
                raise IncompleteContent("Workbook contains unsupported drawing content")
            rel_path = posixpath.join(posixpath.dirname(name), "_rels",
                                     posixpath.basename(name) + ".rels")
            relations = {}
            if rel_path in names:
                for relation in ElementTree.fromstring(archive.read(rel_path)):
                    key = relation.get("Id")
                    if not key or key in relations:
                        raise IncompleteContent("Workbook image relationships are ambiguous")
                    relations[key] = relation
            allowed = {
                drawing_ns + tag for tag in (
                    "wsDr", "oneCellAnchor", "twoCellAnchor", "absoluteAnchor", "from", "to",
                    "col", "colOff", "row", "rowOff", "pos", "ext", "pic", "nvPicPr",
                    "cNvPr", "cNvPicPr", "blipFill", "spPr", "clientData")}
            allowed.update(art_ns + tag for tag in (
                "picLocks", "blip", "srcRect", "stretch", "fillRect", "xfrm", "off", "ext",
                "prstGeom", "avLst", "alphaModFix", "extLst", "ln", "noFill", "solidFill",
                "srgbClr", "schemeClr", "prstDash", "round", "effectLst"))
            allowed.update({
                "{http://schemas.microsoft.com/office/drawing/2010/main}useLocalDpi",
                "{http://schemas.microsoft.com/office/drawing/2014/main}creationId",
                "{http://schemas.microsoft.com/office/drawing/2017/decorative}decorative",
            })
            for node in root.iter():
                if node.tag not in allowed:
                    raise IncompleteContent("Workbook contains unsupported drawing content")
                if node.tag == drawing_ns + "pic" and not list(node.iter(art_ns + "blip")):
                    raise IncompleteContent("Workbook image relationship is missing")
                if node.tag == art_ns + "blip":
                    relation = relations.get(node.get(rel_ns + "embed"))
                    if (node.get(rel_ns + "link") or relation is None
                            or relation.get("TargetMode", "").casefold() == "external"
                            or not relation.get("Type", "").endswith("/image")):
                        raise IncompleteContent("Workbook image relationship is unsupported")
                    target = unquote(relation.get("Target", ""))
                    resolved = posixpath.normpath(
                        target.lstrip("/") if target.startswith("/")
                        else posixpath.join(posixpath.dirname(name), target))
                    if resolved not in media:
                        raise IncompleteContent("Workbook image content is unavailable")
                if node.tag == drawing_ns + "cNvPr":
                    text.extend(node.get(key) for key in ("name", "title", "descr") if node.get(key))
    return text, images


def _excel_content(data, *, allow_unverified_formulas, ignore_formulas=False,
                   inspect_formulas=False, formula_report=None, assessment_images=None,
                   allow_external_links=False):
    names = _check_zip(data)
    has_external_links = any(name.startswith("xl/externalLinks/") for name in names)
    external_text, comment_vml, external_rels = [], (), ()
    if has_external_links and allow_external_links:
        from excel_link_assessment import inspect_external_workbook
        external_text, comment_vml, external_rels = inspect_external_workbook(data)
        if formula_report is not None:
            formula_report.external_links_present = True
        inspect_formulas = True
    unsupported = ("xl/embeddings/", "xl/activeX/")
    if not allow_external_links:
        unsupported += ("xl/externalLinks/",)
    if assessment_images is None:
        unsupported += ("xl/media/", "xl/drawings/")
    if any(name.startswith(unsupported) for name in names):
        raise IncompleteContent("Workbook has unsupported embedded or external content")
    image_text = []
    if assessment_images is not None:
        try:
            image_text, images = _excel_images(data, names, comment_vml=comment_vml)
        except BadZipFile as error:
            raise IncompleteContent("Workbook contains a damaged image or drawing component") from error
        assessment_images.extend(images)
        if len(assessment_images) > 20:
            raise IncompleteContent("Document has too many images for assessment")
    with ZipFile(io.BytesIO(data)) as archive:
        hyperlink_text = [value for name in sorted(names) if name.endswith(".rels")
                          and name not in external_rels
                          for value in _relationship_text(archive.read(name))]
    workbook = load_workbook(io.BytesIO(data), data_only=False)
    cached_workbook = None
    try:
        if workbook.defined_names and not has_external_links:
            raise IncompleteContent("Workbook defined names require review")
        if inspect_formulas:
            cached_workbook = load_workbook(io.BytesIO(data), data_only=True)
        if formula_report is not None:
            formula_report.workbooks += 1
        other_formulas, incomplete = (_other_excel_formulas(data, names)
                                      if inspect_formulas or formula_report is not None else ([], False))
        if formula_report is not None and incomplete:
            formula_report.inspection_incomplete = True
        text = hyperlink_text + image_text + external_text + (
            list(other_formulas) if inspect_formulas else [])
        if has_external_links:
            text.append("Formula entries list the cell, expression and saved result; results may be stale or missing.")
        unverified_formulas = bool(other_formulas)
        if unverified_formulas and formula_report is not None:
            formula_report.formulas_present = True
        if unverified_formulas and not allow_unverified_formulas:
            raise IncompleteContent("Workbook formula metadata cannot yet be verified")
        for sheet in workbook:
            text.append(sheet.title)
            for row in sheet:
                for cell in row:
                    if cell.data_type == "f":
                        if formula_report is not None:
                            formula_report.formulas_present = True
                        if inspect_formulas:
                            cached = cached_workbook[sheet.title][cell.coordinate].value
                            expression = (cell.value if isinstance(cell.value, str)
                                          else getattr(cell.value, "text", None))
                            saved = cached if cached is not None else "[unavailable]"
                            if has_external_links:
                                text.append(f"{cell.coordinate}: {expression or '[unavailable]'} => {saved}")
                            else:
                                text.append(
                                    f"Formula cell {cell.coordinate}: {expression or '[unavailable]'}\n"
                                    f"Saved result (may be stale): {saved}")
                        if ignore_formulas:
                            unverified_formulas = True
                        else:
                            try:
                                value = _count_formula(workbook, cell)
                            except IncompleteContent:
                                if not allow_unverified_formulas:
                                    raise
                                unverified_formulas = True
                            else:
                                text.append(f"{cell.value} = {value}")
                    elif cell.value is not None:
                        text.append(str(cell.value))
                    if cell.comment:
                        text.append(cell.comment.text)
            for part in (sheet.oddHeader, sheet.oddFooter, sheet.evenHeader,
                         sheet.evenFooter, sheet.firstHeader, sheet.firstFooter):
                text.append(str(part))
        return "\n".join(text), unverified_formulas
    finally:
        if cached_workbook is not None:
            cached_workbook.close()
        workbook.close()


def _excel(data):
    text, _ = _excel_content(data, allow_unverified_formulas=False)
    return text


class _EmailHTML(HTMLParser):
    BLOCKS = {"address", "article", "blockquote", "br", "div", "h1", "h2", "h3",
              "h4", "h5", "h6", "hr", "li", "p", "section", "table", "td", "th", "tr"}
    UNSUPPORTED = {"audio", "canvas", "embed", "iframe", "img", "object", "picture",
                   "script", "source", "svg", "video"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.content = []
        self.attributes = []

    def handle_starttag(self, tag, attrs):
        if tag in self.UNSUPPORTED:
            raise IncompleteContent(f"HTML email contains unsupported {tag} content")
        if tag == "link":
            raise IncompleteContent("HTML email has an external resource")
        for key, value in attrs:
            if key.startswith("on"):
                raise IncompleteContent("HTML email has active content")
            if value:
                if key == "style" and re.search(r"url\s*\(|@import", value, re.IGNORECASE):
                    raise IncompleteContent("HTML email style references an external resource")
                self.attributes.append(value)
        if tag in self.BLOCKS:
            self.content.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCKS:
            self.content.append("\n")

    def handle_data(self, data):
        if re.search(r"url\s*\(|@import", data, re.IGNORECASE):
            raise IncompleteContent("HTML email may reference an external resource")
        self.content.append(data)

    def handle_comment(self, data):
        self.attributes.append(data)


def _html_email(value):
    parser = _EmailHTML()
    try:
        parser.feed(value)
        parser.close()
    except ValueError as error:
        raise IncompleteContent("HTML email could not be parsed") from error
    return "\n".join(("".join(parser.content), "\n".join(parser.attributes), value))


def _eml(message, depth, max_depth, *, formula_report=None, inspect_formulas=False,
         ignore_excel_formulas=False, assessment_images=None):
    text = [f"{key}: {value}" for key, value in message.items()]
    if message.defects:
        raise IncompleteContent("Email has malformed MIME content")
    for part in message.iter_parts() if message.is_multipart() else (message,):
        if part is not message:
            text.extend(f"{key}: {value}" for key, value in part.items())
        content_type = part.get_content_type()
        if content_type == "message/rfc822":
            if depth >= max_depth:
                raise IncompleteContent("Embedded email exceeds the depth limit")
            children = part.get_payload()
            if not isinstance(children, list) or not children:
                raise IncompleteContent("Embedded email cannot be read")
            for child in children:
                text.append(_eml(child, depth + 1, max_depth, formula_report=formula_report,
                                 inspect_formulas=inspect_formulas, ignore_excel_formulas=ignore_excel_formulas,
                                 assessment_images=assessment_images))
        elif part.is_multipart():
            text.append(_eml(part, depth, max_depth, formula_report=formula_report,
                             inspect_formulas=inspect_formulas, ignore_excel_formulas=ignore_excel_formulas,
                             assessment_images=assessment_images))
        elif part.get_content_disposition() == "attachment" or part.get_filename():
            payload = part.get_payload(decode=True)
            if payload is None or not part.get_filename():
                raise IncompleteContent("Unnamed or unreadable attachment")
            text.append(_extract_bytes(part.get_filename(), payload, depth, max_depth,
                                       formula_report=formula_report, inspect_formulas=inspect_formulas,
                                       ignore_excel_formulas=ignore_excel_formulas,
                                       assessment_images=assessment_images))
        elif content_type in {"text/plain", "text/html"}:
            try:
                body = part.get_content(errors="strict")
            except (UnicodeError, LookupError) as error:
                raise IncompleteContent("Email body encoding is unsupported") from error
            if part.defects:
                raise IncompleteContent("Email body has malformed MIME content")
            text.append(_html_email(body) if content_type == "text/html" else body)
        else:
            raise IncompleteContent(f"Unsupported email content type: {content_type}")
    return "\n".join(text)


def _msg(message, depth, max_depth, *, formula_report=None, inspect_formulas=False,
         ignore_excel_formulas=False, assessment_images=None):
    import extract_msg

    text = [str(value or "") for value in (message.subject, message.sender,
                                            message.to, message.cc, message.bcc, message.body)]
    if message.htmlBody:
        raw = message.htmlBody
        if not isinstance(raw, bytes):
            raise IncompleteContent("MSG HTML body has an unsupported representation")
        declared = re.search(rb"charset\s*=\s*['\"]?\s*([a-zA-Z0-9._-]+)", raw, re.IGNORECASE)
        charset = (declared.group(1).decode("ascii") if declared else
                   "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        try:
            text.append(_html_email(raw.decode(charset, errors="strict")))
        except (UnicodeError, LookupError) as error:
            raise IncompleteContent("MSG HTML body encoding is unsupported") from error
    for attachment in message.attachments:
        payload = attachment.data
        name = attachment.longFilename or attachment.shortFilename
        if name:
            text.append(f"Attachment filename: {name}")
        if isinstance(payload, extract_msg.Message):
            if depth >= max_depth:
                raise IncompleteContent("Embedded email exceeds the depth limit")
            text.append(_msg(payload, depth + 1, max_depth, formula_report=formula_report,
                             inspect_formulas=inspect_formulas, ignore_excel_formulas=ignore_excel_formulas,
                             assessment_images=assessment_images))
        elif isinstance(payload, bytes):
            if not name:
                raise IncompleteContent("Unnamed MSG attachment")
            text.append(_extract_bytes(name, payload, depth, max_depth,
                                       formula_report=formula_report, inspect_formulas=inspect_formulas,
                                       ignore_excel_formulas=ignore_excel_formulas,
                                       assessment_images=assessment_images))
        else:
            raise IncompleteContent("Unsupported MSG attachment")
    return "\n".join(text)


def _extract_bytes(name, data, depth, max_depth, *, formula_report=None, inspect_formulas=False,
                   ignore_excel_formulas=False, assessment_images=None):
    _check_size(data)
    ext = Path(name).suffix.lower()
    if ext == ".txt":
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise IncompleteContent("Text encoding is not supported") from error
    if ext == ".docx":
        if assessment_images is not None:
            from word_image_assessment import extract_word_for_assessment
            text, images = extract_word_for_assessment(data)
            assessment_images.extend(images)
            if len(assessment_images) > 20:
                raise IncompleteContent("Document has too many images for assessment")
            return text
        return _word(data)
    if ext == ".pptx":
        from powerpoint_document import extract_powerpoint
        return extract_powerpoint(data, assessment_images=assessment_images)
    if ext == ".xlsx":
        if inspect_formulas or ignore_excel_formulas:
            text, _ = _excel_content(data, allow_unverified_formulas=True, ignore_formulas=True,
                                     inspect_formulas=inspect_formulas, formula_report=formula_report,
                                     assessment_images=assessment_images)
            return text
        if formula_report is not None or assessment_images is not None:
            text, _ = _excel_content(data, allow_unverified_formulas=False,
                                     formula_report=formula_report, assessment_images=assessment_images)
            return text
        return _excel(data)
    if ext == ".eml":
        if depth >= max_depth:
            raise IncompleteContent("Embedded email exceeds the depth limit")
        return _eml(BytesParser(policy=policy.default).parsebytes(data), depth + 1, max_depth,
                    formula_report=formula_report, inspect_formulas=inspect_formulas,
                    ignore_excel_formulas=ignore_excel_formulas, assessment_images=assessment_images)
    if ext == ".msg":
        if depth >= max_depth:
            raise IncompleteContent("Embedded email exceeds the depth limit")
        import extract_msg
        try:
            message = extract_msg.Message(io.BytesIO(data))
        except (extract_msg.exceptions.InvalidFileFormatError, OSError, ValueError) as error:
            raise IncompleteContent("MSG attachment could not be opened") from error
        try:
            return _msg(message, depth + 1, max_depth, formula_report=formula_report,
                        inspect_formulas=inspect_formulas, ignore_excel_formulas=ignore_excel_formulas,
                        assessment_images=assessment_images)
        finally:
            message.close()
    raise IncompleteContent(f"Unsupported attachment type: {ext or '(none)'}")


def _validated_text(text):
    if len(text) > MAX_TEXT:
        raise IncompleteContent("Extracted text exceeds the POC limit "
                                f"({len(text)} characters; maximum {MAX_TEXT})")
    if not text.strip():
        raise IncompleteContent("No readable content")
    return text


def extract_bytes(name: str, data: bytes, max_depth: int = 5, *, formula_report=None,
                  inspect_formulas=False, ignore_excel_formulas=False, assessment_images=None):
    _check_size(data)
    if Path(name).suffix.lower() == ".eml":
        text = _eml(BytesParser(policy=policy.default).parsebytes(data), 0, max_depth,
                    formula_report=formula_report, inspect_formulas=inspect_formulas,
                    ignore_excel_formulas=ignore_excel_formulas, assessment_images=assessment_images)
    else:
        text = _extract_bytes(name, data, 0, max_depth, formula_report=formula_report,
                              inspect_formulas=inspect_formulas, ignore_excel_formulas=ignore_excel_formulas,
                              assessment_images=assessment_images)
    return _validated_text(text)


def extract_document_for_assessment(name: str, data: bytes, max_depth: int = 5, *,
                                    ignore_formulas=False, formula_report=None,
                                    inspect_formulas=False, assessment_images=None,
                                    allow_external_links=False):
    if Path(name).suffix.lower() != ".xlsx":
        return extract_bytes(name, data, max_depth, formula_report=formula_report,
                             inspect_formulas=inspect_formulas, assessment_images=assessment_images), False
    _check_size(data)
    text, unverified_formulas = _excel_content(
        data, allow_unverified_formulas=True, ignore_formulas=ignore_formulas,
        inspect_formulas=inspect_formulas, formula_report=formula_report,
        assessment_images=assessment_images, allow_external_links=allow_external_links)
    return _validated_text(text), unverified_formulas


def extract(path: Path, max_depth: int = 5):
    if path.is_symlink() or os.path.isjunction(path):
        raise IncompleteContent("Links and junctions are not supported")
    if path.stat().st_size > MAX_BYTES:
        raise IncompleteContent("File exceeds the POC size limit")
    if path.suffix.lower() == ".msg":
        import extract_msg
        message = extract_msg.Message(str(path))
        try:
            text = _msg(message, 0, max_depth)
        finally:
            message.close()
    else:
        return extract_bytes(path.name, path.read_bytes(), max_depth)
    if len(text) > MAX_TEXT:
        raise IncompleteContent("Extracted text exceeds the POC limit")
    if not text.strip():
        raise IncompleteContent("No readable content")
    return text
