"""Remove verified CID image links from a Word working copy."""
import io
import posixpath
from urllib.parse import unquote, urlsplit
from zipfile import BadZipFile, ZipFile

from lxml import etree

from extract_content import IncompleteContent, _check_zip


_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_BLIP = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
_IMAGE_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"


def remove_cid_image_links(data):
    try:
        return _remove_cid_image_links(data)
    except (BadZipFile, RuntimeError) as error:
        raise IncompleteContent("Word contains a damaged or encrypted package component") from error


def _remove_cid_image_links(data):
    names = _check_zip(data)
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with ZipFile(io.BytesIO(data)) as source:
        entries = source.infolist()
        if len(entries) != len(names):
            raise IncompleteContent("Word contains duplicate package components")
        replacements = {}
        removed = 0
        for path in sorted(names):
            if not (path.startswith("word/") and path.endswith(".rels")):
                continue
            try:
                rels = etree.fromstring(source.read(path), parser)
            except etree.XMLSyntaxError as error:
                raise IncompleteContent("Word relationship XML is invalid") from error
            if rels.getroottree().docinfo.doctype:
                raise IncompleteContent("Word relationship XML document type is unsupported")
            if rels.tag != _PACKAGE_REL + "Relationships" or any(
                    rel.tag != _PACKAGE_REL + "Relationship" for rel in rels):
                raise IncompleteContent("Word relationship XML is unsupported")
            candidates = [rel for rel in rels if rel.get("Type") == _IMAGE_TYPE
                          and rel.get("TargetMode", "").casefold() == "external"
                          and urlsplit(rel.get("Target", "")).scheme.casefold() == "cid"]
            if not candidates:
                continue
            if any(name.startswith("_xmlsignatures/") for name in names):
                raise IncompleteContent("Signed Word documents require review")
            directory, filename = posixpath.split(path)
            if posixpath.basename(directory) != "_rels":
                raise IncompleteContent("Word image relationship location is unsupported")
            part = posixpath.join(posixpath.dirname(directory), filename[:-5])
            if part not in names or not part.endswith(".xml"):
                raise IncompleteContent("Word linked image part is missing")
            try:
                root = etree.fromstring(source.read(part), parser)
            except etree.XMLSyntaxError as error:
                raise IncompleteContent("Word linked image XML is invalid") from error
            if root.getroottree().docinfo.doctype:
                raise IncompleteContent("Word linked image XML document type is unsupported")
            relationships = {}
            for rel in rels:
                identifier = rel.get("Id")
                if not identifier or identifier in relationships:
                    raise IncompleteContent("Word image relationships are ambiguous")
                relationships[identifier] = rel
            for rel in candidates:
                target = rel.get("Target", "")
                parsed = urlsplit(target)
                if not parsed.path or parsed.netloc or parsed.query or parsed.fragment:
                    raise IncompleteContent("Word CID image target is invalid")
                identifier = rel.get("Id")
                refs = [(node, key) for node in root.iter()
                        for key, value in node.attrib.items()
                        if key.startswith(_REL) and value == identifier]
                if not refs:
                    raise IncompleteContent("Word CID image relationship is unreferenced")
                for node, key in refs:
                    if node.tag != _BLIP or key != _REL + "link":
                        raise IncompleteContent("Word CID image relationship is unsupported")
                    embedded = relationships.get(node.get(_REL + "embed"))
                    if (embedded is None or embedded.get("Type") != _IMAGE_TYPE
                            or embedded.get("TargetMode", "").casefold() not in ("", "internal")):
                        raise IncompleteContent("Word CID image has no embedded replacement")
                    embedded_target = unquote(embedded.get("Target", ""))
                    resolved = posixpath.normpath(
                        embedded_target.lstrip("/") if embedded_target.startswith("/")
                        else posixpath.join(posixpath.dirname(part), embedded_target))
                    if resolved not in names or not resolved.startswith("word/media/"):
                        raise IncompleteContent("Word CID image replacement is unavailable")
                    del node.attrib[key]
                rels.remove(rel)
                removed += 1
            replacements[part] = etree.tostring(root.getroottree(), encoding="UTF-8", xml_declaration=True)
            replacements[path] = etree.tostring(rels.getroottree(), encoding="UTF-8", xml_declaration=True)
        if not removed:
            return data, 0
        output = io.BytesIO()
        with ZipFile(output, "w") as target:
            for entry in entries:
                target.writestr(entry, replacements.get(entry.filename, source.read(entry)))
        return output.getvalue(), removed
