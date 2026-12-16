"""The card-marker gate must survive OCR losing the spaces between words.

_looks_like_aadhaar_card runs as a hard gate at the top of verdict_from_ocr_text: fail it and
the Verhoeff-valid number on the card is never even extracted. So a false negative here costs a
candidate a verification they had earned, and sends them to manual review for nothing.

The strings below are not invented. 'Governmentof India' and 'Uniqueldentification' are the
literal output of our own local OCR engine on a clean 300dpi render of the standard card layout;
'issued:01/04/2012' is real production OCR text already recorded in _extract_dob's docstring.
"""

from django.test import SimpleTestCase

from api.services.aadhaar import _looks_like_aadhaar_card


class CardMarkerWhitespaceTests(SimpleTestCase):
    def test_accepts_header_with_the_space_dropped(self):
        """The exact string our OCR produced, which the old substring check rejected."""
        text = ('Governmentof India Asha Rao DOB:14/03/1998 Female/ 2345 6789 0124 '
                'Uniqueldentification Authority of India')
        self.assertTrue(_looks_like_aadhaar_card(text))

    def test_accepts_a_space_inserted_inside_the_word(self):
        """The opposite OCR error. Stripping whitespace absorbs both directions."""
        self.assertTrue(_looks_like_aadhaar_card('AADH AAR 2345 6789 0124'))
        self.assertTrue(_looks_like_aadhaar_card('U I D A I'))

    def test_accepts_the_ordinary_well_spaced_forms(self):
        """The fix must not cost us anything that already worked."""
        for text in ('Government of India',
                     'GOVERNMENT OF INDIA',
                     'Unique Identification Authority of India',
                     'Aadhaar', 'aadhar', 'UIDAI'):
            with self.subTest(text=text):
                self.assertTrue(_looks_like_aadhaar_card(text))

    def test_accepts_newline_separated_header(self):
        """OCR engines emit line breaks, not spaces, between layout blocks."""
        self.assertTrue(_looks_like_aadhaar_card('Government\nof\nIndia'))

    def test_still_rejects_a_document_with_no_marker(self):
        """The gate's whole purpose: a passing 12-digit number is not enough on its own.

        2345 6789 0124 is Verhoeff-valid, so without this gate a PAN card or any other document
        carrying a lucky 12-digit run would be accepted as an Aadhaar.
        """
        self.assertFalse(_looks_like_aadhaar_card(
            'INCOME TAX DEPARTMENT Permanent Account Number 2345 6789 0124'))
        self.assertFalse(_looks_like_aadhaar_card('Driving Licence 2345 6789 0124'))
        self.assertFalse(_looks_like_aadhaar_card(''))

    def test_squashing_does_not_invent_a_marker_across_unrelated_words(self):
        """Stripping whitespace is more lenient; make sure it is not absurdly so.

        The risk of removing every space is that two innocent adjacent words fuse into a marker.
        'Aadh' and 'aar' fusing is the behaviour we WANT; this pins that we are not matching on
        something as short as a stray 'a' plus 'adhar' appearing in unrelated running text.
        """
        self.assertFalse(_looks_like_aadhaar_card('Issued by the Regional Transport Office'))
        self.assertFalse(_looks_like_aadhaar_card('Name: Aadarsh Kumar  Place: India'))
