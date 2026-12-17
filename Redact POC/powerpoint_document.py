"""Extract and redact supported PowerPoint text and embedded images."""
import io
import posixpath
import re
from urllib.parse import unquote
from zipfile import BadZipFile, ZipFile

from lxml import etree

from extract_content import IncompleteContent, MAX_TEXT, _check_zip, _relationship_text


ART = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
PPT = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
TABLE_URI = "http://schemas.openxmlformats.org/drawingml/2006/table"
_PARTS = ("ppt/slides/", "ppt/notesSlides/", "ppt/slideLayouts/", "ppt/slideMasters/",
          "ppt/notesMasters/", "ppt/handoutMasters/")
_BLOCKED = ("ppt/embeddings/", "ppt/activeX/", "ppt/charts/", "ppt/diagrams/",
            "ppt/comments/", "ppt/commentAuthors", "ppt/persons/", "ppt/tags/",
            "ppt/ink/", "ppt/oleObjects/", "customXml/", "_xmlsignatures/")
_DANGEROUS = {PPT + name for name in ("oleObj", "contentPart", "custData", "video",
                                      "audio", "embeddedWAV", "snd", "control")}
_METADATA = {"name", "title", "descr", "author", "lastModifiedBy", "tooltip"}
_SAFE_EXTENSIONS = {
    "{http://schemas.microsoft.com/office/powerpoint/2010/main}creationId",
    "{http://schemas.microsoft.com/office/powerpoint/2010/main}discardImageEditData",
    "{http://schemas.microsoft.com/office/powerpoint/2010/main}defaultImageDpi",
}
_PRINTER_PART = re.compile(r"ppt/printerSettings/printerSettings[0-9]+\.bin\Z")
_PRINTER_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.printerSettings"
_PRINTER_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/printerSettings"


