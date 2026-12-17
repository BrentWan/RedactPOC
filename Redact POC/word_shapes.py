"""Supported Word drawing structures and text boundaries shared by assessment and redaction."""
import base64
import binascii
import hashlib
import io
import posixpath
from urllib.parse import unquote
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from extract_content import IncompleteContent, MAX_BYTES, WORD_NS, _check_zip


ART = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
PICTURE = "{http://schemas.openxmlformats.org/drawingml/2006/picture}"
ANCHOR = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
SHAPE = "{http://schemas.microsoft.com/office/word/2010/wordprocessingShape}"
GROUP = "{http://schemas.microsoft.com/office/word/2010/wordprocessingGroup}"
VML = "{urn:schemas-microsoft-com:vml}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
GFXDATA = "{urn:schemas-microsoft-com:office:office}gfxdata"
TEXT_TAGS = {WORD_NS + "t", WORD_NS + "delText", ART + "t"}
DRAWINGS = {WORD_NS + "drawing", WORD_NS + "pict"}
IMAGE_TAGS = {ART + "blip", VML + "imagedata"}
_GRAPHICS = {
    PICTURE[1:-1]: PICTURE + "pic",
    SHAPE[1:-1]: SHAPE + "wsp",
    GROUP[1:-1]: GROUP + "wgp",
}
_ALLOWED = {
    ART: set((
        "graphic graphicData graphicFrameLocks picLocks spLocks blipFill blip stretch fillRect "
        "srcRect xfrm off ext chOff chExt prstGeom avLst gd noFill solidFill gradFill gsLst gs "
        "lin path fillToRect tileRect srgbClr schemeClr sysClr prstClr alpha alphaMod alphaOff "
        "tint shade lumMod lumOff satMod satOff hueMod hueOff ln prstDash round bevel miter "
        "headEnd tailEnd effectLst outerShdw innerShdw glow softEdge reflection blur "
        "scene3d camera lightRig rot sp3d bevelT bevelB contourClr extrusionClr "
        "lnRef fillRef effectRef fontRef extLst prstTxWarp noAutofit spAutoFit normAutofit "
        "p pPr r rPr t endParaRPr br defRPr latin ea cs buNone"
    ).split()),
    PICTURE: set("pic nvPicPr cNvPr cNvPicPr blipFill spPr style".split()),
    ANCHOR: set((
        "anchor inline simplePos positionH positionV posOffset align extent effectExtent "
        "wrapNone wrapSquare wrapTopAndBottom wrapTight wrapThrough wrapPolygon start lineTo "
        "docPr cNvGraphicFramePr"
    ).split()),
    SHAPE: set("wsp cNvSpPr cNvCnPr cNvPr spPr style txbx bodyPr".split()),
    GROUP: set("wgp grpSp cNvPr cNvGrpSpPr grpSpPr".split()),
    VML: set("group rect roundrect oval line shape shapetype textbox imagedata "
             "stroke fill shadow formulas f path".split()),
    "{urn:schemas-microsoft-com:office:office}": {"lock"},
    "{urn:schemas-microsoft-com:office:word}": {"anchorlock", "wrap"},
    "{http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing}":
        {"sizeRelH", "pctWidth", "sizeRelV", "pctHeight"},
    "{http://schemas.microsoft.com/office/drawing/2010/main}":
        {"useLocalDpi", "shadowObscured", "hiddenFill", "hiddenLine", "hiddenEffects"},
    "{http://schemas.microsoft.com/office/drawing/2014/main}": {"creationId"},
    "{http://schemas.microsoft.com/office/drawing/2017/decorative}": {"decorative"},
    MC: {"AlternateContent", "Choice", "Fallback"},
}
_ALLOWED_TAGS = {namespace + local for namespace, locals_ in _ALLOWED.items() for local in locals_}
_UNSUPPORTED_WORD = {WORD_NS + local for local in (
    "object", "altChunk", "instrText", "fldSimple", "contentPart", "subDoc")}
_BOUNDARIES = DRAWINGS | {WORD_NS + "p", ART + "p", WORD_NS + "txbxContent",
                         MC + "Choice", MC + "Fallback"}
_CACHE_TAGS = _ALLOWED_TAGS | {
    ART + "bounds", ART + "downRevStg", ANCHOR + "e2oholder", ANCHOR + "effectOffset"}


def word_text_blocks(root):
    """Keep runs together, but never combine separate paragraphs or shape alternatives."""
    nodes = []
    stack = [(root, False)]
    while stack:
        node, closing = stack.pop()
        if node.tag in _BOUNDARIES and nodes:
            yield nodes
            nodes = []
        if closing:
            continue
        if node.tag in TEXT_TAGS:
            nodes.append(node)
        stack.append((node, True))
        stack.extend((child, False) for child in reversed(list(node)))
    if nodes:
        yield nodes


def word_shape_metadata(root):
    for node in root.iter():
        if node.tag in {ANCHOR + "docPr", PICTURE + "cNvPr", SHAPE + "cNvPr",
                        GROUP + "cNvPr", VML + "shape", VML + "rect", VML + "roundrect"}:
            for key in ("title", "descr", "alt"):
                if node.get(key):
                    yield node.get(key)


