"""Offline checks for the proxy contract. All upstream requests use MockTransport."""

import base64
import io
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from dotenv import dotenv_values
from PIL import Image

import app as service


def image_bytes(fmt="PNG"):
    buffer = io.BytesIO()
    mode = "RGB" if fmt == "JPEG" else "RGBA"
    Image.new(mode, (4, 4)).save(buffer, format=fmt)
    return buffer.getvalue()


class ProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token = secrets.token_hex(16)
        self.password = secrets.token_hex(10)
        self.enterContext(patch.dict(os.environ, BRIA_API_TOKEN=self.token, ACCESS_PASSWORD=self.password))
        test_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(service, "DEVICE_DB", test_dir / "devices.sqlite3"))
        self.enterContext(patch.object(service, "POLL_INTERVAL", 0))
        await self.enterAsyncContext(service.lifespan(service.app))
        self.sent = []
        self.responses = []

        def upstream(request):
            self.sent.append(request)
            self.assertTrue(self.responses, "Unexpected upstream request")
            return self.responses.pop(0)

        service.app.state.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        )
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=service.app),
            base_url="http://localhost", headers={"X-Access-Password": self.password},
        ))
        self.status_url = service.ENGINE + "/v2/status/test-job"
        self.submitted = httpx.Response(202, json={"status_url": self.status_url})

    async def upload(self, data=None):
        return await self.client.post(
            "/api/remove-bg", files={"file": ("图片.png", image_bytes() if data is None else data)}
        )

    async def test_async_contract_and_png_download(self):
        self.assertEqual((await self.client.post("/api/session")).status_code, 204)
        del self.client.headers["X-Access-Password"]
        result = image_bytes()
        self.responses.extend([
            self.submitted,
            httpx.Response(200, json={"status": "IN_PROGRESS"}),
            httpx.Response(200, json={"status": "COMPLETED", "result": {"image_url": "https://cdn.example/image"}}),
            httpx.Response(302, headers={"location": "https://storage.example/result.png"}),
            httpx.Response(200, content=result),
        ])
        raw = image_bytes("WEBP")
        response = await self.upload(raw)
        self.assertEqual((response.status_code, response.headers.get("content-type"), response.content),
                         (200, "image/png", result))
        submit, poll1, poll2, cdn, storage = self.sent
        self.assertEqual((submit.method, str(submit.url)), ("POST", service.SUBMIT_URL))
        self.assertEqual(json.loads(submit.content), {"image": base64.b64encode(raw).decode(), "model": "RMBG3"})
        self.assertEqual(submit.headers["Content-Type"], "application/json")
        for poll in (poll1, poll2):
            self.assertEqual((poll.method, str(poll.url)), ("GET", self.status_url))
        for req in (submit, poll1, poll2):
            self.assertEqual(req.headers["api_token"], self.token)
        for req in (cdn, storage):
            self.assertNotIn("api_token", req.headers)

    async def test_auth_and_file_limits_before_submission(self):
        wrong = await self.client.post("/api/remove-bg", headers={"X-Access-Password": "wrong"})
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual((await self.upload(b"not an image")).status_code, 415)
        self.assertEqual((await self.upload(b"x" * (service.MAX_IMAGE + 1))).status_code, 413)
        self.assertEqual(self.sent, [])

    async def test_remember_device_and_revoke_on_logout(self):
        self.assertFalse((await self.client.get("/api/session")).json()["authenticated"])
        wrong = await self.client.post("/api/session", headers={"X-Access-Password": "wrong"})
        self.assertEqual(wrong.status_code, 401)
        self.assertNotIn("set-cookie", wrong.headers)
        login = await self.client.post("/api/session")
        self.assertEqual(login.status_code, 204)
        cookie = login.headers["set-cookie"]
        for attribute in ("HttpOnly", "Max-Age=31536000", "SameSite=lax", "Path=/api"):
            self.assertIn(attribute, cookie)
        self.assertNotIn(self.password, cookie)
        token = self.client.cookies[service.COOKIE_NAME]
        del self.client.headers["X-Access-Password"]
        self.assertTrue((await self.client.get("/api/session")).json()["authenticated"])
        self.assertEqual((await self.upload(b"not a picture")).status_code, 415)
        with patch.dict(os.environ, ACCESS_PASSWORD=secrets.token_hex(16)):
            self.assertFalse((await self.client.get("/api/session")).json()["authenticated"])
        self.assertEqual((await self.client.delete("/api/session")).status_code, 204)
        self.assertNotIn(service.COOKIE_NAME, self.client.cookies)
        self.client.cookies.set(service.COOKIE_NAME, token)
        self.assertFalse((await self.client.get("/api/session")).json()["authenticated"])
        self.assertEqual((await self.upload()).status_code, 401)
        self.assertEqual(self.sent, [])

    async def test_upstream_errors(self):
        for sequence, code, detail in [
            ([httpx.Response(429)], 429, "限流"),
            ([self.submitted, httpx.Response(429)], 429, "限流"),
            ([httpx.Response(413)], 413, "超过 BRIA"),
            ([self.submitted, httpx.Response(200, json={"status": "ERROR"})], 502, "任务失败"),
        ]:
            with self.subTest(detail=detail, requests=len(sequence)):
                self.responses.extend(sequence)
                response = await self.upload(image_bytes("JPEG"))
                self.assertEqual(response.status_code, code)
                self.assertIn(detail, response.json()["detail"])

    async def test_timeout_covers_poll_sleep(self):
        self.responses.append(self.submitted)
        with patch.object(service, "TIME_LIMIT", 0.04), patch.object(service, "POLL_INTERVAL", 3.5):
            response = await self.upload()
        self.assertEqual(response.status_code, 504)
        self.assertEqual(len(self.sent), 1)

    async def test_rate_budget_covers_submit_and_poll(self):
        self.responses.append(self.submitted)
        now = service.time.monotonic()
        service.app.state.call_times.extend([now] * (service.REQUESTS_PER_MINUTE - 1))
        with patch.object(service, "TIME_LIMIT", 0.04):
            response = await self.upload()
        self.assertEqual(response.status_code, 504)
        self.assertEqual(len(self.sent), 1)

    async def test_token_update_persists_without_disclosure(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / ".env"
        path.write_text(f"ACCESS_PASSWORD={self.password}\nBRIA_API_TOKEN={self.token}\nPORT=8080\n")
        path.chmod(0o600)
        self.enterContext(patch.object(service, "ENV_FILE", path))
        new_token = secrets.token_hex(16)
        denied = await self.client.put("/api/settings/token", headers={"X-Access-Password": "wrong"}, json={"token": new_token})
        self.assertEqual(denied.status_code, 401)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=service.app, client=("192.0.2.1", 12345)),
            base_url="http://public.example",
        ) as direct:
            res = await direct.put("/api/settings/token", headers={"X-Access-Password": self.password}, json={"token": new_token})
            self.assertEqual(res.status_code, 403)
        saved = await self.client.put("/api/settings/token", json={"token": new_token})
        self.assertEqual((saved.status_code, saved.content), (204, b""))
        self.assertEqual(dict(dotenv_values(path)), {"BRIA_API_TOKEN": new_token, "ACCESS_PASSWORD": self.password, "PORT": "8080"})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.responses.append(httpx.Response(429))
        await self.upload()
        self.assertEqual(self.sent[0].headers["api_token"], new_token)
