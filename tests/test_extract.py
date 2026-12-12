import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from pipeline.extract import extract_text


class ExtractTests(unittest.TestCase):
    def test_scanned_page_uses_ocr_but_text_page_does_not(self):
        sample = Path(__file__).resolve().parent.parent / "data" / "invoices" / "sample.png"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mixed.pdf"
            document = canvas.Canvas(str(path))
            document.drawString(50, 750, "TEXT PAGE")
            document.showPage()
            document.drawImage(ImageReader(str(sample)), 0, 0, width=500, height=700)
            document.save()

            result = [([[0, 0], [20, 0], [20, 10], [0, 10]], "SCANNED", 0.9)]
            with patch("pipeline.extract.ocr", return_value=(result, None)) as ocr:
                extracted = extract_text(path)
            self.assertIn("TEXT PAGE", extracted)
            self.assertIn("SCANNED", extracted)
            self.assertLess(extracted.index("TEXT PAGE"), extracted.index("SCANNED"))
            self.assertEqual(ocr.call_count, 1)
            self.assertEqual(ocr.call_args.args[0].shape[2], 3)


if __name__ == "__main__":
    unittest.main()
