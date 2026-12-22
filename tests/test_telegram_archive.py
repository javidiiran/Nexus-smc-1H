import json
import unittest
from unittest.mock import patch, Mock

from nexus.telegram_archive import archive_telegram_delivery


class TelegramArchiveTests(unittest.TestCase):
    @patch("nexus.telegram_archive.requests.put")
    def test_archives_successfully_delivered_text_message(self, put):
        put.return_value.status_code = 201
        put.return_value.raise_for_status.return_value = None
        with patch.dict("os.environ", {
            "GITHUB_TOKEN": "token",
            "GITHUB_REPOSITORY": "owner/repo",
        }):
            self.assertTrue(archive_telegram_delivery(
                kind="text",
                text="NEXUS test report",
                telegram_result={"message_id": 41, "date": 1797500000, "chat": {"id": 7}},
                source="unit_test",
            ))
        self.assertEqual(put.call_count, 1)
        request = put.call_args.kwargs
        self.assertIn("/contents/data/telegram_archive/", put.call_args.args[0])
        self.assertTrue(put.call_args.args[0].endswith(".json"))
        saved = json.loads(__import__("base64").b64decode(request["json"]["content"]))
        self.assertEqual(saved["text"], "NEXUS test report")
        self.assertEqual(saved["telegram_message_id"], 41)
        self.assertEqual(saved["telegram_chat_id"], 7)
        self.assertIsNone(saved["image_path"])

    @patch("nexus.telegram_archive.requests.put")
    def test_archives_original_photo_and_metadata(self, put):
        put.return_value.status_code = 201
        put.return_value.raise_for_status.return_value = None
        with patch.dict("os.environ", {
            "GITHUB_TOKEN": "token",
            "GITHUB_REPOSITORY": "owner/repo",
        }):
            self.assertTrue(archive_telegram_delivery(
                kind="photo", caption="PF_XBTUSD", image_bytes=b"original-png",
                image_name="PF_XBTUSD.png",
                telegram_result={"message_id": 42, "chat": {"id": 7}},
            ))
        self.assertEqual(put.call_count, 2)
        image_request, metadata_request = [call.kwargs["json"] for call in put.call_args_list]
        self.assertEqual(__import__("base64").b64decode(image_request["content"]), b"original-png")
        metadata = json.loads(__import__("base64").b64decode(metadata_request["content"]))
        self.assertTrue(metadata["image_path"].endswith(".image.PF_XBTUSD.png"))
        self.assertEqual(metadata["caption"], "PF_XBTUSD")

    @patch("nexus.telegram_archive.requests.put", side_effect=RuntimeError("storage unavailable"))
    def test_archive_failure_does_not_raise_to_sender(self, put):
        with patch.dict("os.environ", {
            "GITHUB_TOKEN": "token",
            "GITHUB_REPOSITORY": "owner/repo",
        }):
            self.assertFalse(archive_telegram_delivery(kind="text", text="delivered already"))


if __name__ == "__main__":
    unittest.main()
