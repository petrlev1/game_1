"""Бэкенд «витрины игр» play.proaibro.ru.

- отдаёт страницы: витрина "/" и страница игры "/game/<id>"
- логин по логину/паролю (cookie с HMAC-подписью, секрет в auth.json)
- создание/удаление игр (копия базовой игры из <template> -> <games>/<id>)
- чат с ИИ-ассистентом: one-shot запуск CLI ассистента (отдельный профиль gamebot — бот-геймдизайнер,
  свой SOUL и один скил game-maker, без общих скилов) в папке игры с тулсетом file (без терминала)
- файлы игр /g/<id>/<файл> (на сервере их забирает Caddy, локально отдаёт сам бэкенд)

Пути и внешние команды настраиваются переменными окружения (см. hub/run_local.sh):
GAMEHUB_GAMES_DIR, GAMEHUB_DATA_DIR, GAMEHUB_TEMPLATE_DIR, GAMEHUB_AUTH_FILE,
GAMEHUB_AI_BIN, GAMEHUB_AI_HOME, GAMEHUB_AI_PROFILE, GAMEHUB_COOKIE_SECURE.
Команда CLI ассистента — GAMEHUB_AI_BIN или строка из ai_bin.txt рядом с app.py.
По умолчанию — серверная раскладка (/srv/...).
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

AI_HOME = os.environ.get("GAMEHUB_AI_HOME", "/home/cheba")  # пусто — не подменять HOME/PATH
AI_PROFILE = os.environ.get("GAMEHUB_AI_PROFILE", "gamebot")  # отдельный профиль-бот для игр
COOKIE_SECURE = os.environ.get("GAMEHUB_COOKIE_SECURE", "1") != "0"
HERE = Path(__file__).resolve().parent
WEB_DIR = HERE / "web"
AUTH_FILE = Path(os.environ.get("GAMEHUB_AUTH_FILE", str(HERE / "auth.json")))


def _ai_bin() -> str:
    """Команда CLI ИИ-ассистента: GAMEHUB_AI_BIN, иначе строка из ai_bin.txt рядом с app.py
    (на сервере — /home/cheba/gamehub/ai_bin.txt, локально — hub/local/ai_bin.txt)."""
    env = (os.environ.get("GAMEHUB_AI_BIN") or "").strip()
    if env:
        return env
    for cand in (HERE / "ai_bin.txt", HERE / "local" / "ai_bin.txt"):
        try:
            if cand.is_file():
                val = cand.read_text("utf-8").strip().splitlines()[0].strip()
                if val:
                    return val
        except Exception:
            pass
    return "ai-cli"

COOKIE_NAME = "gh_session"
SESSION_TTL = 30 * 24 * 3600
AI_TIMEOUT = 900             # сек на один заход агента
MAX_TEXT = 4000
GID_RE = re.compile(r"^[0-9a-f]{8}$")

# Сессия ассистента на игру: продолжаем (--resume), пока она «свежая» и небольшая,
# иначе начинаем новую и кладём в первый запрос сводку прошлых правок.
SESSION_MAX_EDITS = 6            # правок в одной сессии, потом — новая сессия
SESSION_MAX_INPUT = 100_000      # токенов входа в последнем заходе — порог для новой сессии
SESSION_IDLE_SEC = 12 * 3600     # сессия простаивала дольше — начинаем новую
SESSION_SEED_REPLIES = 4         # сколько последних ответов агента передать в сводке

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


def _tree_snapshot(root: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            snap[str(p.relative_to(root)).replace("\\", "/")] = (st.st_size, st.st_mtime_ns)
    return snap


def _tree_stamp(root: Path) -> str:
    snap = _tree_snapshot(root)
    h = hashlib.sha256()
    h.update("\n".join(f"{k}|{v[0]}|{v[1]}" for k, v in snap.items()).encode())
    return h.hexdigest()


# ─────────────────────────── логи правок ───────────────────────────
# Каждая правка игры пишется строкой JSON в DATA_DIR/logs/edits.jsonl:
# время, игра, запрос игрока, ответ агента, изменённые файлы, токены, сессия, ошибка.

LOG_DIR = DATA_DIR / "logs"
LOG_FILE = LOG_DIR / "edits.jsonl"


def _log_event(ev: dict) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        rec = {"ts": int(time.time()), "time": time.strftime("%Y-%m-%d %H:%M:%S")}
        rec.update(ev)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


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


# ─────────────────────────── запуск ассистента ───────────────────────────

def _parse_stream(out: str) -> tuple[str | None, str | None, int | None, dict]:
    reply = session_id = code = None
    tokens: dict = {}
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
            if isinstance(ev.get("tokens"), dict):
                tokens = ev["tokens"]
    return reply, session_id, code, tokens


def _activity_from_event(ev: dict) -> str | None:
    """Что агент делает прямо сейчас — по событиям tool_use из stream-json."""
    if ev.get("type") != "tool_use":
        return None
    name = str(ev.get("name") or "")
    inp = ev.get("input")
    if not isinstance(inp, dict):
        inp = {}
    path = str(inp.get("path") or inp.get("file_path") or "").strip()
    if name == "read_file":
        return f"читает {path}" if path else "читает файлы игры"
    if name in ("patch", "edit_file"):
        return f"правит {path}" if path else "правит файлы игры"
    if name == "write_file":
        return f"пишет {path}" if path else "пишет файл"
    if name == "search_files":
        return "ищет нужные места в файлах"
    return f"использует {name}" if name else None


def _set_activity(gid: str, text: str) -> None:
    with JOBS_LOCK:
        if gid in JOBS:
            JOBS[gid]["activity"] = text


def _session_of(meta: dict) -> dict:
    """Состояние сессии ассистента: id, число правок, токены и время последнего захода."""
    s = meta.get("session")
    if isinstance(s, dict):
        return {
            "id": s.get("id"),
            "edits": int(s.get("edits") or 0),
            "last_input": int(s.get("last_input") or 0),
            "last_used": int(s.get("last_used") or 0),
        }
    return {"id": meta.get("session_id"), "edits": 0, "last_input": 0,
            "last_used": int(meta.get("updated") or meta.get("created") or 0)}


def _seed_question(text: str, meta: dict) -> str:
    """Первый запрос новой сессии: краткая сводка прошлых правок (только ответы агента)."""
    prev = [str(m.get("text") or "").strip() for m in meta.get("chat", [])
            if m.get("role") == "assistant" and str(m.get("text") or "").strip()]
    prev = prev[-SESSION_SEED_REPLIES:]
    if not prev:
        return text
    lines = "\n".join("- " + t[:300].replace("\n", " ") for t in prev)
    return ("Продолжаем работу над той же игрой (это новая сессия, прошлый диалог сжат).\n"
            "Что уже было сделано раньше — последние правки:\n" + lines +
            "\n\nНовая просьба игрока:\n" + text)


def _run_ai(gid: str, text: str) -> None:
    err = None
    err_raw = None
    changed = False
    reply = ""
    tokens: dict = {}
    new_sid = None
    changed_files: list[str] = []
    t0 = time.time()
    meta = _load_meta(gid)
    title = meta.get("title", "")
    sess = _session_of(meta)
    keep_session = bool(sess["id"]) \
        and sess["edits"] < SESSION_MAX_EDITS \
        and sess["last_input"] < SESSION_MAX_INPUT \
        and (time.time() - sess["last_used"]) <= SESSION_IDLE_SEC

    try:
        gamedir = GAMES_DIR / gid
        before = _tree_snapshot(gamedir)

        question = text if keep_session else _seed_question(text, meta)
        cmd = [
            _ai_bin(), "--profile", AI_PROFILE, "chat", "-Q", "-q", question,
            "--in", str(gamedir), "-t", "file", "--yolo",
            "--max-turns", "40",
            "--format", "stream-json",
        ]
        if keep_session:
            cmd += ["--resume", sess["id"]]

        env = dict(os.environ)
        if AI_HOME:
            env["HOME"] = AI_HOME
            env["PATH"] = AI_HOME + "/.local/bin:" + env.get("PATH", "")
        env["PYTHONUNBUFFERED"] = "1"

        _set_activity(gid, "думает…")
        out_lines: list[str] = []
        timed_out = False
        proc = subprocess.Popen(
            cmd, cwd=str(gamedir), env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
        )

        def _kill() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except Exception:
                pass

        timer = threading.Timer(AI_TIMEOUT, _kill)
        timer.start()
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                out_lines.append(line)
                s = line.strip()
                if s.startswith("{"):
                    try:
                        ev = json.loads(s)
                    except Exception:
                        continue
                    if isinstance(ev, dict):
                        act = _activity_from_event(ev)
                        if act:
                            _set_activity(gid, act)
            proc.wait()
        finally:
            timer.cancel()
        if timed_out:
            raise subprocess.TimeoutExpired(cmd, AI_TIMEOUT)

        out = "".join(out_lines)
        reply, sid, code, tokens = _parse_stream(out)
        if reply is None or (code not in (0, None) and not reply.strip()):
            raise RuntimeError(out.strip()[-1200:] or f"ассистент завершился с кодом {proc.returncode}")

        after = _tree_snapshot(gamedir)
        changed_files = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
        changed = bool(changed_files)
        now = int(time.time())
        meta = _load_meta(gid)
        new_sid = sid or (sess["id"] if keep_session else None)
        meta["session"] = {
            "id": new_sid,
            "edits": sess["edits"] + 1 if keep_session else 1,
            "last_input": int(tokens.get("input") or 0),
            "last_output": int(tokens.get("output") or 0),
            "last_used": now,
        }
        meta["session_id"] = new_sid
        meta["chat"].append({
            "role": "assistant", "text": reply.strip(),
            "ts": now, "changed": bool(changed),
        })
        meta["updated"] = now
        _save_meta(gid, meta)
    except subprocess.TimeoutExpired:
        err_raw = "ассистент не уложился в отведённое время"
        err = "не получилось за отведённое время — попробуй ещё раз"
    except Exception as e:  # noqa: BLE001
        err_raw = str(e)[:1500] or e.__class__.__name__
        err = "не получилось внести правки — попробуй ещё раз"

    if err:
        try:  # после ошибки следующая попытка начнёт сессию заново
            meta = _load_meta(gid)
            meta["session"] = {}
            meta["session_id"] = None
            _save_meta(gid, meta)
        except Exception:
            pass

    _log_event({
        "event": "edit",
        "game": gid,
        "title": title,
        "prompt": text,
        "reply": (reply or "").strip()[:2000],
        "changed": bool(changed),
        "files": changed_files,
        "new_session": not keep_session,
        "session_id": new_sid or (sess["id"] if keep_session else None),
        "tokens": tokens,
        "duration_ms": int((time.time() - t0) * 1000),
        "error": err_raw,
    })

    with JOBS_LOCK:
        JOBS[gid] = {"running": False, "error": err, "changed": bool(changed),
                     "finished": time.time(), "activity": None}


# ─────────────────────────── страницы ───────────────────────────

def _web(name: str) -> HTMLResponse:
    return HTMLResponse((WEB_DIR / name).read_text("utf-8"))


@app.get("/")
async def hub_page() -> HTMLResponse:
    return _web("hub.html")


@app.get("/game/{gid}")
async def game_page(gid: str, request: Request):
    """Страница игры. Открывается и без входа: гость просто играет, панель ИИ-правок
    ему не показывается (все API правок требуют входа)."""
    gid = _check_gid(gid)
    if not _meta_path(gid).exists():
        return RedirectResponse("/", status_code=302)
    return _web("game.html")


@app.get("/g/{gid}/{filename}")
async def game_file(gid: str, filename: str):
    """Файлы игры. На сервере /g/* забирает Caddy; этот маршрут нужен для локального запуска."""
    _check_gid(gid)
    low = filename.lower()
    if "/" in filename or "\\" in filename or filename.startswith(".") or low.endswith(".md"):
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
    """Список игр. Без входа — публичный (для витрины-гостя: id, название, даты); признак
    «идёт правка» отдаём только владельцу."""
    owner = bool(current_user(request))
    items = []
    for p in DATA_DIR.glob("*.json"):
        try:
            m = json.loads(p.read_text("utf-8"))
        except Exception:
            continue
        items.append({"id": m["id"], "title": m.get("title", "Игра"), "created": m.get("created", 0), "updated": m.get("updated", 0)})
    items.sort(key=lambda x: x.get("updated", 0), reverse=True)
    if owner:
        with JOBS_LOCK:
            for it in items:
                it["running"] = bool(JOBS.get(it["id"], {}).get("running"))
    return {"games": items}


@app.post("/api/games")
async def api_create_game(request: Request):
    require_user(request)
    body = await _json(request)
    title = " ".join(str(body.get("title") or "").split())[:60]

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
        "session": None,
        "chat": [],
    }
    _save_meta(gid, meta)
    _log_event({"event": "create", "game": gid, "title": meta["title"], "user": current_user(request)})
    return {"id": gid, "title": meta["title"]}


@app.patch("/api/games/{gid}")
async def api_rename_game(gid: str, request: Request):
    """Переименовать игру: {"title": "Новое название"}."""
    require_user(request)
    _check_gid(gid)
    body = await _json(request)
    title = " ".join(str(body.get("title") or "").split())[:60]
    if not title:
        raise HTTPException(status_code=400, detail="пустое название")
    meta = _load_meta(gid)
    old = meta.get("title", "")
    if title != old:
        meta["title"] = title
        meta["updated"] = int(time.time())
        _save_meta(gid, meta)
        _log_event({"event": "rename", "game": gid, "old": old, "title": title, "user": current_user(request)})
    return {"id": gid, "title": title}


@app.delete("/api/games/{gid}")
async def api_delete_game(gid: str, request: Request):
    require_user(request)
    _check_gid(gid)
    with JOBS_LOCK:
        if JOBS.get(gid, {}).get("running"):
            raise HTTPException(status_code=409, detail="агент ещё работает над этой игрой")
        JOBS.pop(gid, None)
    try:
        title = _load_meta(gid).get("title", "")
    except HTTPException:
        title = ""
    shutil.rmtree(GAMES_DIR / gid, ignore_errors=True)
    _meta_path(gid).unlink(missing_ok=True)
    _log_event({"event": "delete", "game": gid, "title": title, "user": current_user(request)})
    return {"ok": True}


@app.get("/api/games/{gid}/info")
async def api_game_info(gid: str):
    """Публичные сведения об игре (без входа): только название — для заголовка страницы."""
    _check_gid(gid)
    meta = _load_meta(gid)
    return {"id": gid, "title": meta.get("title", "Игра")}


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
        JOBS[gid] = {"running": True, "error": None, "changed": False,
                     "started": time.time(), "activity": "думает…"}

    meta = _load_meta(gid)
    meta["chat"].append({"role": "user", "text": text, "ts": int(time.time())})
    meta["updated"] = int(time.time())
    _save_meta(gid, meta)

    threading.Thread(target=_run_ai, args=(gid, text), daemon=True).start()
    return {"ok": True}


@app.get("/api/games/{gid}/status")
async def api_chat_status(gid: str, request: Request):
    require_user(request)
    _check_gid(gid)
    with JOBS_LOCK:
        j = dict(JOBS.get(gid) or {})
    return {
        "running": bool(j.get("running")),
        "activity": j.get("activity") if j.get("running") else None,
        "error": None if j.get("running") else j.get("error"),
        "changed": bool(j.get("changed")),
    }
