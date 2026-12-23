import base64
import io
import json
import struct
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from docx import Document
from PIL import Image

from extract_content import IncompleteContent, MAX_TEXT, extract_bytes
from redact_working_copy import redact
from run_poc import PocError, person_match_notes, recheck_person_matches, recheck_reference_people
from test_run_poc import EMPTY_EXISTING, LISTS, RULES, model_response_facts
from word_image_assessment import classify_word_images, extract_word_for_assessment


def word_with_image(text="A routine meeting."):
    image = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(image, format="PNG")
    document = Document()
    document.add_paragraph(text)
    document.add_picture(io.BytesIO(image.getvalue()))
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def replace_part(data, part, transform):
    out = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(out, "w") as target:
        for info in source.infolist():
            contents = source.read(info)
            target.writestr(info, transform(contents) if info.filename == part else contents)
    return out.getvalue()


def word_with_text_shape(primary=("Jane ", "Example attended."), fallback=None):
    from word_shapes import ART, MC, SHAPE, VML, WORD_NS

    document = Document()
    document.add_paragraph("Meeting notes.")
    stream = io.BytesIO()
    document.save(stream)
    shape = ElementTree.fromstring(f"""
        <w:p xmlns:w="{WORD_NS[1:-1]}" xmlns:a="{ART[1:-1]}"
             xmlns:mc="{MC[1:-1]}" xmlns:wps="{SHAPE[1:-1]}"
             xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
             xmlns:v="{VML[1:-1]}">
          <w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing>
            <wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0"
                       relativeHeight="1" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">
              <wp:simplePos x="0" y="0"/>
              <wp:positionH relativeFrom="column"><wp:posOffset>0</wp:posOffset></wp:positionH>
              <wp:positionV relativeFrom="paragraph"><wp:posOffset>0</wp:posOffset></wp:positionV>
              <wp:extent cx="1828800" cy="914400"/><wp:wrapNone/>
              <wp:docPr id="1" name="Text box"/>
              <a:graphic><a:graphicData uri="{SHAPE[1:-1]}"><wps:wsp>
                <wps:cNvSpPr txBox="1"/><wps:spPr>
                  <a:xfrm><a:off x="0" y="0"/><a:ext cx="1828800" cy="914400"/></a:xfrm>
                  <a:prstGeom prst="rect"><a:avLst/></a:prstGeom>
                </wps:spPr><wps:txbx><w:txbxContent><w:p/></w:txbxContent></wps:txbx>
                <wps:bodyPr/>
              </wps:wsp></a:graphicData></a:graphic>
            </wp:anchor>
          </w:drawing></mc:Choice><mc:Fallback><w:pict>
            <v:rect id="Text box fallback" style="width:144pt;height:72pt">
              <v:textbox><w:txbxContent><w:p/></w:txbxContent></v:textbox>
            </v:rect>
          </w:pict></mc:Fallback></mc:AlternateContent></w:r>
        </w:p>""")
    paragraphs = [textbox.find(WORD_NS + "p") for textbox in shape.iter(WORD_NS + "txbxContent")]
    for paragraph, fragments in zip(paragraphs, (primary, primary if fallback is None else fallback)):
        for fragment in fragments:
            run = ElementTree.SubElement(paragraph, WORD_NS + "r")
            ElementTree.SubElement(run, WORD_NS + "t").text = fragment

    def insert(raw):
        root = ElementTree.fromstring(raw)
        root.find(WORD_NS + "body").insert(1, shape)
        return ElementTree.tostring(root)

    return replace_part(stream.getvalue(), "word/document.xml", insert)


