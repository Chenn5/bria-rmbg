# 凯伊的香蕉苹果

FastAPI 托管中文网页并代理 BRIA RMBG 3.0。浏览器上传一张 JPEG、PNG 或 WEBP 图片，在同一页面对比原图与透明结果，下载文件使用原名加 `_nobg.png`。单张上传上限为 50 MiB（52,428,800 字节）。

## 使用

首次打开时输入登录密码，点击「登录并记住此设备」。同一浏览器可保持登录一年。点击「退出登录」会撤销当前设备的会话，更改登录密码并重启服务后，各设备需重新登录。

进入工作台后，点击选择、拖入或粘贴图片，再点击「开始抠图」。图片经 VPS 提交到 BRIA，结果由 VPS 下载并回传。临时图片在请求结束后释放。

## 本地运行

在项目目录使用 Python 3.11 或更新版本创建虚拟环境并安装依赖。

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
(umask 077 && cp -n .env.example .env)
```

在 `.env` 中填入自己的 BRIA API Token 和登录密码，再启动工作台。[打开本地工作台](http://127.0.0.1:8080/)

```sh
.venv/bin/uvicorn app:app --env-file .env --host 127.0.0.1 --port 8080
```

## 配置与运维

服务目录为 `/opt/bria-rmbg/`，Python 3.11+ 虚拟环境为 `.venv/`。systemd 从权限为 600 的 `.env` 读取配置。

| 变量 | 用途 |
| --- | --- |
| `ACCESS_PASSWORD` | 首次登录密码及脚本调用凭证 |
| `BRIA_API_TOKEN` | 用于提交和轮询的 BRIA 凭证 |
| `PORT` | Uvicorn 的 IPv4 监听端口 |

通过 SSH 登录服务器后编辑配置并应用。

```sh
runuser -u bria-rmbg -- nano /opt/bria-rmbg/.env
systemctl restart bria-rmbg
```

查看运行状态和实时日志。

```sh
systemctl status bria-rmbg --no-pager
journalctl -u bria-rmbg -n 50 -f
```

网页也可更换 Token。在本机运行下面的 SSH 隧道命令，打开隧道入口，登录后选择「API 设置」，填写并保存新 Token。服务会将新值写入服务器的 `.env` 并立即用于后续任务。保持 SSH 会话打开即可通过隧道使用完整的抠图服务。[打开隧道入口](http://127.0.0.1:18080/)

```sh
ssh -N -L 127.0.0.1:18080:127.0.0.1:8080 user@server.example
```

将 `user@server.example` 换成自己的 SSH 登录地址。SSH 隧道可加密登录密码、会话 Cookie 和图片的传输。如果变更端口，一并调整 VPS 防火墙和隧道命令。

## 接口

- `GET /health` 返回 `{"status":"ok"}`。
- `POST /api/session` 校验 `X-Access-Password`，成功时设置 HttpOnly 会话 Cookie 并返回 204。`GET /api/session` 返回当前设备的登录状态，`DELETE /api/session` 撤销会话。
- `POST /api/remove-bg` 接受 multipart 表单的 `file` 字段。浏览器凭会话 Cookie 访问，脚本可使用 `X-Access-Password` 请求头。成功返回 `image/png`，失败返回带中文 `detail` 的 JSON。
- `PUT /api/settings/token` 接受 `{"token":"…"}`，鉴权方式与抠图接口相同，保存成功返回 204。Token 更新限本机回环或 HTTPS 连接，公网 HTTP 页面提供服务器设置说明。

服务一次处理一张图片。提交请求只包含裸 Base64 的 `image` 和 `"model":"RMBG3"`。常规轮询间隔为 3.5 秒，提交与轮询共享每 60 秒 10 次的预算。预算用尽时等待窗口释放。90 秒期限包含上游提交、等待、轮询和结果下载。BRIA 限流、任务错误和超时分别映射为 429、502 和 504。[BRIA 接口文档](https://docs.bria.ai/image-editing/editing/background-remove)

## 离线接口测试

```sh
cd /opt/bria-rmbg
.venv/bin/python -m unittest -v test_app
```

测试使用临时凭证与模拟的 BRIA、图片服务器，覆盖上传限制、提交与轮询、凭证传递、PNG 下载、错误处理和 Token 更换。
