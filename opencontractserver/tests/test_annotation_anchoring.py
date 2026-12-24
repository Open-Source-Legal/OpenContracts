from django.test import SimpleTestCase

from opencontractserver.utils.annotation_anchoring import (
    anchor_annotations,
    legacy_annotation_to_dumb_anchor,
)


def _tok(x, text, y=10, w=None, h=12):
    return {
        "x": x,
        "y": y,
        "width": w if w is not None else len(text) * 8,
        "height": h,
        "text": text,
    }


def _page(tokens, index=0):
    return {"page": {"width": 600, "height": 800, "index": index}, "tokens": tokens}


class AnchorPdfTests(SimpleTestCase):

    def test_split_percentage_still_anchors(self):
        tokens = [_tok(i * 35, word) for i, word in enumerate(["Interest", "30", "%"])]
        ann = {"id": "r", "label": "rate", "page": 0, "rawText": "Interest 30%"}
        out, _ = anchor_annotations(
            [ann], is_pdf=True, pawls=[_page(tokens)], content=""
        )
        self.assertEqual(len(out), 1)

    def test_changed_payment_amount_cannot_win_by_geometry(self):
        tokens = [
            _tok(10, "Pay"),
            _tok(50, "$1,000"),
            _tok(10, "Pay", y=60),
            _tok(50, "$9,000", y=60),
        ]
        ann = {
            "id": "p",
            "label": "payment",
            "page": 0,
            "rawText": "Pay $9,000",
            "bbox": {"left": 0, "right": 150, "top": 0, "bottom": 25},
        }
        out, _ = anchor_annotations(
            [ann], is_pdf=True, pawls=[_page(tokens)], content=""
        )
        refs = out[0]["annotation_json"]["0"]["tokensJsons"]
        self.assertEqual([r["tokenIndex"] for r in refs], [2, 3])

    def test_fuzzy_fallback_does_not_substitute_a_deadline(self):
        ann = {
            "id": "d",
            "label": "deadline",
            "page": 0,
            "rawText": "Due within 30 days",
        }
        tokens = [
            _tok(i * 50, word) for i, word in enumerate("Due within 60 days".split())
        ]
        out, report = anchor_annotations(
            [ann], is_pdf=True, pawls=[_page(tokens)], content=""
        )
        self.assertEqual(out, [])
        self.assertTrue(report[0]["dropped"])

    # -- numbers that differ without having changed ------------------------

    @staticmethod
    def _lines(*lines):
        """Tokens for ``lines``, each on its own row; also each row's indices."""
        tokens: list[dict] = []
        rows: list[list[int]] = []
        for row, line in enumerate(lines):
            x, first = 10, len(tokens)
            for word in line.split():
                tokens.append(_tok(x, word, y=10 + row * 20))
                x += len(word) * 8 + 4
            rows.append(list(range(first, len(tokens))))
        return tokens, rows

    @staticmethod
    def _box(tokens, indices):
        """``[top, left, right, bottom]`` around tokens, as the exporter writes it."""
        picked = [tokens[i] for i in indices]
        return [
            min(t["y"] for t in picked),
            min(t["x"] for t in picked),
            max(t["x"] + t["width"] for t in picked),
            max(t["y"] + t["height"] for t in picked),
        ]

    def _anchor_export(self, raw, pages, boxes):
        """Re-anchor a compact-v2 export annotation; return its indices by page."""
        ann = {
            "id": "a",
            "annotationLabel": "clause",
            "rawText": raw,
            "annotation_json": {
                "v": 2,
                "p": {str(page): {"b": box, "t": ""} for page, box in boxes.items()},
            },
        }
        out, report = anchor_annotations(
            [ann],
            is_pdf=True,
            pawls=[_page(tokens, i) for i, tokens in enumerate(pages)],
            content="",
        )
        self.assertEqual(report[0]["dropped"], not out)
        return {
            page: [t["tokenIndex"] for t in single["tokensJsons"]]
            for page, single in (out[0]["annotation_json"] if out else {}).items()
        }

    def test_clause_over_a_page_break_keeps_its_box(self):
        """An export stores the whole clause's text for every page, so each page
        is compared with numbers that are printed on the other one."""
        for name, first_line in [
            ("number on the next page", "Rent of $9,000 is payable monthly in advance"),
            ("clause number in the box", "4.2 Rent is payable monthly in advance"),
            ("both", "4.2 Rent of $9,000 is payable monthly in advance"),
        ]:
            with self.subTest(name):
                one, (top, bottom) = self._lines(first_line, "to the Landlord")
                two, (rest,) = self._lines("within 30 days")
                raw = (
                    first_line.removeprefix("4.2 ") + " to the Landlord within 30 days"
                )
                anchored = self._anchor_export(
                    raw,
                    [one, two],
                    {0: self._box(one, top + bottom), 1: self._box(two, rest)},
                )
                self.assertEqual(anchored["0"], top + bottom)

    def test_clause_number_in_the_box_does_not_move_the_annotation(self):
        """The box around a wrapped selection also covers what precedes it on
        its first line. The same sentence appears earlier on the page."""
        tokens, (earlier, _gap, first, second) = self._lines(
            "Rent is payable monthly in advance to the Landlord",
            "Other terms",
            "4.2 Rent is payable monthly in",
            "advance to the Landlord",
        )
        anchored = self._anchor_export(
            "Rent is payable monthly in advance to the Landlord",
            [tokens],
            {0: self._box(tokens, first + second)},
        )
        self.assertEqual(anchored, {"0": first + second})
        self.assertFalse(set(earlier) & set(anchored["0"]))

    def test_sentence_end_before_a_number_is_not_a_decimal_point(self):
        """ "4. 30 days" is a clause number and a deadline, not 4.30."""
        tokens, (earlier, clause, year) = self._lines(
            "30 days after notice the Tenant shall vacate the premises",
            "4. 30 days after notice the Tenant shall vacate the premises",
            "Notice is due by December 31, 2024. 5 Term",
        )
        for raw, row in [
            ("30 days after notice the Tenant shall vacate the premises", clause),
            ("Notice is due by December 31, 2024.", year),
        ]:
            with self.subTest(raw=raw):
                anchored = self._anchor_export(
                    raw, [tokens], {0: self._box(tokens, row)}
                )
                self.assertEqual(anchored, {"0": row})

    def test_number_split_by_the_tokenizer_is_still_one_number(self):
        for printed, raw, kept in [
            ("Pay $10. 50 on demand", "Pay $10.50 on demand", True),
            ("Pay $1, 000 on demand", "Pay $1,000 on demand", True),
            ("4. Pay $1, 000 on demand", "Pay $1,000 on demand", True),
            ("Pay $1, 500 on demand", "Pay $1 on demand", False),
            ("Pay $1, 500 on demand", "Pay $1,000 on demand", False),
            ("Pay $10. 75 on demand", "Pay $10.50 on demand", False),
        ]:
            for boxed in (True, False):
                with self.subTest(printed=printed, raw=raw, boxed=boxed):
                    tokens, (row,) = self._lines(printed)
                    ann = {"id": "p", "label": "pay", "page": 0, "rawText": raw}
                    if boxed:
                        top, left, right, bottom = self._box(tokens, row)
                        ann["bbox"] = dict(
                            top=top, left=left, right=right, bottom=bottom
                        )
                    out, _ = anchor_annotations(
                        [ann], is_pdf=True, pawls=[_page(tokens)], content=""
                    )
                    self.assertEqual(bool(out), kept)

    def test_page_number_is_not_compared_with_the_text_of_the_next_page(self):
        """Only one of the two numbers belongs to the clause: the other is a
        footnote marker or page number caught in the box."""
        clause = "Rent is payable monthly in advance to the Landlord without set-off"
        for name, one, two, raw in [
            ("footnote", f"{clause} 12", "within 30 days", f"{clause} within 30 days"),
            ("footer", f"{clause} Page 12", "in 30 days", f"{clause} in 30 days"),
            ("header", "30 days later", f"12 {clause}", f"30 days later {clause}"),
        ]:
            with self.subTest(name):
                pages = [self._lines(one), self._lines(two)]
                long = 1 if name == "header" else 0
                anchored = self._anchor_export(
                    raw,
                    [tokens for tokens, _rows in pages],
                    {
                        i: self._box(tokens, rows[0])
                        for i, (tokens, rows) in enumerate(pages)
                    },
                )
                self.assertEqual(anchored[str(long)], pages[long][1][0])

    def test_changed_amount_is_refused_without_a_shared_word_beside_it(self):
        for raw, stale in [
            ("$9,000", "$1,000"),
            ("Year one $9,000", "Year two $8,000"),
        ]:
            with self.subTest(raw=raw):
                tokens, (other, wanted) = self._lines(stale, raw)
                anchored = self._anchor_export(
                    raw, [tokens], {0: self._box(tokens, other)}
                )
                self.assertEqual(anchored, {"0": wanted})

    def test_stale_box_on_the_neighbouring_table_row_is_refused(self):
        """The rows share a figure ("60"), so finding it in both is not enough."""
        tokens, (wanted, neighbour) = self._lines(
            "30 to 60 days overdue 5%", "60 to 90 days overdue 10%"
        )
        anchored = self._anchor_export(
            "30 to 60 days overdue 5%", [tokens], {0: self._box(tokens, neighbour)}
        )
        self.assertEqual(anchored, {"0": wanted})

    def test_dash_style_is_not_a_changed_number(self):
        for printed in ("2024-2025", "2024\u20132025", "2024\u20112025"):
            with self.subTest(printed=printed):
                tokens, (row,) = self._lines(f"Budget for {printed} season")
                ann = {
                    "id": "s",
                    "label": "season",
                    "page": 0,
                    "rawText": "Budget for 2024-2025 season",
                }
                out, _ = anchor_annotations(
                    [ann], is_pdf=True, pawls=[_page(tokens)], content=""
                )
                refs = out[0]["annotation_json"]["0"]["tokensJsons"]
                self.assertEqual([r["tokenIndex"] for r in refs], row)

    def setUp(self):
        self.pawls = [
            _page([_tok(10, "CHAPTER"), _tok(90, "1"), _tok(10, "Body", y=40)])
        ]

    def test_bbox_anchors_to_tokens(self):
        anns = [
            {
                "id": "a1",
                "label": "OC_SECTION",
                "rawText": "CHAPTER 1",
                "page": 0,
                "bbox": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                "parent_id": None,
            }
        ]
        out, report = anchor_annotations(
            anns, is_pdf=True, pawls=self.pawls, content=""
        )
        self.assertEqual(len(out), 1)
        a = out[0]
        self.assertEqual(a["annotation_type"], "TOKEN_LABEL")
        self.assertEqual(a["annotationLabel"], "OC_SECTION")
        idxs = [t["tokenIndex"] for t in a["annotation_json"]["0"]["tokensJsons"]]
        self.assertEqual(idxs, [0, 1])
        self.assertFalse(any(r["dropped"] for r in report))

    def test_bbox_miss_falls_back_to_text(self):
        anns = [
            {
                "id": "a1",
                "label": "OC_SECTION",
                "rawText": "CHAPTER 1",
                "page": 0,
                "bbox": {"left": 500, "top": 500, "right": 510, "bottom": 510},
                "parent_id": None,
            }
        ]
        out, report = anchor_annotations(
            anns, is_pdf=True, pawls=self.pawls, content=""
        )
        idxs = [t["tokenIndex"] for t in out[0]["annotation_json"]["0"]["tokensJsons"]]
        self.assertEqual(idxs, [0, 1])

    def test_unanchorable_pdf_is_dropped_and_reported(self):
        anns = [
            {
                "id": "z",
                "label": "OC_SECTION",
                "rawText": "NOTHING HERE",
                "page": 0,
                "bbox": {"left": 500, "top": 500, "right": 510, "bottom": 510},
                "parent_id": None,
            }
        ]
        out, report = anchor_annotations(
            anns, is_pdf=True, pawls=self.pawls, content=""
        )
        self.assertEqual(out, [])
        self.assertTrue(report[0]["dropped"])

    def test_parent_id_passes_through(self):
        anns = [
            {
                "id": "root",
                "label": "OC_SECTION",
                "rawText": "CHAPTER 1",
                "page": 0,
                "bbox": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                "parent_id": None,
            },
            {
                "id": "child",
                "label": "OC_SECTION",
                "rawText": "Body",
                "page": 0,
                "bbox": {"left": 8, "top": 38, "right": 60, "bottom": 54},
                "parent_id": "root",
            },
        ]
        out, _ = anchor_annotations(anns, is_pdf=True, pawls=self.pawls, content="")
        child = [a for a in out if a["id"] == "child"][0]
        self.assertEqual(child["parent_id"], "root")