def bitmap_emf():
    image = Image.new("RGBA", (3, 2))
    image.putdata([(0, 0, 0, 255), (255, 0, 0, 255), (0, 255, 0, 255),
                   (0, 0, 255, 255), (255, 255, 0, 255), (255, 255, 255, 255)])
    output = io.BytesIO()
    image.save(output, "BMP")
    bmp = output.getvalue()
    dib, bits = bmp[14:54], bmp[54:]
    size = 120 + len(bits)
    header = bytearray(108)
    struct.pack_into("<II4i", header, 0, 1, 108, 0, 0, 2, 1)
    header[40:44] = b" EMF"
    struct.pack_into("<I", header, 44, 0x00010000)
    struct.pack_into("<II", header, 48, 108 + size + 20, 3)
    record = struct.pack("<II4i6i6I2i", 81, size, 0, 0, 2, 1,
                         0, 0, 0, 0, 3, 2, 80, 40, 120, len(bits),
                         0, 0x00CC0020, 3, 2)
    return bytes(header) + record + dib + bits + struct.pack("<IIIII", 14, 20, 0, 16, 20)


def word_with_emf(text="A routine meeting.", emf=None):
    source = word_with_image(text)
    out = io.BytesIO()
    with ZipFile(io.BytesIO(source)) as original, ZipFile(out, "w") as target:
        for info in original.infolist():
            name, contents = info.filename, original.read(info)
            if name == "word/media/image1.png":
                name, contents = "word/media/image1.emf", bitmap_emf() if emf is None else emf
            elif name == "word/_rels/document.xml.rels":
                contents = contents.replace(b"media/image1.png", b"media/image1.emf")
            elif name == "[Content_Types].xml":
                contents = contents.replace(
                    b"</Types>", b'<Default Extension="emf" ContentType="image/x-emf"/></Types>')
            target.writestr(name, contents)
    return out.getvalue()


