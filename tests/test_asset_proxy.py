import os
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import asset_proxy as proxy


class AssetDownloadTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(proxy.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        env = patch.dict(os.environ, ASSET_TOKEN="asset-test", SCC_API_TOKEN="internal-test",
                         SCC_WAF_URL="http://127.0.0.1:8000/api/v1/waf/requests", SCC_ASSET_URL="")
        env.start()
        self.addCleanup(env.stop)

    def query(self, **params):
        return self.client.get(proxy.PATH, params={"key":"asset-test","search":"服务器",**params})

    def test_validation(self):
        with patch.object(httpx.AsyncClient, "post") as post:
            self.assertEqual(self.query(key="wrong").status_code, 403)
            self.assertEqual(self.query(search="  ").status_code, 422)
            self.assertEqual(self.query(key="中文").status_code, 403)
            self.assertEqual(self.query(search=["abc","123"]).status_code, 422)
            os.environ["ASSET_TOKEN"] = ""
            self.assertEqual(self.query().status_code, 503)
            post.assert_not_called()

    def test_download_and_fixed_upstream(self):
        with patch.object(httpx.AsyncClient, "post") as post:
            post.return_value = httpx.Response(200, content=b"PK\x03\x04test",
                                               headers={"Content-Type":proxy.XLSX})
            result = self.query(export="false",size="999",url="http://invalid")
            self.assertEqual(result.content,b"PK\x03\x04test")
            self.assertIn("attachment", result.headers["content-disposition"])
            self.assertIn("no-store", result.headers["cache-control"])
            post.assert_awaited_once_with("http://127.0.0.1:8000"+proxy.INTERNAL_PATH,
                json={"search":"服务器"},headers={"Authorization":"Bearer internal-test"})

    def test_upstream_errors(self):
        with patch.object(httpx.AsyncClient, "post") as post:
            for code, expected in [(204,200),(413,413),(401,502),(302,502),(200,502),(500,502)]:
                post.return_value = httpx.Response(code,content=b"private message")
                result = self.query()
                self.assertEqual(result.status_code,expected)
                self.assertNotIn("private message",result.text)
            post.side_effect = httpx.ReadTimeout("timeout")
            self.assertEqual(self.query().status_code,504)
