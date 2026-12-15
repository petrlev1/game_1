"""Бэкенд «витрины игр» play.proaibro.ru.

- отдаёт страницы: витрина "/" и страница игры "/game/<id>"
- логин по логину/паролю (cookie с HMAC-подписью, секрет в auth.json)
- создание/удаление игр (копия базовой игры из <template> -> <games>/<id>)
- чат с Hermes: one-shot `hermes chat` в папке игры с тулсетом file (без терминала)
- файлы игр /g/<id>/<файл> (на сервере их забирает Caddy, локально отдаёт сам бэкенд)

Пути и внешние команды настраиваются переменными окружения (см. hub/run_local.sh):
GAMEHUB_GAMES_DIR, GAMEHUB_DATA_DIR, GAMEHUB_TEMPLATE_DIR, GAMEHUB_AUTH_FILE,
GAMEHUB_HERMES_BIN, GAMEHUB_HERMES_HOME, GAMEHUB_COOKIE_SECURE.
По умолчанию — серверная раскладка (/srv/..., /home/cheba/.local/bin/hermes).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

BASE = Path(os.environ.get("GAMEHUB_BASE", "/srv"))
GAMES_DIR = Path(os.environ.get("GAMEHUB_GAMES_DIR", str(BASE / "games")))          # /g/<id>/... , cwd агента
DATA_DIR = Path(os.environ.get("GAMEHUB_DATA_DIR", str(BASE / "gamedata")))        # <id>.json: мета + история чата
TEMPLATE_DIR = Path(os.environ.get("GAMEHUB_TEMPLATE_DIR", str(BASE / "gametemplate")))  # базовая игра

HERMES_BIN = os.environ.get("GAMEHUB_HERMES_BIN", "/home/cheba/.local/bin/hermes")
HERMES_HOME = os.environ.get("GAMEHUB_HERMES_HOME", "/home/cheba")  # пусто — не подменять HOME/PATH
COOKIE_SECURE = os.environ.get("GAMEHUB_COOKIE_SECURE", "1") != "0"
HERE = Path(__file__).resolve().parent
WEB_DIR = HERE / "web"
AUTH_FILE = Path(os.environ.get("GAMEHUB_AUTH_FILE", str(HERE / "auth.json")))

COOKIE_NAME = "gh_session"
SESSION_TTL = 30 * 24 * 3600
HERMES_TIMEOUT = 900          # сек на один заход агента
MAX_TEXT = 4000
GID_RE = re.compile(r"^[0-9a-f]{8}$")

app = FastAPI(title="gamehub", docs_url=None, redoc_url=None, openapi_url=None)

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
LOGIN_FAILS: dict[str, list[float]] = {}
LOGINS_LOCK = threading.Lock()


# ─────────────────────────── авторизация ───────────────────────────

def _auth() -> dict:
    return json.loads(AUTH_FILE.read_text("utf-8"))


def check_password(user: str, password: str) -> bool:
    a = _auth()
    if not hmac.compare_digest(user.encode(), a["user"].encode()):
        return False
    salt = bytes.fromhex(a["salt"])
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000).hex()
    return hmac.compare_digest(digest, a["hash"])


def make_token() -> str:
    a = _auth()
    payload = f'{a["user"]}|{int(time.time()) + SESSION_TTL}'
    sig = hmac.new(bytes.fromhex(a["secret"]), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=") + "." + sig


def verify_token(token: str) -> str | None:
    try:
        a = _auth()
        body, sig = token.rsplit(".", 1)
        body += "=" * (-len(body) % 4)
        payload = base64.urlsafe_b64decode(body).decode()
        user, exp = payload.rsplit("|", 1)
        want = hmac.new(bytes.fromhex(a["secret"]), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, want):
            return None
        if int(exp) < time.time():
            return None
        return user
    except Exception:
        return None


def current_user(request: Request) -> str | None:
    tok = request.cookies.get(COOKIE_NAME)
    return verify_token(tok) if tok else None


def require_user(request: Request) -> str:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="нужен вход")
    return user


def _client_ip(request: Request) -> str:
    return (request.headers.get("x-forwarded-for") or request.client.host or "?").split(",")[0].strip()


def _login_blocked(ip: str) -> bool:
    now = time.time()
    with LOGINS_LOCK:
        fails = [t for t in LOGIN_FAILS.get(ip, []) if now - t < 600]
        LOGIN_FAILS[ip] = fails
        return len(fails) >= 10


def _login_fail(ip: str) -> None:
    with LOGINS_LOCK:
        LOGIN_FAILS.setdefault(ip, []).append(time.time())


# ─────────────────────────── данные игр ───────────────────────────

def _check_gid(gid: str) -> str:
    if not GID_RE.match(gid):
        raise HTTPException(status_code=400, detail="плохой id")
    return gid


def _meta_path(gid: str) -> Path:
    return DATA_DIR / f"{gid}.json"


def _load_meta(gid: str) -> dict:
    p = _meta_path(gid)
    if not p.exists():
        raise HTTPException(status_code=404, detail="нет такой игры")
    return json.loads(p.read_text("utf-8"))


def _save_meta(gid: str, meta: dict) -> None:
    p = _meta_path(gid)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(p)


def _tree_stamp(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            h.update(f"{p.relative_to(root)}|{st.st_size}|{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def _next_number() -> int:
    best = 0
    for p in DATA_DIR.glob("*.json"):
        try:
            m = json.loads(p.read_text("utf-8"))
            mm = re.match(r"Игра #(\d+)", m.get("title") or "")
            if mm:
                best = max(best, int(mm.group(1)))
        except Exception:
            pass
    return best + 1


# ─────────────────────────── запуск Hermes ───────────────────────────

def _parse_stream(out: str) -> tuple[str | None, str | None, int | None]:
    reply = session_id = code = None
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            reply = ev.get("text") or ""
            session_id = ev.get("session_id") or session_id
            code = ev.get("exit_code")
    return reply, session_id, code


def _run_hermes(gid: str, text: str) -> None:
    err = None
    changed = False
    try:
        meta = _load_meta(gid)
        gamedir = GAMES_DIR / gid
        before = _tree_stamp(gamedir)

        cmd = [
            HERMES_BIN, "chat", "-Q", "-q", text,
            "--in", str(gamedir), "-t", "file", "--yolo",
            "--max-turns", "40",
            "--format", "stream-json",
        ]
        if meta.get("session_id"):
            cmd += ["--resume", meta["session_id"]]

        env = dict(os.environ)
        if HERMES_HOME:
            env["HOME"] = HERMES_HOME
            env["PATH"] = HERMES_HOME + "/.local/bin:" + env.get("PATH", "")
        env["PYTHONUNBUFFERED"] = "1"

        proc = subprocess.run(
            cmd, cwd=str(gamedir), env=env, capture_output=True, text=True,
            timeout=HERMES_TIMEOUT,
        )
        reply, sid, code = _parse_stream(proc.stdout)
        if reply is None or (code not in (0, None) and not reply.strip()):
            tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-1200:]
            raise RuntimeError(tail or f"hermes завершился с кодом {proc.returncode}")

        changed = _tree_stamp(gamedir) != before
        meta = _load_meta(gid)
        if sid:
            meta["session_id"] = sid
        meta["chat"].append({
            "role": "assistant", "text": reply.strip(),
            "ts": int(time.time()), "changed": bool(changed),
        })
        meta["updated"] = int(time.time())
        _save_meta(gid, meta)
    except subprocess.TimeoutExpired:
        err = "агент не уложился в отведённое время"
    except Exception as e:  # noqa: BLE001
        err = str(e)[:1500] or e.__class__.__name__

    with JOBS_LOCK:
        JOBS[gid] = {"running": False, "error": err, "changed": bool(changed), "finished": time.time()}


# ─────────────────────────── страницы ───────────────────────────

def _web(name: str) -> HTMLResponse:
    return HTMLResponse((WEB_DIR / name).read_text("utf-8"))


@app.get("/")
async def hub_page() -> HTMLResponse:
    return _web("hub.html")


@app.get("/game/{gid}")
async def game_page(gid: str, request: Request):
    if not current_user(request):
        return RedirectResponse("/", status_code=302)
    gid = _check_gid(gid)
    if not _meta_path(gid).exists():
        return RedirectResponse("/", status_code=302)
    return _web("game.html")


@app.get("/g/{gid}/{filename}")
async def game_file(gid: str, filename: str):
    """Файлы игры. На сервере /g/* забирает Caddy; этот маршрут нужен для локального запуска."""
    _check_gid(gid)
    if "/" in filename or "\\" in filename or filename.startswith("."):
        raise HTTPException(status_code=404, detail="нет файла")
    p = GAMES_DIR / gid / filename
    if not p.is_file():
        raise HTTPException(status_code=404, detail="нет файла")
    return FileResponse(p)


@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)


# ─────────────────────────── API ───────────────────────────

async def _json(request: Request) -> dict:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@app.post("/api/login")
async def api_login(request: Request, response: Response):
    ip = _client_ip(request)
    if _login_blocked(ip):
        raise HTTPException(status_code=429, detail="слишком много попыток, подожди 10 минут")
    body = await _json(request)
    user = str(body.get("user") or "").strip()
    password = str(body.get("password") or "")
    if not check_password(user, password):
        _login_fail(ip)
        raise HTTPException(status_code=401, detail="неверный логин или пароль")
    tok = make_token()
    response.set_cookie(
        COOKIE_NAME, tok, max_age=SESSION_TTL, httponly=True,
        samesite="lax", secure=COOKIE_SECURE, path="/",
    )
    return {"user": user}


@app.post("/api/logout")
async def api_logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/me")
async def api_me(request: Request):
    user = require_user(request)
    return {"user": user}


@app.get("/api/games")
async def api_games(request: Request):
    require_user(request)
    items = []
    for p in DATA_DIR.glob("*.json"):
        try:
            m = json.loads(p.read_text("utf-8"))
        except Exception:
            continue
        items.append({"id": m["id"], "title": m.get("title", "Игра"), "created": m.get("created", 0), "updated": m.get("updated", 0)})
    items.sort(key=lambda x: x.get("updated", 0), reverse=True)
    with JOBS_LOCK:
        for it in items:
            it["running"] = bool(JOBS.get(it["id"], {}).get("running"))
    return {"games": items}


@app.post("/api/games")
async def api_create_game(request: Request):
    require_user(request)
    body = await _json(request)
    title = str(body.get("title") or "").strip()[:60]

    gid = secrets.token_hex(4)
    while (GAMES_DIR / gid).exists() or _meta_path(gid).exists():
        gid = secrets.token_hex(4)

    dest = GAMES_DIR / gid
    shutil.copytree(TEMPLATE_DIR, dest)

    now = int(time.time())
    meta = {
        "id": gid,
        "title": title or f"Игра #{_next_number()}",
        "created": now,
        "updated": now,
        "session_id": None,
        "chat": [],
    }
    _save_meta(gid, meta)
    return {"id": gid, "title": meta["title"]}


@app.delete("/api/games/{gid}")
async def api_delete_game(gid: str, request: Request):
    require_user(request)
    _check_gid(gid)
    with JOBS_LOCK:
        if JOBS.get(gid, {}).get("running"):
            raise HTTPException(status_code=409, detail="агент ещё работает над этой игрой")
        JOBS.pop(gid, None)
    shutil.rmtree(GAMES_DIR / gid, ignore_errors=True)
    _meta_path(gid).unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/games/{gid}/chat")
async def api_chat_history(gid: str, request: Request):
    require_user(request)
    _check_gid(gid)
    meta = _load_meta(gid)
    with JOBS_LOCK:
        j = dict(JOBS.get(gid) or {})
    running = bool(j.get("running"))
    return {
        "id": gid,
        "title": meta.get("title", "Игра"),
        "updated": meta.get("updated", 0),
        "chat": meta.get("chat", []),
        "running": running,
        "error": None if running else j.get("error"),
    }


@app.post("/api/games/{gid}/chat")
async def api_chat_send(gid: str, request: Request):
    require_user(request)
    _check_gid(gid)
    body = await _json(request)
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="пустое сообщение")
    if len(text) > MAX_TEXT:
        raise HTTPException(status_code=400, detail="слишком длинное сообщение")
    if not (GAMES_DIR / gid).is_dir():
        raise HTTPException(status_code=404, detail="нет такой игры")

    with JOBS_LOCK:
        if JOBS.get(gid, {}).get("running"):
            raise HTTPException(status_code=409, detail="агент ещё работает")
        JOBS[gid] = {"running": True, "error": None, "changed": False, "started": time.time()}

    meta = _load_meta(gid)
    meta["chat"].append({"role": "user", "text": text, "ts": int(time.time())})
    meta["updated"] = int(time.time())
    _save_meta(gid, meta)

    threading.Thread(target=_run_hermes, args=(gid, text), daemon=True).start()
    return {"ok": True}


@app.get("/api/games/{gid}/status")
async def api_chat_status(gid: str, request: Request):
    require_user(request)
    _check_gid(gid)
    with JOBS_LOCK:
        j = dict(JOBS.get(gid) or {})
    return {
        "running": bool(j.get("running")),
        "error": None if j.get("running") else j.get("error"),
        "changed": bool(j.get("changed")),
    }
