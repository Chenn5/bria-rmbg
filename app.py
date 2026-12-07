import asyncio
import base64
import hmac
import os
import secrets
import sqlite3
import tempfile
import time
from collections import deque
from contextlib import asynccontextmanager, closing
from functools import partial
from pathlib import Path

import httpx
from dotenv import set_key
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from PIL import Image
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser


ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
DEVICE_DB = ROOT / "devices.sqlite3"
COOKIE_NAME = "bria_device"
DEVICE_LIFETIME = 365 * 24 * 60 * 60
ENGINE = "https://engine.prod.bria-api.com"
SUBMIT_URL = ENGINE + "/v2/image/edit/remove_background"
MAX_IMAGE_MIB = 50
MAX_IMAGE = MAX_IMAGE_MIB * 1024 * 1024
MAX_BODY = MAX_IMAGE + 64 * 1024  # multipart boundary and file headers
IMAGE_TOO_LARGE = f"图片超过 {MAX_IMAGE_MIB} MiB，请缩小后重试。"
POLL_INTERVAL = 3.5
TIME_LIMIT = 90
REQUESTS_PER_MINUTE = 10
FORMATS = ("JPEG", "PNG", "WEBP")


@asynccontextmanager
async def lifespan(app: FastAPI):
    for name in ("BRIA_API_TOKEN", "ACCESS_PASSWORD"):
        if not os.environ.get(name):
            raise RuntimeError(f"请在 .env 中配置 {name}")
    app.state.job = asyncio.Lock()
    app.state.call_times = deque(maxlen=REQUESTS_PER_MINUTE)
    DEVICE_DB.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(DEVICE_DB)) as devices:
        devices.execute("CREATE TABLE IF NOT EXISTS devices (id BLOB PRIMARY KEY, expires_at INTEGER NOT NULL)")
        app.state.devices = devices
        async with httpx.AsyncClient(timeout=httpx.Timeout(TIME_LIMIT, connect=10)) as client:
            app.state.client = client
            yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def require_password(request: Request):
    supplied = request.headers.get("X-Access-Password", "").encode("latin-1")
    expected = os.environ["ACCESS_PASSWORD"].encode("utf-8")
    if not secrets.compare_digest(supplied, expected):
        raise HTTPException(401, "访问密码不正确，请重新输入。")


def device_key(token: str) -> bytes:
    # Binding the device to the login password revokes its access when the password changes.
    return hmac.digest(os.environ["ACCESS_PASSWORD"].encode(), token.encode(), "sha256")


def remembered(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return False
    row = request.app.state.devices.execute(
        "SELECT 1 FROM devices WHERE id = ? AND expires_at > ?",
        (device_key(token), int(time.time())),
    ).fetchone()
    return row is not None


def require_same_origin(request: Request):
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "请在本站页面中操作。")


def authorize(request: Request):
    if "X-Access-Password" in request.headers:
        require_password(request)
        return
    if not remembered(request):
        raise HTTPException(401, "请先登录，再继续操作。")
    require_same_origin(request)


@app.get("/api/session")
async def session_status(request: Request):
    return JSONResponse({"authenticated": remembered(request)}, headers={"Cache-Control": "no-store"})


@app.post("/api/session", status_code=204)
async def login(request: Request):
    require_password(request)
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    previous = request.cookies.get(COOKIE_NAME, "")
    with request.app.state.devices as db:
        db.execute("DELETE FROM devices WHERE expires_at <= ? OR id = ?", (now, device_key(previous)))
        db.execute("INSERT INTO devices VALUES (?, ?)", (device_key(token), now + DEVICE_LIFETIME))
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.set_cookie(COOKIE_NAME, token, max_age=DEVICE_LIFETIME, path="/api",
                        httponly=True, samesite="lax", secure=request.url.scheme == "https")
    return response


@app.delete("/api/session", status_code=204)
async def logout(request: Request):
    require_same_origin(request)
    token = request.cookies.get(COOKIE_NAME)
    if token:
        with request.app.state.devices as db:
            db.execute("DELETE FROM devices WHERE id = ?", (device_key(token),))
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(COOKIE_NAME, path="/api", httponly=True,
                           samesite="lax", secure=request.url.scheme == "https")
    return response


