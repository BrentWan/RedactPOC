"""Conservative name redaction for supported development POC working copies."""
import io
import re
from urllib.parse import unquote
from zipfile import ZipFile

from lxml import etree

from extract_content import (IncompleteContent, _check_zip, _external_hyperlink_target,
                             extract_bytes, extract_document_for_assessment)
from rules_engine import _norm
from word_shapes import GFXDATA, validate_word_drawings, word_shape_cache_text, word_text_blocks


WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
EXCEL_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SPACE = "{http://www.w3.org/XML/1998/namespace}space"
MARKER = "[REDACTED]"
TRASH_PART = re.compile(r"\[trash\]/[0-9a-fA-F]{4}\.dat\Z")
PRINTER_PART = re.compile(r"xl/printerSettings/printerSettings[0-9]+\.bin\Z")
WORKSHEET_RELS = re.compile(r"xl/worksheets/_rels/(sheet[0-9]+\.xml)\.rels\Z")
PRINTER_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.printerSettings"
PRINTER_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/printerSettings"
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _mentions_trash(value):
    for _ in range(32):
        if "[trash]" in value.casefold():
            return True
        decoded = unquote(value)
        if decoded == value:
            return False
        value = decoded
    raise IncompleteContent("Word contains an excessively encoded reference")


def _patterns(names, *, longest_first=False):
    patterns = []
    order = (lambda name: (-len(_norm(name)), _norm(name))) if longest_first else None
    for name in sorted(set(names), key=order):
        value = _norm(name)
        if not value:
            raise IncompleteContent("A redaction name is empty")
        words = [re.escape(word).replace("'", "['\u2018\u2019]") for word in value.split()]
        patterns.append(re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", re.IGNORECASE))
    if not patterns:
        raise IncompleteContent("No redaction names were supplied")
    return patterns


def _replace(text, patterns, counts):
    for index, pattern in enumerate(patterns):
        text, number = pattern.subn(MARKER, text)
        counts[index] += number
    return text


def _redact_external_hyperlink(node, patterns, counts):
    target = _external_hyperlink_target(node)
    if target is not None:
        target = target.replace("+", " ")
    if target is not None and any(pattern.search(target) for pattern in patterns):
        _replace(target, patterns, counts)
        node.set("Target", "#redacted")


def _paragraph(nodes, patterns, counts):
    for index, pattern in enumerate(patterns):
        text = "".join(node.text or "" for node in nodes)
        for match in reversed(list(pattern.finditer(text))):
            offsets = []
            offset = 0
            for node in nodes:
                length = len(node.text or "")
                offsets.append((offset, offset + length))
                offset += length
            start = next(i for i, (_, end) in enumerate(offsets) if end > match.start())
            end = next(i for i, (_, end_offset) in enumerate(offsets) if end_offset >= match.end())
            start_text = nodes[start].text or ""
            end_text = nodes[end].text or ""
            before = start_text[:match.start() - offsets[start][0]]
            after = end_text[match.end() - offsets[end][0]:]
            nodes[start].text = before + MARKER + (after if start == end else "")
            nodes[start].set(SPACE, "preserve")
            for node in nodes[start + 1:end]:
                node.text = ""
            if end != start:
                nodes[end].text = after
                nodes[end].set(SPACE, "preserve")
            counts[index] += 1


def _word(data, patterns, counts, *, allow_images=False):
    if allow_images:
        from word_image_assessment import extract_word_for_assessment
        extract_word_for_assessment(data)
    else:
        extract_bytes("document.docx", data)
    names = _check_zip(data)
    if (any(n.startswith(("word/embeddings/", "word/activeX/")) for n in names)
            or (not allow_images and any(n.startswith("word/media/") for n in names))):
        raise IncompleteContent("Word images or embedded objects cannot be redacted safely")
    if any(n.startswith("_xmlsignatures/") for n in names):
        raise IncompleteContent("Signed Word documents require review")
    thumbnails = {n for n in names if n.casefold().startswith("docprops/thumbnail.")}
    output = io.BytesIO()
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with ZipFile(io.BytesIO(data)) as source, ZipFile(output, "w") as target:
        entries = source.infolist()
        if len(entries) != len({info.filename for info in entries}):
            raise IncompleteContent("Word contains duplicate package components")
        trash = {info.filename for info in entries if TRASH_PART.fullmatch(info.filename)}
        cache_budget = [sum(info.file_size for info in entries)]
        for info in source.infolist():
            if info.filename in trash or (info.is_dir() and info.filename == "[trash]/"):
                continue
            if trash and _mentions_trash(info.filename):
                raise IncompleteContent("Word references a discarded trash component")
            if info.is_dir():
                target.writestr(info, b"")
                continue
            if info.filename in thumbnails:
                continue
            if allow_images and info.filename.startswith("word/media/"):
                target.writestr(info, source.read(info))
                continue
            if any(pattern.search(info.filename) for pattern in patterns):
                raise IncompleteContent("A name appears in an internal document filename")
            if not (info.filename.endswith(".xml") or info.filename.endswith(".rels")):
                raise IncompleteContent("Word contains a non-XML component requiring review")
            raw = source.read(info)
            try:
                root = etree.fromstring(raw, parser)
            except etree.XMLSyntaxError as error:
                raise IncompleteContent("Word contains invalid XML") from error
            if root.getroottree().docinfo.doctype:
                raise IncompleteContent("Word XML document type declarations are unsupported")
            validate_word_drawings(root, allow_images=allow_images)
            for value in word_shape_cache_text(source, root, cache_budget):
                _replace(value, patterns, counts)
            for node in root.iter():
                node.attrib.pop(GFXDATA, None)
                if trash and any(_mentions_trash(value) for value in
                                 [node.text or "", node.tail or "", *node.attrib.values()]):
                    raise IncompleteContent("Word references a discarded trash component")
                if node.tag in {
                                f"{{{WORD_NS}}}object", f"{{{WORD_NS}}}altChunk",
                                f"{{{WORD_NS}}}instrText", f"{{{WORD_NS}}}fldSimple"}:
                    kind = etree.QName(node).localname
                    raise IncompleteContent("Word embedded content or fields require review "
                                            f"(element: {kind}; package part: {info.filename}); "
                                            "this content cannot be safely rewritten by the redactor")
                _redact_external_hyperlink(node, patterns, counts)
            for node in list(root):
                if (node.get("Type", "").endswith("/thumbnail")
                        or node.get("PartName", "").lstrip("/") in thumbnails):
                    root.remove(node)
            for nodes in word_text_blocks(root):
                _paragraph(nodes, patterns, counts)
            text_parts = list(root.itertext())
            if any(pattern.search(text) for pattern in patterns
                   for text in text_parts + ["".join(text_parts)]):
                raise IncompleteContent("A name remains in an unsupported Word component")
            if any(pattern.search(str(value)) for node in root.iter()
                   for value in node.attrib.values() for pattern in patterns):
                raise IncompleteContent("A name appears in Word metadata or attributes")
            rewritten = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
            target.writestr(info, rewritten)
    return output.getvalue()


def _remove_excel_printer_settings(data, names):
    parts = {name for name in names if PRINTER_PART.fullmatch(name)}
    if not parts:
        return data
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with ZipFile(io.BytesIO(data)) as source:
        entries = source.infolist()
        if len(entries) != len({entry.filename for entry in entries}):
            raise IncompleteContent("Workbook contains duplicate package components")
        trees = {}
        for info in entries:
            if info.is_dir() or not (info.filename.endswith(".xml") or info.filename.endswith(".rels")):
                continue
            try:
                root = etree.fromstring(source.read(info), parser)
            except etree.XMLSyntaxError as error:
                raise IncompleteContent("Workbook contains invalid XML") from error
            if root.getroottree().docinfo.doctype:
                raise IncompleteContent("Workbook XML document type declarations are unsupported")
            trees[info.filename] = root
        content_types = trees.get("[Content_Types].xml")
        if content_types is None:
            raise IncompleteContent("Workbook content types are missing")
        defaults = [node for node in content_types if isinstance(node.tag, str)
                    and etree.QName(node).localname == "Default"
                    and node.get("Extension", "").casefold() == "bin"]
        if len(defaults) > 1:
            raise IncompleteContent("Workbook printer content types are ambiguous")
        default = defaults[0] if defaults else None
        declared = set(parts) if default is not None and default.get("ContentType") == PRINTER_TYPE else set()
        overrides = set()
        for node in list(content_types):
            part = node.get("PartName", "").lstrip("/")
            if part in parts:
                if (not isinstance(node.tag, str) or etree.QName(node).localname != "Override"
                        or node.get("ContentType") != PRINTER_TYPE or part in overrides):
                    raise IncompleteContent("Workbook printer content type is unsupported")
                overrides.add(part)
                declared.add(part)
                content_types.remove(node)
        if declared != parts:
            raise IncompleteContent("Workbook printer content types are missing or unsupported")
        if default is not None and default.get("ContentType") == PRINTER_TYPE:
            content_types.remove(default)

        references = {}
        for path, root in trees.items():
            match = WORKSHEET_RELS.fullmatch(path)
            if not match:
                continue
            ids = [node.get("Id") for node in root]
            if any(not value for value in ids) or len(ids) != len(set(ids)):
                raise IncompleteContent("Workbook worksheet relationships are ambiguous")
            sheet = "xl/worksheets/" + match.group(1)
            for node in list(root):
                if node.get("Type") != PRINTER_REL:
                    continue
                target = node.get("Target", "")
                part = "xl/printerSettings/" + target.removeprefix("../printerSettings/")
                if (set(node.attrib) != {"Id", "Type", "Target"}
                        or not target.startswith("../printerSettings/") or part not in parts):
                    raise IncompleteContent("Workbook printer relationship is unsupported")
                references[(sheet, node.get("Id"))] = part
                root.remove(node)
        if (set(references.values()) != parts or len(references) != len(parts)
                or len({sheet for sheet, _ in references}) != len(references)):
            raise IncompleteContent("Workbook printer settings have missing or unsupported references")
        for sheet, rel_id in references:
            root = trees.get(sheet)
            if root is None:
                raise IncompleteContent("Workbook printer worksheet is missing")
            uses = [(node, key) for node in root.iter() for key, value in node.attrib.items()
                    if value == rel_id]
            if (len(uses) != 1 or uses[0][0].tag != f"{{{EXCEL_NS}}}pageSetup"
                    or uses[0][1] != REL_ID):
                raise IncompleteContent("Workbook printer relationship is used unexpectedly")
            del uses[0][0].attrib[REL_ID]

        for root in trees.values():
            for node in root.iter():
                for value in (node.text or "", node.tail or "", *node.attrib.values()):
                    for _ in range(32):
                        if "printersettings" in value.casefold():
                            raise IncompleteContent("Workbook has an unsupported printer settings reference")
                        decoded = unquote(value)
                        if decoded == value:
                            break
                        value = decoded
                    else:
                        raise IncompleteContent("Workbook contains an excessively encoded reference")
        output = io.BytesIO()
        with ZipFile(output, "w") as target:
            for info in entries:
                if info.filename in parts:
                    continue
                content = (etree.tostring(trees[info.filename], encoding="UTF-8", xml_declaration=True)
                           if info.filename in trees else source.read(info))
                target.writestr(info, content)
    return output.getvalue()


def _excel(data, patterns, counts, *, ignore_formulas=False, allow_images=False):
    if ignore_formulas or allow_images:
        extract_document_for_assessment(
            "workbook.xlsx", data, ignore_formulas=ignore_formulas,
            assessment_images=[] if allow_images else None)
    else:
        extract_bytes("workbook.xlsx", data)
    names = _check_zip(data)
    data = _remove_excel_printer_settings(data, names)
    names = _check_zip(data)
    unsupported = ("xl/embeddings/", "xl/externalLinks/",
                   "xl/activeX/", "xl/charts/", "xl/comments", "xl/threadedComments/",
                   "xl/persons/", "xl/ctrlProps/", "xl/pivot", "xl/slicer")
    if not allow_images:
        unsupported += ("xl/media/", "xl/drawings/")
    if any(name.startswith(unsupported) for name in names):
        raise IncompleteContent("Workbook has unsupported content requiring review")
    output = io.BytesIO()
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    text_tag = f"{{{EXCEL_NS}}}t"
    with ZipFile(io.BytesIO(data)) as source, ZipFile(output, "w") as target:
        entries = source.infolist()
        if len(entries) != len({info.filename for info in entries}):
            raise IncompleteContent("Workbook contains duplicate package components")
        trash = {info.filename for info in entries if TRASH_PART.fullmatch(info.filename)}
        for info in entries:
            if info.filename in trash or (info.is_dir() and info.filename == "[trash]/"):
                continue
            if trash and _mentions_trash(info.filename):
                raise IncompleteContent("Workbook references a discarded trash component")
            if info.is_dir():
                target.writestr(info, b"")
                continue
            if any(pattern.search(info.filename) for pattern in patterns):
                raise IncompleteContent("A name appears in an internal workbook filename")
            if allow_images and info.filename.startswith("xl/media/"):
                target.writestr(info, source.read(info))
                continue
            if not (info.filename.endswith(".xml") or info.filename.endswith(".rels")):
                raise IncompleteContent("Workbook contains a non-XML component requiring review")
            try:
                root = etree.fromstring(source.read(info), parser)
            except etree.XMLSyntaxError as error:
                raise IncompleteContent("Workbook contains invalid XML") from error
            if root.getroottree().docinfo.doctype:
                raise IncompleteContent("Workbook XML document type declarations are unsupported")
            ignored = set()
            if ignore_formulas:
                for cell in root.iter(f"{{{EXCEL_NS}}}c"):
                    formula = cell.find(f"{{{EXCEL_NS}}}f")
                    if formula is not None:
                        cached = cell.find(f"{{{EXCEL_NS}}}v")
                        formula_text = formula.text or ""
                        cached_text = cached.text or "" if cached is not None else ""
                        if any(pattern.search(value) for pattern in patterns
                               for value in (formula_text, cached_text)):
                            if not formula_text:
                                raise IncompleteContent(
                                    "A formula requiring name redaction has no readable expression")
                            expression = formula_text if formula_text.startswith("=") else "=" + formula_text
                            expression = _replace(expression, patterns, counts)
                            _replace(cached_text, patterns, counts)
                            for child in list(cell):
                                if child.tag in {f"{{{EXCEL_NS}}}f", f"{{{EXCEL_NS}}}v",
                                                 f"{{{EXCEL_NS}}}is"}:
                                    cell.remove(child)
                            cell.set("t", "inlineStr")
                            inline = etree.Element(f"{{{EXCEL_NS}}}is")
                            text = etree.SubElement(inline, f"{{{EXCEL_NS}}}t")
                            text.text = expression
                            extension = cell.find(f"{{{EXCEL_NS}}}extLst")
                            cell.insert(cell.index(extension) if extension is not None else len(cell), inline)
                            continue
                        for child in cell:
                            if child.tag in {f"{{{EXCEL_NS}}}f", f"{{{EXCEL_NS}}}v"}:
                                ignored.update(child.iter())
            for node in root.iter():
                if node in ignored:
                    continue
                if trash and any(_mentions_trash(value) for value in
                                 [node.text or "", node.tail or "", *node.attrib.values()]):
                    raise IncompleteContent("Workbook references a discarded trash component")
                _redact_external_hyperlink(node, patterns, counts)
                if (not ignore_formulas and node.tag == f"{{{EXCEL_NS}}}c"
                        and node.find(f"{{{EXCEL_NS}}}f") is not None):
                    for cached in node.findall(f"{{{EXCEL_NS}}}v"):
                        node.remove(cached)
            if info.filename == "xl/workbook.xml" and not ignore_formulas:
                calc = root.find(f"{{{EXCEL_NS}}}calcPr")
                if calc is None:
                    calc = etree.Element(f"{{{EXCEL_NS}}}calcPr")
                    extensions = root.find(f"{{{EXCEL_NS}}}extLst")
                    root.insert(root.index(extensions) if extensions is not None else len(root), calc)
                calc.set("calcMode", "auto")
                calc.set("fullCalcOnLoad", "1")
                calc.set("forceFullCalc", "1")
            for container in root.iter():
                if container.tag in {f"{{{EXCEL_NS}}}si", f"{{{EXCEL_NS}}}is"}:
                    _paragraph([node for node in container.iter() if node.tag == text_tag],
                               patterns, counts)
                elif (container.tag == f"{{{EXCEL_NS}}}c" and container.get("t") == "str"
                      and not (ignore_formulas and container.find(f"{{{EXCEL_NS}}}f") is not None)):
                    _paragraph([node for node in container if node.tag == f"{{{EXCEL_NS}}}v"],
                               patterns, counts)
            text_parts = []
            for node in root.iter():
                if node not in ignored and node.text:
                    text_parts.append(node.text)
                if node.tail:
                    text_parts.append(node.tail)
            if any(pattern.search(text) for pattern in patterns
                   for text in text_parts + ["".join(text_parts)]):
                raise IncompleteContent("A name remains in an unsupported workbook component")
            if any(pattern.search(str(value)) for node in root.iter() if node not in ignored
                   for value in node.attrib.values() for pattern in patterns):
                raise IncompleteContent("A name appears in workbook metadata or attributes")
            target.writestr(info, etree.tostring(root, encoding="UTF-8", xml_declaration=True))
    result = output.getvalue()
    if ignore_formulas or allow_images:
        text, _ = extract_document_for_assessment(
            "workbook.xlsx", result, ignore_formulas=ignore_formulas,
            assessment_images=[] if allow_images else None)
    else:
        text = extract_bytes("workbook.xlsx", result)
    if any(pattern.search(text) for pattern in patterns):
        raise IncompleteContent("A name remains in the extracted redacted workbook")
    return result


def redact(name, data, names, *, allow_word_images=False, ignore_excel_formulas=False,
           allow_excel_images=False, allow_powerpoint_images=False):
    patterns = _patterns(names, longest_first=True)
    counts = [0] * len(patterns)
    if name.lower().endswith(".txt"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise IncompleteContent("Text encoding is not supported for redaction") from error
        result = _replace(text, patterns, counts)
        if any(pattern.search(result) for pattern in patterns):
            raise IncompleteContent("A name remains after redaction")
        result = result.encode("utf-8")
    elif name.lower().endswith(".docx"):
        result = _word(data, patterns, counts, allow_images=allow_word_images)
    elif name.lower().endswith(".xlsx"):
        result = _excel(data, patterns, counts, ignore_formulas=ignore_excel_formulas,
                        allow_images=allow_excel_images)
    elif name.lower().endswith(".pptx"):
        from powerpoint_document import redact_powerpoint
        result = redact_powerpoint(data, patterns, counts, allow_images=allow_powerpoint_images)
    else:
        raise IncompleteContent("Name redaction is not supported for this format")
    if any(count == 0 for count in counts):
        raise IncompleteContent("A name identified for redaction could not be located exactly")
    return result