class AnchorTextTests(SimpleTestCase):
    CONTENT = "Intro. “Person” means any individual. Tail."

    def test_rawtext_refind_produces_span(self):
        anns = [
            {
                "id": "d1",
                "label": "DEFINITION",
                "rawText": "“Person” means any individual.",
                "start": 0,
                "end": 5,
                "parent_id": None,
            }
        ]
        out, report = anchor_annotations(
            anns, is_pdf=False, pawls=[], content=self.CONTENT
        )
        a = out[0]
        self.assertEqual(a["annotation_type"], "SPAN_LABEL")
        s, e = a["annotation_json"]["start"], a["annotation_json"]["end"]
        self.assertEqual(self.CONTENT[s:e], "“Person” means any individual.")
        self.assertEqual(a["annotation_json"]["text"], self.CONTENT[s:e])

    def test_repeated_text_disambiguated_by_hint(self):
        content = "term here. ... term here."
        anns = [
            {
                "id": "d",
                "label": "X",
                "rawText": "term here.",
                "start": 15,
                "end": 25,
                "parent_id": None,
            }
        ]
        out, _ = anchor_annotations(anns, is_pdf=False, pawls=[], content=content)
        s = out[0]["annotation_json"]["start"]
        self.assertEqual(s, content.rindex("term here."))

    def test_text_not_found_dropped(self):
        anns = [
            {
                "id": "d",
                "label": "X",
                "rawText": "absent",
                "start": 0,
                "end": 1,
                "parent_id": None,
            }
        ]
        out, report = anchor_annotations(
            anns, is_pdf=False, pawls=[], content=self.CONTENT
        )
        self.assertEqual(out, [])
        self.assertTrue(report[0]["dropped"])

    def test_null_rawtext_does_not_abort_batch(self):
        # A malformed annotation with rawText=None must be dropped+reported,
        # NOT raise and abort the whole batch (the report line used to do
        # ``None[:80]``). A valid annotation after it must still be anchored.
        anns: list[dict] = [
            {
                "id": "bad",
                "label": "X",
                "rawText": None,
                "start": 0,
                "end": 1,
                "parent_id": None,
            },
            {
                "id": "ok",
                "label": "X",
                "rawText": "Tail.",
                "start": 0,
                "end": 1,
                "parent_id": None,
            },
        ]
        out, report = anchor_annotations(
            anns, is_pdf=False, pawls=[], content=self.CONTENT
        )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "ok")
        self.assertTrue(report[0]["dropped"])
        self.assertFalse(report[1]["dropped"])


