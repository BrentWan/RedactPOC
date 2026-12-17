"""Inspect cached external workbook data without opening the linked file."""
import io
import posixpath
import re
from urllib.parse import unquote
from zipfile import BadZipFile, ZipFile

from lxml import etree

from extract_content import IncompleteContent, _check_zip


_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_OFFICE_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_LINK_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLinkPath"
_VML = "{urn:schemas-microsoft-com:vml}"
_OFFICE = "{urn:schemas-microsoft-com:office:office}"
_EXCEL = "{urn:schemas-microsoft-com:office:excel}"


def _xml(data):
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(data, parser)
    except etree.XMLSyntaxError as error:
        raise IncompleteContent("Workbook linked metadata XML is invalid") from error
    if root.getroottree().docinfo.doctype or any(not isinstance(node.tag, str) for node in root.iter()):
        raise IncompleteContent("Workbook linked metadata contains unsupported XML")
    return root


def _values(root):
    return [value for node in root.iter() for value in (node.text, node.tail, *node.attrib.values())
            if value and value.strip()]


def _comment_vml(data):
    root = _xml(data)
    allowed = {"xml", "div"}
    allowed.update(_VML + name for name in
                   ("path", "shapetype", "stroke", "shape", "fill", "shadow", "textbox"))
    allowed.update(_OFFICE + name for name in ("shapelayout", "idmap"))
    allowed.update(_EXCEL + name for name in
                   ("ClientData", "MoveWithCells", "SizeWithCells", "Anchor", "AutoFill", "Row", "Column"))
    attrs = {"style", "id", "data", "coordsize", "path", "joinstyle", "gradientshapeok", "type",
             "fillcolor", "color2", "on", "color", "obscured", "ObjectType",
             _VML + "ext", _OFFICE + "connecttype", _OFFICE + "spt", _OFFICE + "insetmode"}
    clients = list(root.iter(_EXCEL + "ClientData"))
    shapes = list(root.iter(_VML + "shape"))
    if (root.tag != "xml" or not clients or len(shapes) != len(clients)
            or any(client.get("ObjectType") != "Note" for client in clients)
            or any(node.tag not in allowed or set(node.attrib) - attrs for node in root.iter())):
        raise IncompleteContent("Workbook VML drawing is not a supported comment")
    for shape in shapes:
        if len(list(shape.iter(_EXCEL + "ClientData"))) != 1:
            raise IncompleteContent("Workbook comment drawing is ambiguous")
    return _values(root)


def inspect_external_workbook(data):
    try:
        return _inspect_external_workbook(data)
    except (BadZipFile, RuntimeError) as error:
        raise IncompleteContent("Workbook contains a damaged or encrypted package component") from error


def _inspect_external_workbook(data):
    names = _check_zip(data)
    if "xl/workbook.xml" not in names:
        raise IncompleteContent("Workbook metadata is missing")
    parts = {name for name in names if re.fullmatch(r"xl/externalLinks/externalLink[0-9]+\.xml", name)}
    if not parts:
        raise IncompleteContent("Workbook external links are unsupported")
    allowed_external = parts | {
        posixpath.join("xl/externalLinks/_rels", posixpath.basename(name) + ".rels") for name in parts}
    external_names = {name for name in names if name.startswith("xl/externalLinks/") and not name.endswith("/")}
    if external_names != allowed_external:
        raise IncompleteContent("Workbook external link components are incomplete or unsupported")
    text, vml_parts, rel_parts = [], set(), set()
    with ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) != len(names):
            raise IncompleteContent("Workbook contains duplicate package components")
        workbook = _xml(archive.read("xl/workbook.xml"))
        for node in workbook.iter(_MAIN + "definedName"):
            text.extend(_values(node))
        for path in sorted(parts):
            root = _xml(archive.read(path))
            children = {
                _MAIN + "externalLink": {_MAIN + "externalBook"},
                _MAIN + "externalBook": {_MAIN + "sheetNames", _MAIN + "sheetDataSet"},
                _MAIN + "sheetNames": {_MAIN + "sheetName"},
                _MAIN + "sheetName": set(),
                _MAIN + "sheetDataSet": {_MAIN + "sheetData"},
                _MAIN + "sheetData": {_MAIN + "row"},
                _MAIN + "row": {_MAIN + "cell"},
                _MAIN + "cell": {_MAIN + "v"},
                _MAIN + "v": set(),
            }
            attrs = {
                _MAIN + "externalLink": {"{http://schemas.openxmlformats.org/markup-compatibility/2006}Ignorable"},
                _MAIN + "externalBook": {_OFFICE_REL + "id"},
                _MAIN + "sheetNames": set(),
                _MAIN + "sheetName": {"val"},
                _MAIN + "sheetDataSet": set(),
                _MAIN + "sheetData": {"sheetId", "refreshError"},
                _MAIN + "row": {"r"},
                _MAIN + "cell": {"r", "t"},
                _MAIN + "v": {"{http://www.w3.org/XML/1998/namespace}space"},
            }
            if (root.tag != _MAIN + "externalLink" or len(root) != 1
                    or root[0].tag != _MAIN + "externalBook"
                    or any(node.tag not in children or set(node.attrib) - attrs[node.tag]
                           or any(child.tag not in children[node.tag] for child in node)
                           for node in root.iter())):
                raise IncompleteContent("Workbook external data has unsupported content")
            if any(cell.get("t", "n") not in {"n", "str", "b", "e"}
                   for cell in root.iter(_MAIN + "cell")):
                raise IncompleteContent("Workbook external cached value type is unsupported")
            rel_path = posixpath.join("xl/externalLinks/_rels", posixpath.basename(path) + ".rels")
            rels = _xml(archive.read(rel_path))
            if (rels.tag != _PKG_REL + "Relationships" or rels.attrib or len(rels) != 1
                    or rels[0].tag != _PKG_REL + "Relationship"
                    or set(rels[0].attrib) != {"Id", "Type", "Target", "TargetMode"}
                    or len(rels[0])
                    or rels[0].get("Type") != _LINK_TYPE
                    or rels[0].get("TargetMode", "").casefold() != "external"
                    or not rels[0].get("Target")
                    or rels[0].get("Id") != root[0].get(_OFFICE_REL + "id")):
                raise IncompleteContent("Workbook external data relationship is unsupported")
            target = rels[0].get("Target")
            for _ in range(32):
                decoded = unquote(target)
                if decoded == target:
                    break
                target = decoded
            else:
                raise IncompleteContent("Workbook link target is excessively encoded")
            text.extend(_values(root))
            text.extend((rels[0].get("Target"), target))
            rel_parts.add(rel_path)
        for name in sorted(names):
            if name.startswith("customXml/") and not name.endswith("/"):
                if not (name.endswith(".xml") or name.endswith(".rels")):
                    raise IncompleteContent("Workbook custom metadata is unsupported")
                text.extend(_values(_xml(archive.read(name))))
            if name.startswith("xl/drawings/") and name.endswith(".vml"):
                text.extend(_comment_vml(archive.read(name)))
                vml_parts.add(name)
    return text, vml_parts, rel_parts