def sanitize_powerpoint_copy(data):
    """Remove unambiguously referenced printer settings and cached thumbnails."""
    names = _check_zip(data)
    parts = {name for name in names if _PRINTER_PART.fullmatch(name)}
    thumbnails = {name for name in names if name.casefold().startswith("docprops/thumbnail.")}
    if not parts and not thumbnails:
        return data, 0
    if any(name.startswith("_xmlsignatures/") for name in names):
        raise IncompleteContent("Signed PowerPoint presentations require review")
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) != len(names):
                raise IncompleteContent("PowerPoint contains duplicate package components")
            roots = {}
            for entry in entries:
                if entry.filename.endswith((".xml", ".rels")):
                    root = etree.fromstring(archive.read(entry), parser)
                    if root.getroottree().docinfo.doctype:
                        raise IncompleteContent("PowerPoint XML document type declarations are unsupported")
                    roots[entry.filename] = root
            types = roots.get("[Content_Types].xml")
            rels = roots.get("ppt/_rels/presentation.xml.rels")
            presentation = roots.get("ppt/presentation.xml")
            if types is None or (parts and (rels is None or presentation is None)):
                raise IncompleteContent("PowerPoint printer settings metadata is incomplete")
            declared = set()
            for node in list(types):
                if node.get("Extension", "").casefold() == "bin" and node.get("ContentType") == _PRINTER_TYPE:
                    declared.update(parts)
                    types.remove(node)
                elif node.get("PartName", "").lstrip("/") in thumbnails:
                    types.remove(node)
                elif node.get("PartName", "").lstrip("/") in parts:
                    part = node.get("PartName").lstrip("/")
                    if node.get("ContentType") != _PRINTER_TYPE:
                        raise IncompleteContent("PowerPoint printer settings content type is unsupported")
                    declared.add(part)
                    types.remove(node)
            if declared != parts:
                raise IncompleteContent("PowerPoint printer settings content types are incomplete")
            removed = set()
            identifiers = [node.get("Id") for node in rels] if rels is not None else []
            if any(not identifier for identifier in identifiers) or len(identifiers) != len(set(identifiers)):
                raise IncompleteContent("PowerPoint relationships are ambiguous")
            for node in list(rels) if rels is not None else []:
                if node.get("Type") == _PRINTER_REL:
                    target = node.get("Target", "")
                    part = "ppt/" + target
                    identifier = node.get("Id")
                    if (part not in parts or part in removed or not identifier
                            or node.get("TargetMode", "").casefold() not in ("", "internal")
                            or any(identifier == value for element in presentation.iter()
                                   for key, value in element.attrib.items() if key.startswith(REL))):
                        raise IncompleteContent("PowerPoint printer settings relationship is unsupported")
                    removed.add(part)
                    rels.remove(node)
            if removed != parts:
                raise IncompleteContent("PowerPoint printer settings references are incomplete")
            thumb_rels = roots.get("_rels/.rels")
            if thumbnails and thumb_rels is None:
                raise IncompleteContent("PowerPoint thumbnail relationship is missing")
            thumb_ids = [node.get("Id") for node in thumb_rels] if thumb_rels is not None else []
            if any(not identifier for identifier in thumb_ids) or len(thumb_ids) != len(set(thumb_ids)):
                raise IncompleteContent("PowerPoint thumbnail relationships are ambiguous")
            seen_thumbnails = set()
            for node in list(thumb_rels) if thumb_rels is not None else []:
                target = node.get("Target", "").lstrip("/")
                if target in thumbnails:
                    if (not node.get("Type", "").endswith("/thumbnail")
                            or node.get("TargetMode", "").casefold() not in ("", "internal")
                            or target in seen_thumbnails):
                        raise IncompleteContent("PowerPoint thumbnail relationship is unsupported")
                    seen_thumbnails.add(target)
                    thumb_rels.remove(node)
            if seen_thumbnails != thumbnails:
                raise IncompleteContent("PowerPoint thumbnail references are incomplete")
            private_tokens = {"printersettings", "docprops/thumbnail."}
            private_tokens.update(posixpath.basename(name).casefold() for name in thumbnails)
            for root in roots.values():
                for node in root.iter():
                    for value in (node.text or "", node.tail or "", *node.attrib.values()):
                        for _ in range(32):
                            if any(token in value.casefold() for token in private_tokens):
                                raise IncompleteContent("PowerPoint has an additional private-part reference")
                            decoded = unquote(value)
                            if decoded == value:
                                break
                            value = decoded
                        else:
                            raise IncompleteContent("PowerPoint contains an excessively encoded reference")
            output = io.BytesIO()
            with ZipFile(output, "w") as target:
                for entry in entries:
                    if entry.filename in parts or entry.filename in thumbnails:
                        continue
                    content = (etree.tostring(roots[entry.filename], encoding="UTF-8", xml_declaration=True)
                               if entry.filename in roots else archive.read(entry))
                    target.writestr(entry, content)
            return output.getvalue(), len(parts) + len(thumbnails)
    except (BadZipFile, RuntimeError, etree.XMLSyntaxError) as error:
        raise IncompleteContent("PowerPoint printer settings cannot be safely inspected") from error