class LegacyFormatAdapterTests(SimpleTestCase):
    """The deferred pipeline accepts OLD-format annotations (baked
    ``annotation_json`` / ``tokensJsons``): the adapter drops the indices and
    ``anchor_annotations`` re-derives them from bbox + rawText."""

    def setUp(self):
        # Page 0: "CHAPTER 1", page 1: "SECTION 2".
        self.pawls = [
            _page([_tok(10, "CHAPTER"), _tok(90, "1")], index=0),
            _page([_tok(10, "SECTION"), _tok(90, "2")], index=1),
        ]

    def test_legacy_pdf_reanchors_ignoring_stale_tokensjsons(self):
        legacy = [
            {
                "id": 7,
                "annotationLabel": "OC_SECTION",
                "rawText": "CHAPTER 1",
                "page": 0,
                "parent_id": None,
                "annotation_json": {
                    "0": {
                        "bounds": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                        # Deliberately WRONG indices — must be ignored.
                        "tokensJsons": [{"pageIndex": 0, "tokenIndex": 99}],
                        "rawText": "CHAPTER 1",
                    }
                },
            }
        ]
        out, report = anchor_annotations(
            legacy, is_pdf=True, pawls=self.pawls, content=""
        )
        self.assertEqual(len(out), 1)
        a = out[0]
        self.assertEqual(a["annotationLabel"], "OC_SECTION")
        idxs = [t["tokenIndex"] for t in a["annotation_json"]["0"]["tokensJsons"]]
        self.assertEqual(idxs, [0, 1])  # re-derived, not the stale [99]
        self.assertFalse(any(r["dropped"] for r in report))

    def test_legacy_multipage_pdf_anchors_each_page(self):
        legacy = [
            {
                "id": 1,
                "annotationLabel": "OC_SECTION",
                "rawText": "CHAPTER 1 SECTION 2",
                "page": 0,
                "parent_id": None,
                "annotation_json": {
                    "0": {
                        "bounds": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                        "tokensJsons": [],
                        "rawText": "CHAPTER 1",
                    },
                    "1": {
                        "bounds": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                        "tokensJsons": [],
                        "rawText": "SECTION 2",
                    },
                },
            }
        ]
        out, _ = anchor_annotations(legacy, is_pdf=True, pawls=self.pawls, content="")
        self.assertEqual(len(out), 1)
        aj = out[0]["annotation_json"]
        self.assertIn("0", aj)
        self.assertIn("1", aj)
        self.assertEqual([t["tokenIndex"] for t in aj["1"]["tokensJsons"]], [0, 1])

    def test_legacy_span_reanchors(self):
        content = "Intro. “Person” means any individual. Tail."
        legacy = [
            {
                "id": "d1",
                "annotationLabel": "DEFINITION",
                "rawText": "“Person” means any individual.",
                "page": 0,
                "parent_id": None,
                "annotation_json": {
                    "start": 0,
                    "end": 5,
                    "text": "“Person” means any individual.",
                },
            }
        ]
        out, report = anchor_annotations(
            legacy, is_pdf=False, pawls=[], content=content
        )
        self.assertEqual(len(out), 1)
        s, e = out[0]["annotation_json"]["start"], out[0]["annotation_json"]["end"]
        self.assertEqual(content[s:e], "“Person” means any individual.")
        self.assertFalse(any(r["dropped"] for r in report))

    def test_legacy_structural_is_skipped_and_reported(self):
        legacy = [
            {
                "id": 1,
                "annotationLabel": "OC_SECTION",
                "rawText": "CHAPTER 1",
                "page": 0,
                "structural": True,
                "parent_id": None,
                "annotation_json": {
                    "0": {
                        "bounds": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                        "tokensJsons": [],
                        "rawText": "CHAPTER 1",
                    }
                },
            }
        ]
        out, report = anchor_annotations(
            legacy, is_pdf=True, pawls=self.pawls, content=""
        )
        self.assertEqual(out, [])
        self.assertTrue(report[0]["dropped"])
        # Direct adapter call also returns None for structural.
        self.assertIsNone(legacy_annotation_to_dumb_anchor(legacy[0], is_pdf=True))