def word_shape_cache_text(archive, root, budget):
    try:
        return _word_shape_cache_text(archive, root, budget)
    except (BadZipFile, RuntimeError) as error:
        raise IncompleteContent("Word shape persistence cache is damaged or encrypted") from error


def _word_shape_cache_text(archive, root, budget):
    """Validate geometry-only persistence caches; never ignore cache-only text or pictures."""
    metadata = []
    media_hashes = None
    for node in root.iter():
        encoded = node.get(GFXDATA)
        if encoded is None:
            continue
        if media_hashes is None:
            media_hashes = {hashlib.sha256(archive.read(info)).digest() for info in archive.infolist()
                            if info.filename.startswith("word/media/") and not info.is_dir()}
        try:
            data = base64.b64decode("".join(encoded.split()), validate=True)
        except (binascii.Error, ValueError) as error:
            raise IncompleteContent("Word shape persistence cache has invalid encoding") from error
        names = _check_zip(data)
        with ZipFile(io.BytesIO(data)) as cache:
            if len(cache.infolist()) != len(names):
                raise IncompleteContent("Word shape persistence cache has duplicate components")
            budget[0] += sum(info.file_size for info in cache.infolist())
            if budget[0] > MAX_BYTES * 4:
                raise IncompleteContent("Expanded document including shape caches exceeds the POC size limit "
                                        f"({budget[0]} bytes; maximum {MAX_BYTES * 4})")
            for info in cache.infolist():
                if info.is_dir():
                    continue
                raw = cache.read(info)
                if not info.filename.endswith((".xml", ".rels")):
                    if hashlib.sha256(raw).digest() not in media_hashes:
                        raise IncompleteContent("Word shape persistence cache contains an additional image or object")
                    continue
                try:
                    cached_root = ElementTree.fromstring(raw)
                except ElementTree.ParseError as error:
                    raise IncompleteContent("Word shape persistence cache contains invalid XML") from error
                if info.filename.endswith(".rels"):
                    directory = posixpath.dirname(posixpath.dirname(info.filename))
                    for relation in cached_root:
                        target = unquote(relation.get("Target", ""))
                        resolved = posixpath.normpath(target.lstrip("/") if target.startswith("/")
                                                     else posixpath.join(directory, target))
                        if relation.get("TargetMode", "").casefold() not in {"", "internal"}:
                            raise IncompleteContent("Word shape persistence cache contains an external relationship")
                        if not target or resolved not in names:
                            raise IncompleteContent("Word shape persistence cache relationship target is unavailable")
                elif info.filename != "[Content_Types].xml":
                    for cached in cached_root.iter():
                        if cached.get(GFXDATA) is not None:
                            raise IncompleteContent("Word shape persistence cache is nested")
                        if cached.tag not in _CACHE_TAGS:
                            raise IncompleteContent("Word shape persistence cache contains unsupported drawing content")
                        if (cached.text and cached.text.strip()) or (cached.tail and cached.tail.strip()):
                            raise IncompleteContent("Word shape persistence cache contains additional text requiring review")
                        if cached.tag in IMAGE_TAGS and cached.get(REL + "link"):
                            raise IncompleteContent("Word shape persistence cache contains a linked image")
                        metadata.extend(cached.get(key) for key in ("name", "title", "descr", "alt") if cached.get(key))
    return metadata


def validate_word_drawings(root, *, allow_images=False):
    stack = [(root, False, False)]
    while stack:
        node, in_drawing, in_shape_type = stack.pop()
        in_drawing = in_drawing or node.tag in DRAWINGS
        in_shape_type = in_shape_type or node.tag == VML + "shapetype"
        if node.tag in _UNSUPPORTED_WORD and in_drawing:
            raise IncompleteContent("Word shape embedded content or fields require review")
        if in_drawing:
            if not isinstance(node.tag, str) or (
                    not node.tag.startswith(WORD_NS) and node.tag not in _ALLOWED_TAGS):
                raise IncompleteContent("Word contains unsupported drawing content")
            if node.tag == WORD_NS + "drawing":
                graphics = list(node.iter(ART + "graphicData"))
                if not graphics or any(
                        graphic.get("uri") not in _GRAPHICS
                        or len(graphic) != 1
                        or graphic[0].tag != _GRAPHICS[graphic.get("uri")]
                        for graphic in graphics):
                    raise IncompleteContent("Word contains unsupported drawing content")
            if node.tag == VML + "shape" and (
                    node.get("type") not in {"#_x0000_t75", "#_x0000_t202"}
                    or node.get("path")):
                raise IncompleteContent("Word contains an unsupported legacy shape")
            if node.tag == VML + "shapetype" and node.get("id") not in {"_x0000_t75", "_x0000_t202"}:
                raise IncompleteContent("Word contains an unsupported legacy shape type")
            if node.tag in {VML + "path", VML + "formulas", VML + "f"} and not in_shape_type:
                raise IncompleteContent("Word freeform drawing content requires review")
            if node.tag in IMAGE_TAGS and not allow_images:
                raise IncompleteContent("Word images require image assessment")
            if node.tag.startswith(VML) and node.tag != VML + "imagedata" and (
                    node.get("src") or node.get(REL + "id")
                    or node.get("{urn:schemas-microsoft-com:office:office}relid")):
                raise IncompleteContent("Word legacy linked content or image fill requires review")
        stack.extend((child, in_drawing, in_shape_type) for child in reversed(list(node)))