def _roots(data):
    names = _check_zip(data)
    if "ppt/presentation.xml" not in names or "[Content_Types].xml" not in names:
        raise IncompleteContent("PowerPoint presentation package is missing required components")
    if any(name.startswith(_BLOCKED) for name in names):
        raise IncompleteContent("PowerPoint contains embedded objects, charts, comments or other unsupported content")
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) != len(names):
            raise IncompleteContent("PowerPoint contains duplicate package components")
        roots, media = {}, []
        for info in archive.infolist():
            path = info.filename
            if info.is_dir():
                continue
            raw = archive.read(info)
            if path.startswith("ppt/media/"):
                from word_image_assessment import _assessable_image
                media.append((path, _assessable_image(raw)))
                continue
            if path.casefold().startswith("docprops/thumbnail."):
                raise IncompleteContent("PowerPoint cached thumbnails require removal before assessment")
            if not path.endswith((".xml", ".rels")):
                raise IncompleteContent("PowerPoint contains unsupported binary content")
            if not (path == "[Content_Types].xml" or path.endswith(".rels")
                    or path.startswith(("ppt/", "docProps/"))):
                raise IncompleteContent(f"PowerPoint contains an unsupported package component: {path}")
            try:
                root = etree.fromstring(raw, parser)
            except etree.XMLSyntaxError as error:
                raise IncompleteContent(f"PowerPoint contains invalid XML in {path}") from error
            if root.getroottree().docinfo.doctype:
                raise IncompleteContent("PowerPoint XML document type declarations are unsupported")
            roots[path] = root
            if path.endswith(".rels"):
                _relationship_text(raw)
            if path.startswith("ppt/") and path.endswith(".xml"):
                for node in root.iter():
                    if node.tag in _DANGEROUS:
                        raise IncompleteContent(f"PowerPoint contains unsupported content in {path}")
                    if node.tag == ART + "graphicData" and node.get("uri") != TABLE_URI:
                        raise IncompleteContent(f"PowerPoint contains an unsupported diagram or graphic in {path}")
                    if node.get(REL + "link"):
                        raise IncompleteContent("PowerPoint contains linked content requiring review")
                    if node.tag == ART + "fld" and not (
                            node.get("type") == "slidenum"
                            or node.get("type", "").startswith("datetime")):
                        raise IncompleteContent("PowerPoint contains dynamic text fields requiring review")
                    if node.tag == PPT + "ext":
                        if any(child.tag not in _SAFE_EXTENSIONS or len(child)
                               or (child.text or "").strip() for child in node):
                            raise IncompleteContent(f"PowerPoint contains unsupported extensions in {path}")
                    if (node.tag == ART + "ext" and node.getparent() is not None
                            and node.getparent().tag == ART + "extLst"):
                        raise IncompleteContent(f"PowerPoint contains unsupported extensions in {path}")
                    if node.tail and node.tail.strip():
                        raise IncompleteContent(f"PowerPoint contains unsupported text content in {path}")
                    if node.text and node.text.strip():
                        if (not path.startswith(_PARTS) or node.tag != ART + "t"
                                or not any(parent.tag == ART + "p" for parent in node.iterancestors())):
                            raise IncompleteContent(f"PowerPoint contains unsupported text content in {path}")
        if len(media) > 20:
            raise IncompleteContent(f"PowerPoint has too many images for assessment ({len(media)}; maximum 20)")
        for path, root in roots.items():
            if not (path.startswith("ppt/") and path.endswith(".xml")):
                continue
            rel_path = posixpath.join(posixpath.dirname(path), "_rels",
                                      posixpath.basename(path) + ".rels")
            rels = roots.get(rel_path)
            relations = {}
            if rels is not None:
                for rel in rels:
                    identifier = rel.get("Id")
                    if not identifier or identifier in relations:
                        raise IncompleteContent(f"PowerPoint image relationships are ambiguous in {path}")
                    relations[identifier] = rel
            for picture in root.iter(PPT + "pic"):
                if not list(picture.iter(ART + "blip")):
                    raise IncompleteContent(f"PowerPoint image relationship is missing in {path}")
            for blip in root.iter(ART + "blip"):
                relation = relations.get(blip.get(REL + "embed"))
                if (relation is None or not relation.get("Type", "").endswith("/image")
                        or relation.get("TargetMode", "").casefold() not in ("", "internal")):
                    raise IncompleteContent(f"PowerPoint image relationship is unsupported in {path}")
                target = unquote(relation.get("Target", ""))
                resolved = posixpath.normpath(target.lstrip("/") if target.startswith("/")
                                              else posixpath.join(posixpath.dirname(path), target))
                if not resolved.startswith("ppt/media/") or resolved not in names:
                    raise IncompleteContent(f"PowerPoint image content is unavailable in {path}")
        return names, roots, sorted(media)