class MetadataPassthroughTests(SimpleTestCase):
    """``link_url`` (OC_URL target) and ``data`` (e.g. geocoded payload) are
    not part of the anchor geometry, so the re-anchor must carry them verbatim
    onto the anchored dict — otherwise bulk import silently strips them."""

    def setUp(self):
        self.pawls = [_page([_tok(10, "CHAPTER"), _tok(90, "1")])]

    def test_pdf_carries_link_url_and_data(self):
        geo = {"canonical_name": "France", "lat": 46.0, "lng": 2.0, "geocoded": True}
        anns = [
            {
                "id": "u1",
                "label": "OC_URL",
                "rawText": "CHAPTER 1",
                "page": 0,
                "bbox": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                "link_url": "https://example.com/ref",
                "data": geo,
                "parent_id": None,
            }
        ]
        out, _ = anchor_annotations(anns, is_pdf=True, pawls=self.pawls, content="")
        self.assertEqual(out[0]["link_url"], "https://example.com/ref")
        self.assertEqual(out[0]["data"], geo)

    def test_text_carries_link_url_and_data(self):
        content = "Intro. PARIS is here. Tail."
        geo = {"canonical_name": "Paris", "lat": 48.85, "lng": 2.35, "geocoded": True}
        anns = [
            {
                "id": "c1",
                "label": "OC_CITY",
                "rawText": "PARIS",
                "start": 0,
                "end": 5,
                "data": geo,
                "parent_id": None,
            }
        ]
        out, _ = anchor_annotations(anns, is_pdf=False, pawls=[], content=content)
        self.assertEqual(out[0]["data"], geo)
        # No link_url supplied -> key is absent (column stays NULL), not None.
        self.assertNotIn("link_url", out[0])

    def test_absent_metadata_keys_stay_absent(self):
        anns = [
            {
                "id": "a1",
                "label": "OC_SECTION",
                "rawText": "CHAPTER 1",
                "page": 0,
                "bbox": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                "parent_id": None,
            }
        ]
        out, _ = anchor_annotations(anns, is_pdf=True, pawls=self.pawls, content="")
        self.assertNotIn("link_url", out[0])
        self.assertNotIn("data", out[0])

    def test_legacy_adapter_carries_link_url(self):
        legacy = [
            {
                "id": 7,
                "annotationLabel": "OC_URL",
                "rawText": "CHAPTER 1",
                "page": 0,
                "parent_id": None,
                "link_url": "https://example.com/legacy",
                "annotation_json": {
                    "0": {
                        "bounds": {"left": 8, "top": 8, "right": 130, "bottom": 24},
                        "tokensJsons": [{"pageIndex": 0, "tokenIndex": 99}],
                        "rawText": "CHAPTER 1",
                    }
                },
            }
        ]
        out, _ = anchor_annotations(legacy, is_pdf=True, pawls=self.pawls, content="")
        self.assertEqual(out[0]["link_url"], "https://example.com/legacy")