@app.get("/")
async def index():
    return FileResponse(ROOT / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health():
    return {"status": "ok"}


async def bounded_body(request: Request):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            raise HTTPException(413, IMAGE_TOO_LARGE)
        yield chunk


def encode_image(upload: UploadFile) -> str:
    try:
        with Image.open(upload.file, formats=FORMATS) as img:
            img.verify()
    except Image.DecompressionBombError:
        raise HTTPException(413, "图片像素过多，请缩小分辨率后重试。")
    except (OSError, SyntaxError, ValueError):
        raise HTTPException(415, "无法读取图片，请选择有效的 JPEG、PNG 或 WEBP 文件。")
    upload.file.seek(0)
    return base64.b64encode(upload.file.read()).decode("ascii")


async def read_upload(request: Request) -> str:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "multipart/form-data":
        raise HTTPException(415, "请用 multipart/form-data 的 file 字段上传图片。")
    try:
        form = await MultiPartParser(
            request.headers, bounded_body(request), max_files=1, max_fields=0
        ).parse()
    except MultiPartException:
        raise HTTPException(400, "上传数据无效，请在 file 字段中提交一张图片。")
    try:
        upload = form.get("file")
        if not isinstance(upload, UploadFile) or not upload.size:
            raise HTTPException(400, "请选择一张非空图片。")
        if upload.size > MAX_IMAGE:
            raise HTTPException(413, IMAGE_TOO_LARGE)
        return await asyncio.to_thread(encode_image, upload)
    finally:
        await form.close()


def check_upstream(response: httpx.Response, *, download=False):
    code = response.status_code
    if response.is_success:
        return
    if code == 429:
        retry = response.headers.get("Retry-After", "")
        headers = {"Retry-After": retry} if retry.isdecimal() else None
        raise HTTPException(429, "BRIA 请求已限流，请稍等一分钟再试。", headers=headers)
    if download:
        raise HTTPException(502, f"结果图片下载失败（HTTP {code}），请稍后重试。")
    if code in (401, 403):
        raise HTTPException(502, "BRIA 鉴权失败，请检查 API Token 和账户权限。")
    if code == 413:
        raise HTTPException(413, "图片超过 BRIA 接口可接收的大小，请压缩后重试。")
    if code in (400, 422):
        raise HTTPException(422, "BRIA 无法处理这张图片，请检查内容或更换图片。")
    raise HTTPException(502, f"BRIA 服务返回 HTTP {code}，请稍后重试。")


async def api_json(state, method: str, url: str, token: str, payload=None) -> dict:
    # One job at a time shares this rolling budget across submissions and polls.
    times = state.call_times
    if len(times) == REQUESTS_PER_MINUTE:
        delay = times[0] + 60 - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
    times.append(time.monotonic())
    headers = {"api_token": token}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    response = await state.client.request(method, url, headers=headers, json=payload)
    check_upstream(response)
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise HTTPException(502, "BRIA 返回了无效的任务信息，请稍后重试。")
    return data


def upstream_url(value, *, status=False) -> str:
    try:
        url = httpx.URL(value) if isinstance(value, str) else None
    except httpx.InvalidURL:
        url = None
    if not url or url.scheme != "https" or not url.host:
        raise HTTPException(502, "BRIA 返回的任务或图片地址无效。")
    if status and (url.host != httpx.URL(ENGINE).host or url.port is not None or url.userinfo):
        raise HTTPException(502, "BRIA 返回的状态地址与 API 服务地址不符。")
    return str(url)


def verify_result(file):
    file.seek(0)
    try:
        with Image.open(file, formats=("PNG",)) as img:
            if "A" not in img.getbands() and "transparency" not in img.info:
                raise HTTPException(502, "BRIA 返回的 PNG 缺少透明通道。")
            img.verify()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise HTTPException(502, "BRIA 返回的结果不是可读取的 PNG 图片。")
    file.seek(0)


async def download_png(client: httpx.AsyncClient, url: str) -> StreamingResponse:
    # Finish the CDN transfer before sending HTTP 200 so download failures remain JSON errors.
    file = tempfile.TemporaryFile()
    try:
        async with client.stream("GET", url, follow_redirects=True) as response:
            check_upstream(response, download=True)
            async for chunk in response.aiter_bytes(64 * 1024):
                file.write(chunk)
        size = file.tell()
        await asyncio.to_thread(verify_result, file)
        return StreamingResponse(
            iter(partial(file.read, 64 * 1024), b""),
            media_type="image/png",
            headers={"Content-Length": str(size), "Cache-Control": "no-store"},
            background=BackgroundTask(file.close),
        )
    except BaseException:
        file.close()
        raise


async def get_result(state, status_url: str, token: str):
    while True:
        await asyncio.sleep(POLL_INTERVAL)
        job = await api_json(state, "GET", status_url, token)
        status = job.get("status")
        if status == "COMPLETED":
            result = job.get("result")
            url = upstream_url(result.get("image_url") if isinstance(result, dict) else None)
            return await download_png(state.client, url)
        if status in ("ERROR", "FAILED"):
            raise HTTPException(502, "BRIA 抠图任务失败，请检查图片或稍后重试。")
        if status not in ("IN_PROGRESS", "QUEUED", "PENDING", "PROCESSING"):
            raise HTTPException(502, "BRIA 无法确认任务状态，任务可能已失效。")


@app.post("/api/remove-bg")
async def remove_bg(request: Request):
    authorize(request)
    state = request.app.state
    if state.job.locked():
        raise HTTPException(429, "正在处理另一张图片，请等当前任务完成后再试。")
    async with state.job:
        image = await read_upload(request)
        token = os.environ["BRIA_API_TOKEN"]
        try:
            async with asyncio.timeout(TIME_LIMIT):
                job = await api_json(state, "POST", SUBMIT_URL, token, {"image": image, "model": "RMBG3"})
                del image
                return await get_result(state, upstream_url(job.get("status_url"), status=True), token)
        except TimeoutError:
            raise HTTPException(504, "BRIA 任务超过 90 秒，请稍后重试。")
        except httpx.TimeoutException:
            raise HTTPException(504, "连接 BRIA 或下载结果超时，请稍后重试。")
        except httpx.RequestError:
            raise HTTPException(502, "无法连接 BRIA 或下载结果，请稍后重试。")


@app.put("/api/settings/token", status_code=204)
async def change_token(request: Request):
    authorize(request)
    peer = request.client.host if request.client else ""
    if peer not in ("127.0.0.1", "::1") and request.url.scheme != "https":
        raise HTTPException(403, "请通过 SSH 隧道或 HTTPS 更换 API Token。")
    try:
        data = await request.json()
    except ValueError:
        data = None
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token or len(token) > 1024 or not all(
        char.isascii() and (char.isalnum() or char in "._~+/=-") for char in token
    ):
        raise HTTPException(400, "请输入完整的 API Token，并检查是否含有空格或多余字符。")
    try:
        set_key(ENV_FILE, "BRIA_API_TOKEN", token, quote_mode="never")
    except OSError:
        raise HTTPException(500, "无法保存 API Token，请检查服务器 .env 的写入权限。")
    os.environ["BRIA_API_TOKEN"] = token
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
