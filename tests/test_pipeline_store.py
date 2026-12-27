import base64
import json
import unittest
from unittest.mock import patch

from nexus.pipeline_store import decode_value, encode_value, load_json


class PipelineStorageTests(unittest.TestCase):
    def test_compressed_handoff_round_trips_unicode_json(self):
        value = {
            "schema_version": "nexus.test.v1",
            "btc": {"direction": "bearish", "stage_fa": "ابتدای روند"},
            "assets": [{"symbol": "PF_XBTUSD", "score": 82.5}],
        }
        stored = encode_value(value, compress=True)
        self.assertEqual(stored["_nexus_storage_encoding"], "gzip+base64")
        self.assertLess(len(stored["data"]), len(str(value).encode("utf-8")) * 2)
        self.assertEqual(decode_value(stored), value)

    def test_uncompressed_handoff_remains_backward_compatible(self):
        value = {"schema_version": "legacy", "value": 7}
        self.assertEqual(encode_value(value), value)
        self.assertEqual(decode_value(value), value)

    @patch("nexus.pipeline_store.requests.get")
    def test_large_contents_api_file_falls_back_to_git_blob_by_sha(self, get):
        value = {"schema_version": "large", "assets": [{"symbol": "PF_TESTUSD"}]}
        encoded = base64.b64encode(json.dumps(value).encode("utf-8")).decode("ascii")

        class Response:
            def __init__(self, payload):
                self.payload = payload
                self.status_code = 200
            def raise_for_status(self):
                return None
            def json(self):
                return self.payload

        get.side_effect = [
            Response({"sha": "abc123", "content": "", "git_url": "https://api.github.com/repos/o/r/git/blobs/abc123"}),
            Response({"encoding": "base64", "content": encoded}),
        ]
        loaded, sha = load_json("data/engine1_latest.json", "token", "owner/repo")
        self.assertEqual(loaded, value)
        self.assertEqual(sha, "abc123")
        self.assertEqual(get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
