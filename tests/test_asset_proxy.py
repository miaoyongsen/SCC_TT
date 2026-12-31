import os
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import asset_proxy as proxy, waf_proxy


class AssetPushTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(waf_proxy.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        env = patch.dict(os.environ, ASSET_TOKEN="asset-test", SCC_API_TOKEN="internal-test",
                         SCC_WAF_URL="http://127.0.0.1:8000/api/v1/waf/requests", SCC_ASSET_URL="")
        env.start()
        self.addCleanup(env.stop)

    def query(self, **params):
        return self.client.get(waf_proxy.PATH, params={"route":"asset","key":"asset-test","search":"服务器",**params})

    def test_mobile_limit(self):
        with patch.object(httpx.AsyncClient, "post") as post:
            post.return_value = httpx.Response(200, json={"sent": True, "total": 10})
            self.assertIn("匹配 10 条", self.query().text)
            post.return_value = httpx.Response(413)
            result = self.query()
            self.assertEqual(result.status_code, 413)
            self.assertIn("超过 10 条", result.text)
            post.return_value = httpx.Response(200, json={"sent": True, "total": 11})
            self.assertEqual(self.query().status_code, 502)

    def test_dispatch(self):
        with patch.object(httpx.AsyncClient, "post") as post:
            path = waf_proxy.PATH
            self.assertEqual(self.client.get("/scc_asset/query").status_code, 404)
            for route in ["", "other", ["asset","waf"], "waf"]:
                self.assertEqual(self.query(route=route).status_code, 422)
            self.assertEqual(self.query(block_ip="192.0.2.1").status_code, 422)
            waf = {"token":"asset-test", "block_ip":"192.0.2.1"}
            self.assertEqual(self.client.post(path, json=waf).status_code, 422)
            with patch.dict(os.environ, WAF_TOKEN="waf-test"):
                self.assertEqual(self.client.post(path+"?route=waf", json=waf).status_code, 401)
                self.assertEqual(self.query(key="waf-test").status_code, 403)
            data = {"route":"asset","key":"asset-test","search":"demo"}
            self.assertEqual(self.client.post(path+"?route=waf", json=data).status_code, 422)
            self.assertEqual(self.client.post(path, content='{"route":"asset","route":"waf"}').status_code, 422)
            post.assert_not_called()
            post.return_value = httpx.Response(200, json={"sent":True,"total":1})
            self.assertEqual(self.client.post(path, json=data).status_code, 200)
            post.assert_awaited_once()

    def test_validation(self):
        with patch.object(httpx.AsyncClient, "post") as post:
            self.assertEqual(self.query(key="wrong").status_code, 403)
            self.assertEqual(self.query(search="  ").status_code, 422)
            self.assertEqual(self.query(key="中文").status_code, 403)
            self.assertEqual(self.query(search=["abc","123"]).status_code, 422)
            os.environ["ASSET_TOKEN"] = ""
            self.assertEqual(self.query().status_code, 503)
            post.assert_not_called()

    def test_receipt_and_fixed_upstream(self):
        with patch.object(httpx.AsyncClient, "post") as post:
            post.return_value = httpx.Response(200, json={"sent": True, "total": 2, "name":"private"})
            result = self.query()
            self.assertIn("匹配 2 条资产",result.text)
            self.assertNotIn("private",result.text)
            self.assertNotIn("content-disposition", result.headers)
            self.assertIn("no-store", result.headers["cache-control"])
            post.assert_awaited_once_with("http://127.0.0.1:8000"+proxy.INTERNAL_PATH,
                json={"search":"服务器"},headers={"Authorization":"Bearer internal-test"})

    def test_upstream_errors(self):
        with patch.object(httpx.AsyncClient, "post") as post:
            for code, expected in [(204,502),(404,502),(409,409),(413,413),(401,502),(302,502),(200,502),(500,502)]:
                post.return_value = httpx.Response(code,content=b"private message")
                result = self.query()
                self.assertEqual(result.status_code,expected)
                self.assertNotIn("private message",result.text)
            post.side_effect = httpx.ReadTimeout("timeout")
            self.assertEqual(self.query().status_code,504)

    def test_legacy_url_and_empty_result(self):
        os.environ["SCC_ASSET_URL"] = "http://127.0.0.1:9000" + proxy.LEGACY_PATH
        with patch.object(httpx.AsyncClient, "post") as post:
            post.return_value = httpx.Response(200,json={"sent":False,"total":0})
            self.client.get(waf_proxy.PATH,params={"route":"asset","key":"asset-test","search":"test"},headers={"Sec-Purpose":"prefetch"})
            post.assert_not_called()
            self.assertIn("未推送",self.query().text)
            self.assertEqual(post.await_args.args[0],"http://127.0.0.1:9000"+proxy.INTERNAL_PATH)
            post.return_value = httpx.Response(200,json={"sent":False,"total":2})
            self.assertEqual(self.query().status_code,502)
