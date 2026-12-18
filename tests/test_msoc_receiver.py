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
                          '{"logdata":{"nested":true},"extra":42}', '{"logdata":null}', '普通文本告警',
                          '[1,2,3]', 'not valid JSON {',
                          '{"logdata":"first\nsecond"}']
                stored = []
                for body in bodies:
                    response = client.post("/scc_msoc/log", content=body.encode("utf-8"), headers=headers)
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.json()["persisted"])
                    stored.append(response.json()["received_at"])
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
