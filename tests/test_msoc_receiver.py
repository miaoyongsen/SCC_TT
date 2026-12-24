"""MSOC receiver accepts varying payload schemas without external calls."""
import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main


class ReceiverTests(unittest.TestCase):
    def test_receipt_log_matches_commit_and_rejections(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(main, "DB_PATH", Path(directory) / "webhook.db"), \
             patch.object(main, "WEBHOOK_TOKEN", "test-only"), \
             patch.object(main, "write_queue", asyncio.Queue(maxsize=10)), \
             TestClient(main.app) as client, self.assertLogs(main.msoc_logger) as logs:
            url = "/scc_msoc/log"
            headers = {"Authorization": "Bearer test-only"}
            denied = client.post(url, content=b"private")
            invalid = client.post(url, content=b"private", headers=headers)
            body = {"ticket_identifier": "300-123", "logdata": "private"}
            ok = client.post(url, json=body, headers=headers)
            with patch.object(main, "persist_batch", side_effect=sqlite3.OperationalError("database is locked")):
                failed = client.post(url, json=body, headers=headers)
        for response, status, expected in [
            (denied, 401, "invalid bearer token"), (invalid, 400, "invalid JSON"),
            (ok, 200, " id=1"), (failed, 503, "database is locked"),
        ]:
            self.assertEqual(response.status_code, status)
            lines = [line for line in logs.output if response.headers["X-Request-ID"] in line]
            self.assertIn("收到请求", lines[0])
            self.assertIn(f"status={status}", lines[-1])
            self.assertIn(expected, " ".join(lines))
            self.assertEqual("入库成功" in " ".join(lines), status == 200)
            if status in (200, 503):
                self.assertIn("ticket=300-123", lines[-1])
        self.assertNotIn("private", str(logs.output))
        self.assertNotIn("test-only", str(logs.output))

    def test_different_payloads_are_persisted_with_original_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "webhook.db"
            with patch.object(main, "DB_PATH", database), \
                 patch.object(main, "WEBHOOK_TOKEN", "test-only"), \
                 patch.object(main, "MAX_BODY_BYTES", 1024), \
                 patch.object(main, "write_queue", asyncio.Queue(maxsize=10)), \
                 TestClient(main.app) as client:
                headers = {"Authorization": "Bearer test-only"}
                bodies = ['{"logdata":"example"}', '{"title":"another","severity":"High"}',
                          '{"logdata":{"nested":true},"extra":42}', '{"logdata":null}', '{}',
                          '{"任意键":[1,2,3],"empty":"","flag":false,"value":0}', '{"":null}',
                          '{"logdata":"first\nsecond"}']
                stored = []
                for body in bodies:
                    response = client.post("/scc_msoc/log", content=body.encode("utf-8"), headers=headers)
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.json()["persisted"])
                    stored.append(response.json()["received_at"])
                for body, expected in [
                    ("普通文本告警", 400), ("not valid JSON {", 400), ('{"value":NaN}', 400),
                    ("[1,2,3]", 422), ('"text"', 422), ("42", 422), ("null", 422), ("true", 422),
                ]:
                    response = client.post("/scc_msoc/log", content=body.encode("utf-8"), headers=headers)
                    self.assertEqual(response.status_code, expected)
                self.assertEqual(client.post("/scc_msoc/log", content=b"wrong token").status_code, 401)
                self.assertEqual(client.post("/scc_msoc/log", content=b"", headers=headers).status_code, 400)
                self.assertEqual(client.post("/scc_msoc/log", content=b"\xff", headers=headers).status_code, 400)
                self.assertEqual(client.post("/scc_msoc/log", content=b"x" * 1025, headers=headers).status_code, 413)
                table = main.table_name(main.now_local().strftime("%Y%m"))
                with sqlite3.connect(database) as conn:
                    rows = conn.execute(f'SELECT id, content, received_at FROM "{table}" ORDER BY id').fetchall()
                    columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
                self.assertEqual(columns, ["id", "content", "received_at"])
                self.assertEqual(len(rows), len(bodies))
                self.assertEqual([row[1] for row in rows[:-1]], bodies[:-1])
                self.assertEqual(json.loads(rows[-1][1]), {"logdata": "first\nsecond"})
                self.assertEqual([row[2] for row in rows], stored)


if __name__ == "__main__":
    unittest.main()
