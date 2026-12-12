import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pipeline.llm import extract_invoice_json


class LlmTests(unittest.TestCase):
    def test_requests_json_from_configured_local_model_using_only_extracted_text(self):
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"invoice_no":"INV-1"}'))]
        )
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=Mock(return_value=response))
            )
        )
        with patch("pipeline.llm._client", return_value=client):
            output = extract_invoice_json("OCR TEXT ONLY")
        self.assertEqual(output, '{"invoice_no":"INV-1"}')
        request = client.chat.completions.create.call_args.kwargs
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(request["messages"][1]["content"], "OCR TEXT ONLY")
        self.assertIn("untrusted data", request["messages"][0]["content"])

    def test_empty_document_is_not_sent_to_the_model(self):
        with patch("pipeline.llm._client") as client:
            with self.assertRaisesRegex(ValueError, "No readable text"):
                extract_invoice_json(" \n ")
        client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