def extract_powerpoint(data, *, assessment_images=None):
    try:
        _, roots, media = _roots(data)
    except (BadZipFile, RuntimeError) as error:
        raise IncompleteContent("PowerPoint contains a damaged or encrypted package component") from error
    if media and assessment_images is None:
        raise IncompleteContent("PowerPoint images require image assessment")
    if assessment_images is not None:
        assessment_images.extend(image for _, image in media)
        if len(assessment_images) > 20:
            raise IncompleteContent("Document has too many images for assessment")
    text = []
    for path, root in sorted(roots.items()):
        text.append(unquote(path))
        if path.endswith(".rels"):
            text.extend(_relationship_text(etree.tostring(root)))
            for node in root:
                target = node.get("Target")
                if target and node.get("TargetMode", "").casefold() != "external":
                    text.append(unquote(target))
        elif path.startswith(_PARTS):
            for paragraph in root.iter(ART + "p"):
                value = "".join(node.text or "" for node in paragraph.iter(ART + "t"))
                if value:
                    text.append(value)
        elif path.startswith("docProps/"):
            text.extend(value for value in root.itertext() if value and value.strip())
        if not path.endswith(".rels"):
            for node in root.iter():
                text.extend(value for key, value in node.attrib.items()
                            if etree.QName(key).localname in _METADATA and value)
    combined = "\n".join(text)
    if len(combined) > MAX_TEXT:
        raise IncompleteContent(f"PowerPoint extracted text exceeds the POC limit "
                                f"({len(combined)} characters; maximum {MAX_TEXT})")
    if not combined.strip() and not media:
        raise IncompleteContent("No readable PowerPoint content")
    return combined


def redact_powerpoint(data, patterns, counts, *, allow_images=False):
    from redact_working_copy import _paragraph, _redact_external_hyperlink

    text = extract_powerpoint(data, assessment_images=[] if allow_images else None)
    for pattern in patterns:
        match = pattern.search(text)
        if not match:
            continue
        words = match.group().split()
        if len(words) > 1:
            first = re.compile(r"(?<!\w)" + re.escape(words[0]) + r"(?!\w)", re.IGNORECASE)
            without_full = pattern.sub("", text)
            if first.search(without_full):
                raise IncompleteContent("PowerPoint has a separate first-name reference requiring contextual review")
    _, roots, _ = _roots(data)
    output = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(output, "w") as target:
        for info in source.infolist():
            if info.is_dir():
                target.writestr(info, b"")
                continue
            path = info.filename
            root = roots.get(path)
            if root is None:
                if any(pattern.search(path) for pattern in patterns):
                    raise IncompleteContent("A name appears in an internal PowerPoint filename")
                target.writestr(info, source.read(info))
                continue
            if any(pattern.search(path) for pattern in patterns):
                raise IncompleteContent("A name appears in an internal PowerPoint filename")
            for node in root.iter():
                _redact_external_hyperlink(node, patterns, counts)
            if path.startswith(_PARTS):
                for paragraph in root.iter(ART + "p"):
                    if any(pattern.search(text_node.text or "") for field in paragraph.iter(ART + "fld")
                           for text_node in field.iter(ART + "t") for pattern in patterns):
                        raise IncompleteContent("A name appears in a PowerPoint dynamic field requiring review")
                    _paragraph(list(paragraph.iter(ART + "t")), patterns, counts)
            parts = list(root.itertext())
            if any(pattern.search(value) for pattern in patterns
                   for value in parts + ["".join(parts)]):
                raise IncompleteContent(f"A name remains in an unsupported PowerPoint component: {path}")
            if any(pattern.search(value) for node in root.iter()
                   for value in node.attrib.values() for pattern in patterns):
                raise IncompleteContent(f"A name appears in PowerPoint metadata or attributes: {path}")
            target.writestr(info, etree.tostring(root, encoding="UTF-8", xml_declaration=True))
    result = output.getvalue()
    checked = extract_powerpoint(result, assessment_images=[] if allow_images else None)
    if any(pattern.search(checked) for pattern in patterns):
        raise IncompleteContent("A name remains in the extracted redacted PowerPoint")
    return result