class WordImageTests(unittest.TestCase):
    def setUp(self):
        self.data = word_with_image()
        self.text, self.images = extract_word_for_assessment(self.data)
        self.facts = {**EMPTY_EXISTING, "images": [{"index": 1, "text": "", "sensitive": False}],
                      "medical": False, "people": [], "people_complete": True,
                      "subject_status": "other", "primary_subject": None}
        self.settings = {"ai": {"api_key_env_var": "WORD_IMAGE_TEST_KEY",
                                "deployment": "test", "responses_endpoint": "https://example.invalid"}}

    def classify(self, facts, *, signature_context=None):
        response = {"status": "completed", "model": "test", "usage": {},
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            return classify_word_images(self.settings, RULES, LISTS, self.text, self.images,
                                        signature_context=signature_context)

    def test_extract_and_clear_image(self):
        self.assertIn("A routine meeting.", self.text)
        self.assertEqual(len(self.images), 1)
        _, clear = self.classify(self.facts)
        self.assertTrue(clear)

    def test_text_shapes_and_fallbacks_are_assessed_and_redacted_across_runs(self):
        data = word_with_text_shape(fallback=("Jane", " Example spoke."))
        text, images = extract_word_for_assessment(data)
        self.assertIn("Jane Example attended.", text)
        self.assertIn("Jane Example spoke.", text)
        self.assertEqual(images, [])
        output = redact("note.docx", data, ["jane example"])
        text = extract_bytes("note.docx", output)
        self.assertIn("[REDACTED] attended.", text)
        self.assertIn("[REDACTED] spoke.", text)
        self.assertNotIn("Jane Example", text)
        with ZipFile(io.BytesIO(output)) as archive:
            self.assertNotIn(b"Jane", archive.read("word/document.xml"))

    def test_empty_decorative_shapes_preserve_geometry_without_image_assessment(self):
        from word_shapes import SHAPE, VML

        def remove_textboxes(raw):
            root = ElementTree.fromstring(raw)
            for node in root.iter():
                for child in list(node):
                    if child.tag in {SHAPE + "txbx", VML + "textbox"}:
                        node.remove(child)
            return ElementTree.tostring(root)

        data = replace_part(word_with_text_shape(), "word/document.xml", remove_textboxes)
        text, images = extract_word_for_assessment(data)
        self.assertEqual(text.strip(), "Meeting notes.")
        self.assertEqual(images, [])
        output = redact("note.docx", data, ["Meeting"])
        with ZipFile(io.BytesIO(output)) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
        self.assertIsNotNone(root.find(".//" + SHAPE + "wsp"))
        self.assertIsNotNone(root.find(".//" + VML + "rect"))

    def test_shape_text_uses_context_without_merging_alternate_paragraphs(self):
        from word_name_context import word_name_candidates

        data = word_with_text_shape(primary=("Jane ", "Example attended."), fallback=("Jane spoke.",))
        candidates, text = word_name_candidates(data, RULES, LISTS)
        self.assertEqual(candidates, [{"first_name": "jane", "reference_people": ["jane example"]}])
        self.assertEqual(text.splitlines(), ["Meeting notes.", "Jane Example attended.", "Jane spoke."])
        data = word_with_text_shape(primary=("Jane",), fallback=("Example",))
        self.assertNotIn("Jane Example", extract_bytes("note.docx", data))
        with self.assertRaises(IncompleteContent):
            redact("note.docx", data, ["jane example"])

    def test_shape_text_cannot_bypass_text_size_limit(self):
        data = word_with_text_shape(primary=("x" * (MAX_TEXT + 1),))
        with self.assertRaisesRegex(IncompleteContent, "text exceeds"):
            extract_word_for_assessment(data)

    def test_shape_persistence_cache_cannot_retain_names_or_hide_extra_content(self):
        from word_shapes import ART, GFXDATA, SHAPE, VML

        def with_cache(cache_xml, extra_parts=()):
            cache = io.BytesIO()
            with ZipFile(cache, "w") as archive:
                archive.writestr("drs/shapexml.xml", cache_xml)
                for path, contents in extra_parts:
                    archive.writestr(path, contents)

            def insert(raw):
                root = ElementTree.fromstring(raw)
                root.find(".//" + VML + "rect").set(GFXDATA, base64.b64encode(cache.getvalue()).decode("ascii"))
                return ElementTree.tostring(root)

            return replace_part(word_with_text_shape(primary=("Routine notes.",)), "word/document.xml", insert)

        cache_xml = (f'<wps:wsp xmlns:wps="{SHAPE[1:-1]}" xmlns:a="{ART[1:-1]}">'
                     '<wps:cNvPr id="1" name="Jane Example"/><wps:spPr>'
                     '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
                     '</wps:spPr></wps:wsp>')
        data = with_cache(cache_xml)
        self.assertIn("Jane Example", extract_bytes("note.docx", data))
        output = redact("note.docx", data, ["jane example"])
        self.assertNotIn("Jane Example", extract_bytes("note.docx", output))
        with ZipFile(io.BytesIO(output)) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
        self.assertTrue(all(GFXDATA not in node.attrib for node in root.iter()))
        self.assertIsNotNone(root.find(".//" + VML + "rect"))

        hidden_text = cache_xml.replace("</wps:wsp>", "<a:p><a:r><a:t>Private text</a:t></a:r></a:p></wps:wsp>")
        external = (b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    b'<Relationship Id="image1" Type="image" TargetMode="External" '
                    b'Target="https://example.invalid/image.png"/></Relationships>')
        cases = [
            (with_cache(hidden_text), "additional text"),
            (with_cache(cache_xml, [("drs/media/image.png", self.images[0][1])]), "additional image or object"),
            (with_cache(cache_xml, [("drs/_rels/shapexml.xml.rels", external)]), "external relationship"),
        ]
        for data, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(IncompleteContent, reason):
                extract_word_for_assessment(data)

    def test_unsupported_shape_content_is_not_silently_skipped(self):
        from word_shapes import ART, SHAPE, VML

        def add_wordart(raw):
            root = ElementTree.fromstring(raw)
            ElementTree.SubElement(root.find(".//" + VML + "rect"), VML + "textpath",
                                   string="Jane Example")
            return ElementTree.tostring(root)

        def add_smartart(raw):
            root = ElementTree.fromstring(raw)
            root.find(".//" + ART + "graphicData").set("uri", "urn:unsupported-smartart")
            return ElementTree.tostring(root)

        def add_linked_textbox(raw):
            root = ElementTree.fromstring(raw)
            ElementTree.SubElement(root.find(".//" + SHAPE + "wsp"), SHAPE + "linkedTxbx")
            return ElementTree.tostring(root)

        for transform in (add_wordart, add_smartart, add_linked_textbox):
            data = replace_part(word_with_text_shape(), "word/document.xml", transform)
            for operation in (lambda: extract_word_for_assessment(data),
                              lambda: redact("note.docx", data, ["jane example"])):
                with self.subTest(transform=transform.__name__), self.assertRaises(IncompleteContent):
                    operation()

    def test_grouped_pictures_and_legacy_image_fallbacks_remain_assessed(self):
        from word_shapes import ART, GROUP, MC, REL, VML, WORD_NS

        def group_picture(raw):
            root = ElementTree.fromstring(raw)
            graphic = root.find(".//" + ART + "graphicData")
            picture = graphic[0]
            relation_id = picture.find(".//" + ART + "blip").get(REL + "embed")
            graphic.remove(picture)
            graphic.set("uri", GROUP[1:-1])
            group = ElementTree.SubElement(graphic, GROUP + "wgp")
            group.append(picture)
            run = root.find(".//" + WORD_NS + "drawing/..")
            drawing = run.find(WORD_NS + "drawing")
            run.remove(drawing)
            alternate = ElementTree.SubElement(run, MC + "AlternateContent")
            ElementTree.SubElement(alternate, MC + "Choice", Requires="wpg").append(drawing)
            fallback = ElementTree.SubElement(alternate, MC + "Fallback")
            pict = ElementTree.SubElement(fallback, WORD_NS + "pict")
            shape = ElementTree.SubElement(pict, VML + "shape", type="#_x0000_t75")
            ElementTree.SubElement(shape, VML + "imagedata", {REL + "id": relation_id})
            return ElementTree.tostring(root)

        data = replace_part(self.data, "word/document.xml", group_picture)
        text, images = extract_word_for_assessment(data)
        self.assertEqual(images, self.images)
        self.assertIn("A routine meeting.", text)
        output = redact("note.docx", data, ["routine"], allow_word_images=True)
        self.assertEqual(extract_word_for_assessment(output)[1], self.images)
        broken = replace_part(data, "word/document.xml",
                              lambda raw: raw.replace(b'type="#_x0000_t75"', b'type="#unknown"'))
        with self.assertRaises(IncompleteContent):
            extract_word_for_assessment(broken)

    def test_extracts_complete_emf_bitmap_for_ai(self):
        _, images = extract_word_for_assessment(word_with_emf())
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0][0], "image/png")
        with Image.open(io.BytesIO(images[0][1])) as image:
            self.assertEqual(image.size, (3, 2))
            self.assertEqual([image.getpixel((x, y)) for y in range(2) for x in range(3)], [
                (0, 0, 0), (255, 0, 0), (0, 255, 0),
                (0, 0, 255), (255, 255, 0), (255, 255, 255)])

    def test_rejects_unsupported_or_corrupt_emf(self):
        original = bitmap_emf()
        cases = []
        for offset, value in ((108, 43), (108 + 40, 2), (108 + 68, 0),
                              (48, len(original) - 1), (60, 1)):
            data = bytearray(original)
            struct.pack_into("<I", data, offset, value)
            cases.append(bytes(data))
        cases.append(original[:-1])
        for data in cases:
            with self.subTest(data_length=len(data)), self.assertRaises(IncompleteContent):
                extract_word_for_assessment(word_with_emf(emf=data))

    def test_image_assessment_reports_existing_person_matches(self):
        facts = {**self.facts, "existing_staff_matches": ["Current Staff"]}
        result, _ = self.classify(facts)
        self.assertEqual(result["existing_assessment"]["existing_staff_matches"], ["current staff"])

    def test_unlinked_su_does_not_override_image_safety(self):
        facts = {**self.facts, "people_complete": False,
                 "person_uncertainties": [{"mention": "SU", "possible_reference_person": None,
                                           "reason": "ambiguous_reference"}],
                 "images": [{"index": 1, "text": "The SU requested support.", "sensitive": True}]}
        resolution = {"people_complete": True, "person_uncertainties": [],
                      "person_recheck": {"SU": "not_reference_person"}, "ai_confidence": 80}
        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[encoded(model_response_facts(facts)),
                                                         encoded(resolution)]):
            result, clear = recheck_person_matches(
                lambda candidates: classify_word_images(self.settings, RULES, LISTS, self.text,
                                                        self.images, recheck_people=candidates),
                lambda: None)
        self.assertTrue(result["people_complete"])
        self.assertIn("rechecked against document context", result["person_recheck_note"])
        self.assertFalse(clear)

    def test_current_only_match_preserves_medical_and_image_safety(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {**self.facts, "medical": True, "medical_person_association": "associated",
                 "people": ["Current Staff"], "subject_status": "listed_person",
                 "primary_subject": "Current Staff", "existing_staff_matches": ["Current Staff"],
                 "images": [{"index": 1, "text": "Current Staff", "sensitive": True}]}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result, clear = classify_word_images(self.settings, [medical, RULES[3]], LISTS,
                                                 self.text, self.images)
        self.assertEqual(result["people"], [])
        self.assertEqual(result["medical_person_association"], "associated")
        self.assertFalse(clear)

    def test_image_transcription_guards_missed_medical_association(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {**self.facts, "medical": True, "medical_person_association": "not_associated",
                 "images": [{"index": 1, "text": "Current Staff takes medication.", "sensitive": True}]}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result, _ = classify_word_images(self.settings, [medical, RULES[3]], LISTS,
                                              self.text, self.images)
        self.assertEqual(result["medical_person_association"], "uncertain")
        self.assertEqual(result["medical_uncertainties"][0]["reason"], "exact_listed_person_in_text")

    def test_image_rechecks_unnamed_person_without_clearing_image_safety(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        first = {**self.facts, "medical": True, "medical_person_association": "uncertain",
                 "medical_uncertainties": [{"scope": "medical_person_association",
                                            "reason": "unclear_person_identity", "person": None}],
                 "people_complete": False, "person_uncertainties": [
                     {"mention": "resident", "possible_reference_person": None, "reason": "unreadable_content"}],
                 "images": [{"index": 1, "text": "A resident takes medication.", "sensitive": True}]}
        second = {**first, "medical_person_association": "not_associated", "people_complete": True,
                  "medical_uncertainties": [], "person_uncertainties": [], "person_recheck": []}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]):
            facts, clear = recheck_person_matches(
                lambda candidates: classify_word_images(
                    self.settings, [medical, RULES[3]], LISTS, self.text, self.images,
                    recheck_people=candidates),
                lambda: None)
        self.assertEqual(facts["medical_person_association"], "uncertain")
        self.assertFalse(clear)

    def test_image_recheck_supplies_candidate_for_reassessment(self):
        response = {"status": "completed", "model": "test", "usage": {},
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts({
                        **self.facts, "people": ["Other Person"], "person_recheck": [
                            {"candidate": "Other Person", "resolution": "not_reference_person"}]}))}]}]}
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as send:
            facts = recheck_reference_people(self.settings, LISTS, ["jane example"],
                                             self.text, ["Other Person"], images=self.images)
        self.assertEqual(facts["person_recheck"], {"Other Person": "not_reference_person"})
        payload = json.loads(send.call_args.args[0].data)
        context = json.loads(payload["input"][0]["content"][0]["text"])
        self.assertEqual(context["unlisted_person_candidates"], ["Other Person"])

    def test_image_recheck_does_not_clear_initially_sensitive_image(self):
        first = {**self.facts, "people": ["Other Person"],
                 "images": [{"index": 1, "text": "Private text", "sensitive": True}]}
        second = {**self.facts, "person_recheck": [
            {"candidate": "Other Person", "resolution": "not_reference_person"}]}
        def response(facts):
            return io.BytesIO(json.dumps({"status": "completed", "model": "test", "usage": {},
                "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}).encode())
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[response(first), response(second)]):
            _, clear = recheck_person_matches(
                lambda candidates: classify_word_images(self.settings, RULES, LISTS, self.text,
                                                        self.images, recheck_people=candidates),
                lambda: None)
        self.assertFalse(clear)

    def test_follow_up_person_recheck_does_not_clear_sensitive_image(self):
        first = {**self.facts, "people": ["Other Person"],
                 "images": [{"index": 1, "text": "Other Person", "sensitive": True}]}
        uncertain = {"people_complete": False, "person_uncertainties": [{
            "mention": "Other Person", "possible_reference_person": None, "reason": "ambiguous_reference"}],
            "person_recheck": {"Other Person": "uncertain"}, "ai_confidence": 70}
        resolved = {"people_complete": True, "person_uncertainties": [],
                    "person_recheck": {"Other Person": "not_reference_person"}, "ai_confidence": 80}
        def encoded(body):
            return io.BytesIO(json.dumps({"status": "completed", "output": [{"content": [{
                "type": "output_text", "text": json.dumps(body)}]}]}).encode())
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", side_effect=[
                 encoded(model_response_facts(first)), encoded(uncertain), encoded(resolved)]):
            facts, clear = recheck_person_matches(
                lambda candidates: classify_word_images(self.settings, RULES, LISTS, self.text,
                                                        self.images, recheck_people=candidates),
                lambda: None)
        self.assertFalse(clear)
        self.assertIn("targeted recheck", facts["person_recheck_note"])

    def test_word_image_condition_uses_both_resident_lists(self):
        medical = {**RULES[2], "Review Condition": "Current or former resident associated"}
        facts = {**self.facts, "medical": True, "medical_resident_association": "associated"}
        response = {"status": "completed", "model": "test", "usage": {},
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as send:
            result, _ = classify_word_images(self.settings, [medical], LISTS, self.text, self.images)
        payload = json.loads(send.call_args.args[0].data)
        request = json.loads(payload["input"][0]["content"][0]["text"])
        self.assertEqual(request["resident_reference_people"], ["alex example", "current resident"])
        self.assertEqual(result["medical_resident_association"], "associated")

    def test_word_image_medical_person_condition_uses_all_four_lists(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {**self.facts, "medical": True, "medical_person_association": "associated"}
        response = {"status": "completed", "model": "test", "usage": {},
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as send:
            result, _ = classify_word_images(self.settings, [medical], LISTS, self.text, self.images)
        payload = json.loads(send.call_args.args[0].data)
        request = json.loads(payload["input"][0]["content"][0]["text"])
        self.assertEqual(request["medical_reference_people"],
                         ["alex example", "current resident", "current staff", "jane example"])
        self.assertEqual(result["medical_person_association"], "associated")

    def test_word_image_preserves_medical_uncertainty_details(self):
        medical = {**RULES[2], "Review Condition": "Current and former staff and residents"}
        facts = {**self.facts, "medical": True, "medical_person_association": "uncertain",
                 "medical_uncertainties": [{"scope": "medical_person_association",
                                            "reason": "unclear_person_identity", "person": "Current Staff"}]}
        response = {"status": "completed", "output": [{"content": [{
            "type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())):
            result, _ = classify_word_images(self.settings, [medical], LISTS, self.text, self.images)
        self.assertEqual(result["medical_uncertainties"], facts["medical_uncertainties"])

    def test_sensitive_uncertain_and_missing_results_do_not_clear(self):
        for value in (True, None):
            with self.subTest(value=value):
                facts = {**self.facts, "images": [{"index": 1, "text": "", "sensitive": value}]}
                result, clear = self.classify(facts)
                self.assertFalse(clear)
                self.assertIn("image 1", result["image_review_note"])
                self.assertIn("marked it sensitive" if value else "could not determine",
                              result["image_review_note"])
        with self.assertRaises(PocError):
            self.classify({**self.facts, "images": []})

    def test_missing_image_response_fields_are_explained_without_echoing_unexpected_content(self):
        facts = {**self.facts, "private unexpected content": "do not log this"}
        del facts["images"]
        with self.assertRaises(PocError) as caught:
            self.classify(facts)
        notes = str(caught.exception)
        self.assertIn("missing required fields: images", notes)
        self.assertIn("unexpected field count: 1", notes)
        self.assertNotIn("private unexpected content", notes)
        self.assertNotIn("do not log this", notes)

    def test_signed_context_requires_ai_signature_only_and_no_person_rule_match(self):
        image = {"index": 1, "text": "", "sensitive": True, "signature_only": True}
        cases = [
            (image, [True], [], True),
            (image, [False], [], False),
            ({**image, "signature_only": False}, [True], [], False),
            ({**image, "signature_only": None}, [True], [], False),
            ({**image, "sensitive": None}, [True], [], False),
            ({**image, "text": "Jane Example"}, [True], ["Jane Example"], False),
        ]
        for result, context, people, expected in cases:
            with self.subTest(result=result, context=context):
                facts = {**self.facts, "images": [result], "people": people}
                self.assertEqual(self.classify(facts, signature_context=context)[1], expected)

    def test_signature_exception_does_not_clear_another_sensitive_image(self):
        self.images = self.images * 2
        facts = {**self.facts, "images": [
            {"index": 1, "text": "", "sensitive": True, "signature_only": True},
            {"index": 2, "text": "Private information", "sensitive": True, "signature_only": False},
        ]}
        self.assertFalse(self.classify(facts, signature_context=[True, False])[1])

    def test_only_unique_image_in_signed_paragraph_has_signature_context(self):
        image = io.BytesIO()
        Image.new("RGB", (4, 4), "white").save(image, format="PNG")
        document = Document()
        document.add_paragraph("Signed: ").add_run().add_picture(io.BytesIO(image.getvalue()))
        output = io.BytesIO()
        document.save(output)
        _, images, contexts = extract_word_for_assessment(output.getvalue(), include_image_context=True)
        self.assertEqual(len(images), 1)
        self.assertEqual(contexts, [True])
        _, _, contexts = extract_word_for_assessment(self.data, include_image_context=True)
        self.assertEqual(contexts, [False])
        document.add_paragraph("Another use: ").add_run().add_picture(io.BytesIO(image.getvalue()))
        output = io.BytesIO()
        document.save(output)
        _, images, contexts = extract_word_for_assessment(output.getvalue(), include_image_context=True)
        self.assertEqual(len(images), 1)
        self.assertEqual(contexts, [False])

    def test_reference_person_in_image_is_not_cleared_even_if_model_calls_it_safe(self):
        facts = {**self.facts,
                 "images": [{"index": 1, "text": "Jane Example", "sensitive": False}],
                 "people": ["Jane Example"]}
        self.assertFalse(self.classify(facts)[1])

    def test_image_and_first_name_assessment_share_one_request(self):
        facts = {**self.facts, "people": ["Jane Example"], "first_name_assessments": [
            {"first_name": "jane", "assessment": "all_target"}]}
        response = {"status": "completed", "model": "test", "usage": {},
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(model_response_facts(facts))}]}]}
        context = {"candidates": [{"first_name": "jane", "reference_people": ["jane example"]}],
                   "paragraphs": "Jane Example attended. Jane spoke."}
        with patch.dict("os.environ", {"WORD_IMAGE_TEST_KEY": "test"}), \
             patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as send:
            _, clear, assessments = classify_word_images(
                self.settings, RULES, LISTS, self.text, self.images, word_name_context=context)
        self.assertTrue(clear)
        self.assertEqual(assessments, facts["first_name_assessments"])
        self.assertIn(b"first_name_assessments", send.call_args.args[0].data)

    def test_image_reported_person_without_exact_match_identifies_the_person(self):
        facts = {**self.facts, "people": ["Jane Example"]}
        with self.assertRaises(PocError) as caught:
            self.classify(facts)
        self.assertEqual(caught.exception.field, "model people without exact text match")
        self.assertEqual(caught.exception.people, ["jane example"])

    def test_conflicting_existing_person_diagnostic_is_kept_as_ambiguous(self):
        facts = {**self.facts, "existing_staff_matches": ["Current Staff"],
                 "existing_ambiguous": ["Current Staff"]}
        result, _ = self.classify(facts)
        assessment = result["existing_assessment"]
        self.assertEqual(assessment["existing_staff_matches"], [])
        self.assertEqual(assessment["existing_ambiguous"], ["current staff"])
        self.assertEqual(assessment["existing_conflicting"], ["current staff"])

    def test_image_incomplete_person_diagnostic_uses_transcribed_text(self):
        facts = {**self.facts, "people_complete": False, "images": [
            {"index": 1, "text": "Jane", "sensitive": True}],
            "person_uncertainties": [{"mention": "Jane", "possible_reference_person": "Jane Example",
                                       "reason": "possible_alias"}]}
        with self.assertRaises(PocError) as caught:
            self.classify(facts)
        notes = person_match_notes(caught.exception)
        self.assertIn('"mention": "Jane"', notes)
        self.assertIn('"reason": "possible_alias"', notes)

    def test_broken_relationship_and_unreadable_image_are_rejected(self):
        broken = replace_part(self.data, "word/_rels/document.xml.rels",
                              lambda content: content.replace(b"media/image1.png", b"missing.png"))
        with self.assertRaises(IncompleteContent):
            extract_word_for_assessment(broken)
        corrupt = replace_part(self.data, "word/media/image1.png", lambda _: b"\xff\xd8\xff")
        with self.assertRaises(IncompleteContent):
            extract_word_for_assessment(corrupt)

    def test_external_relationship_and_embedded_object_are_rejected(self):
        external = replace_part(self.data, "word/_rels/document.xml.rels",
                                lambda content: content.replace(
                                    b'Target="media/image1.png"',
                                    b'Target="https://example.invalid/image.png" TargetMode="External"'))
        with self.assertRaises(IncompleteContent):
            extract_word_for_assessment(external)
        out = io.BytesIO(self.data)
        with ZipFile(out, "a") as archive:
            archive.writestr("word/embeddings/object.bin", b"object")
        with self.assertRaises(IncompleteContent):
            extract_word_for_assessment(out.getvalue())

    def test_hyperlink_is_read_as_text_without_suppressing_image_assessment(self):
        data = replace_part(self.data, "word/_rels/document.xml.rels",
                            lambda content: content.replace(
                                b"</Relationships>",
                                b'<Relationship Id="hyperlink-test" '
                                b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
                                b'Target="https://example.invalid/Jane%20Example" TargetMode="External"/>'
                                b"</Relationships>"))
        text, images = extract_word_for_assessment(data)
        self.assertIn("https://example.invalid/Jane Example", text)
        self.assertEqual(len(images), 1)

    def test_too_many_images_are_rejected(self):
        out = io.BytesIO(self.data)
        with ZipFile(out, "a") as archive:
            for index in range(2, 22):
                archive.writestr(f"word/media/image{index}.png", self.images[0][1])
        with self.assertRaisesRegex(IncompleteContent, "too many images"):
            extract_word_for_assessment(out.getvalue())


if __name__ == "__main__":
    unittest.main()
