"""中英互译核心：翻译 + 词典增强（音标/发音/释义/例句）+ 缓存。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
DB_PATH = Path(__file__).resolve().parents[1] / "data" / "cache.db"
AUDIO_DIR = Path(__file__).resolve().parents[1] / "data" / "audio"


def _http_get(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# ---------- 缓存 ----------

def _db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT, created_at REAL)"
    )
    return conn


def _cache_get(key: str):
    with _db() as conn:
        row = conn.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return None


def _cache_set(key: str, value) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO kv (k, v, created_at) VALUES (?, ?, ?)",
            (key, json.dumps(value, ensure_ascii=False), time.time()),
        )


# ---------- 翻译（Google 免费接口） ----------

def google_translate(q: str, sl: str = "auto", tl: str = "en") -> dict:
    cache_key = f"tr:{sl}:{tl}:{q}"
    cached = _cache_get(cache_key)
    if cached:
        return cached
    url = (
        "https://translate.googleapis.com/translate_a/single"
        f"?client=gtx&sl={urllib.parse.quote(sl)}&tl={urllib.parse.quote(tl)}"
        f"&dt=t&q={urllib.parse.quote(q)}"
    )
    raw = _http_get(url)
    data = json.loads(raw.decode("utf-8"))
    segments = data[0] or []
    translated = "".join(str(seg[0]) for seg in segments if seg and seg[0])
    detected = str(data[2] or sl) if len(data) > 2 else sl
    result = {"translation": translated, "detected": detected}
    _cache_set(cache_key, result)
    return result


# ---------- 英语词典（Free Dictionary API） ----------

def _term_for_dict(text: str) -> str | None:
    words = re.findall(r"[A-Za-z][A-Za-z'-]*", text)
    if not words:
        return None
    # 多词短语时取主干词（最长的一个），单词直接用
    if len(words) == 1:
        return words[0].lower()
    longest = max(words, key=len)
    return longest.lower() if len(longest) >= 4 else words[0].lower()


_DICT_API_DEAD_UNTIL = 0.0


def cache_get(key: str):
    return _cache_get(key)


def cache_set(key: str, value) -> None:
    _cache_set(key, value)


def dictionary_lookup(term: str) -> dict | None:
    global _DICT_API_DEAD_UNTIL
    term = term.strip().lower()
    if not term or " " in term:
        return None
    cache_key = f"dict:{term}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached or None
    if time.time() < _DICT_API_DEAD_UNTIL:
        return None
    try:
        raw = _http_get(f"https://api.dictionaryapi.dev/api/v2/entries/en/{urllib.parse.quote(term)}", timeout=4)
        entries = json.loads(raw.decode("utf-8"))
    except Exception:
        _DICT_API_DEAD_UNTIL = time.time() + 3600
        _cache_set(cache_key, [])
        return None
    if not isinstance(entries, list) or not entries:
        _cache_set(cache_key, [])
        return None
    entry = entries[0]
    phonetic = str(entry.get("phonetic") or "")
    audio_url = ""
    for item in entry.get("phonetics") or []:
        if item.get("audio"):
            audio_url = str(item["audio"])
            if not phonetic:
                phonetic = str(item.get("text") or "")
            break
    if not phonetic:
        for item in entry.get("phonetics") or []:
            if item.get("text"):
                phonetic = str(item["text"])
                break
    meanings: list[dict] = []
    examples: list[str] = []
    for meaning in entry.get("meanings") or []:
        pos = str(meaning.get("partOfSpeech") or "")
        for definition in (meaning.get("definitions") or [])[:3]:
            text = str(definition.get("definition") or "").strip()
            if not text:
                continue
            item = {"pos": pos, "definition": text}
            example = str(definition.get("example") or "").strip()
            if example:
                item["example"] = example
                if len(examples) < 6 and example not in examples:
                    examples.append(example)
            meanings.append(item)
        for synonym in (meaning.get("synonyms") or [])[:4]:
            meanings.append({"pos": pos, "definition": f"同义词：{synonym}"})
    result = {
        "term": term,
        "phonetic": phonetic,
        "audio_url": audio_url,
        "meanings": meanings[:12],
        "examples": examples,
    }
    _cache_set(cache_key, result)
    return result


# ---------- 发音音频 ----------

def audio_id_for(kind: str, payload: str) -> str:
    return hashlib.sha1(f"{kind}:{payload}".encode("utf-8")).hexdigest()[:20]


MALE_VOICES = {"en": "en-US-AndrewNeural", "zh-CN": "zh-CN-YunxiNeural"}


def tts_bytes(text: str, lang: str, voice: str = "", rate: str = "") -> bytes:
    """优先 Edge TTS 男声；失败回退 Google TTS。缓存键含音色命名空间。"""
    try:
        return _edge_tts_bytes(text, lang, voice, rate)
    except Exception:
        pass
    return _google_tts_bytes(text, lang)


def _edge_tts_bytes(text: str, lang: str, voice: str = "", rate: str = "") -> bytes:
    import asyncio
    import edge_tts

    voice = voice or MALE_VOICES.get(lang, "en-US-ChristopherNeural")
    cache_id = audio_id_for("edge", f"{voice}:{rate}:{text}" if rate else f"{voice}:{text}")
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    path = AUDIO_DIR / f"{cache_id}.mp3"
    if path.is_file() and path.stat().st_size > 0:
        return path.read_bytes()

    async def _run() -> None:
        kwargs = {"rate": rate} if rate else {}
        communicate = edge_tts.Communicate(text[:180], voice, **kwargs)
        await communicate.save(str(path))

    asyncio.run(_run())
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("edge tts empty")
    return path.read_bytes()


def _google_tts_bytes(text: str, lang: str) -> bytes:
    cache_id = audio_id_for("tts", f"{lang}:{text}")
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    path = AUDIO_DIR / f"{cache_id}.mp3"
    if path.is_file() and path.stat().st_size > 0:
        return path.read_bytes()
    url = (
        "https://translate.google.com/translate_tts"
        f"?ie=UTF-8&client=tw-ob&tl={urllib.parse.quote(lang)}"
        f"&q={urllib.parse.quote(text[:180])}"
    )
    raw = _http_get(url)
    path.write_bytes(raw)
    return raw


def dict_audio(audio_url: str) -> bytes:
    cache_id = audio_id_for("url", audio_url)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    path = AUDIO_DIR / f"{cache_id}.mp3"
    if path.is_file() and path.stat().st_size > 0:
        return path.read_bytes()
    raw = _http_get(audio_url)
    path.write_bytes(raw)
    return raw


def serve_cached_audio(cache_id: str) -> bytes | None:
    path = AUDIO_DIR / f"{cache_id}.mp3"
    if path.is_file():
        return path.read_bytes()
    return None


# ---------- DeepSeek 翻译（主引擎） ----------

def _deepseek_key() -> str | None:
    import os
    key = os.environ.get("TRANSLATOR_DEEPSEEK_KEY", "")
    if key:
        return key
    try:
        secrets_path = Path("/root/.openclaw/secrets.json")
        data = json.loads(secrets_path.read_text(encoding="utf-8"))
        return data.get("models", {}).get("providers", {}).get("deepseek", {}).get("apiKey")
    except Exception:
        return None


_TRANSLATE_SYSTEM_PROMPT = (
    "你是中英互译与词典引擎。对用户输入完成中英互译（若同时含中英文，把英文部分翻成中文、中文部分保留），并尽量给出词典信息。"
    '只输出 JSON：{"translation":"译文","detected":"en 或 zh-CN","term":"英文原词或英文译文核心词",'
    '"phonetic":"term的美式发音IPA音标（General American，如 oʊ、ɑː、ɚ、t̬，不用英式 əʊ、ɒ、非儿化 r）","meanings":[{"pos":"词性","definition":"英文释义","zh":"中文释义"}],'
    '"examples":[{"en":"英文例句","zh":"例句中文翻译"}],"movie_examples":[{"en":"影视台词","zh":"台词中文翻译","source":"出处片名"}]}。'
    "meanings 给 3-6 条最常用含义；examples 给 3-5 个自然常用的例句；"
    'movie_examples 给 1-3 条该词/短语出现过的著名电影或美剧真实台词，格式 [{"en":"台词","zh":"台词中文翻译","source":"片名"}]，'
    "只引用你确定真实存在的著名台词并标注片名，没有合适的不确定就给空数组，严禁编造；"
    "中文输入时 term 取英文译文的核心词；若输入是句子而非单词，term 与 phonetic 留空、"
    "meanings 与 examples 与 movie_examples 留空数组。"
)


def deepseek_full(q: str) -> dict | None:
    """一次调用输出：译文 + 语言检测 + 词典词 + IPA音标 + 常用含义(带中文) + 常用例句(带中文)。"""
    key = _deepseek_key()
    if not key:
        return None
    system = _TRANSLATE_SYSTEM_PROMPT
    payload = json.dumps(
        {
            "model": "deepseek-flash",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": q},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": 3000,
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=75) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
    parsed = _extract_json_object(content)
    if parsed is None:
        raise RuntimeError("deepseek json parse failed")
    result = {
        "translation": str(parsed.get("translation") or "").strip(),
        "detected": str(parsed.get("detected") or "").strip() or "en",
        "term": str(parsed.get("term") or "").strip(),
        "phonetic": str(parsed.get("phonetic") or "").strip(),
        "meanings": [m for m in (parsed.get("meanings") or []) if isinstance(m, dict)][:6],
        "examples": [e for e in (parsed.get("examples") or []) if isinstance(e, dict)][:5],
        "movie_examples": [e for e in (parsed.get("movie_examples") or []) if isinstance(e, dict) and e.get("en")][:3],
    }
    if not result["translation"]:
        return None
    return result


_GOOGLE_RATE_LIMITED_UNTIL = 0.0


def dict_fast(q: str) -> dict:
    """快速词典通道：有道词典 API，音标+中文释义，毫秒级。"""
    q = q.strip().lower()
    if not q or len(q) > 60:
        return {}
    ck = f"dict:{q}"
    cached = cache_get(ck)
    if isinstance(cached, dict):
        return cached
    out = {}
    try:
        url = "https://dict.youdao.com/jsonapi?q=" + urllib.parse.quote(q)
        data = json.loads(_http_get(url, timeout=6).decode("utf-8", "ignore"))
        word_obj = ((data.get("ec") or {}).get("word") or [{}])[0]
        ph = word_obj.get("usphone") or ""
        defs = []
        for t in (word_obj.get("trs") or [])[:3]:
            tr = (t.get("tr") or [{}])[0]
            l = tr.get("l") or {}
            i = l.get("i")
            if isinstance(i, list):
                parts = []
                for x in i:
                    if isinstance(x, dict):
                        parts.append(str(x.get("i", "")))
                    else:
                        parts.append(str(x))
                defs.append("".join(parts))
            elif isinstance(i, str):
                defs.append(i)
        out = {"phonetic": ph, "defs": [d for d in defs if d][:3]}
    except Exception:
        out = {}
    cache_set(ck, out)
    return out


def smart_translate(q: str, sl: str = "auto", tl: str = "") -> dict:
    """引擎链（慢通道，词典全量）：deepseek-flash → glm-5.3 → glm-5.1 → google → 报错。"""
    cache_key = f"smart5:{sl}:{tl}:{q.strip().lower()}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    def _try_glm(model: str) -> dict | None:
        try:
            r = glm_full(q, model=model)
            if r and r.get("detected", "").startswith("zh"):
                r["detected"] = "zh-CN"
            return r
        except Exception:
            return None

    result = None
    # 1) DeepSeek flash（主）
    try:
        result = deepseek_full(q)
    except Exception:
        result = None
    # 2) GLM-5.3
    if result is None:
        result = _try_glm("glm-5.3")
    # 3) GLM-5.1
    if result is None:
        result = _try_glm("glm-5.1")
    # 4) Google 兜底
    if result is None:
        global _GOOGLE_RATE_LIMITED_UNTIL
        if time.time() > _GOOGLE_RATE_LIMITED_UNTIL:
            try:
                target = tl or "en"
                g = google_translate(q, sl=sl, tl=target)
                result = {
                    "translation": g.get("translation") or "",
                    "detected": g.get("detected") or sl,
                    "term": "", "phonetic": "", "meanings": [], "examples": [], "movie_examples": [],
                }
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    _GOOGLE_RATE_LIMITED_UNTIL = time.time() + 600
            except Exception:
                pass
    # 6) 仍失败则报错
    if not result or not result.get("translation"):
        raise RuntimeError("翻译服务暂时繁忙（限流），请稍等几秒重试；查过的词不受影响")
    _cache_set(cache_key, result)
    return result

def _zai_key() -> str | None:
    import os
    key = os.environ.get("TRANSLATOR_ZAI_KEY", "")
    if key:
        return key
    try:
        data = json.loads(Path("/root/.openclaw/secrets.json").read_text(encoding="utf-8"))
        return data.get("models", {}).get("providers", {}).get("zai", {}).get("apiKey")
    except Exception:
        return None


_ZAI_VISION_BLOCKED_UNTIL = 0.0

_OCR_PROMPT = "提取图片中所有可见的中英文文字，保持阅读顺序，只输出提取到的文字本身，不要解释。"


def _openai_key() -> str | None:
    import os
    key = os.environ.get("TRANSLATOR_OPENAI_KEY", "") or os.environ.get("OPENAI_API_KEY", "")
    if key:
        return key
    try:
        data = json.loads(Path("/root/.openclaw/secrets.json").read_text(encoding="utf-8"))
        return data.get("models", {}).get("providers", {}).get("openai", {}).get("apiKey")
    except Exception:
        return None


def _extract_text_single(url: str, key: str, model: str, b64: str, extra: dict | None = None) -> str:
    body: dict = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    {"type": "text", "text": _OCR_PROMPT},
                ],
            }
        ],
        "temperature": 0.1,
        "max_tokens": 2000,
    }
    if extra:
        body.update(extra)
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    text = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if not text:
        raise RuntimeError("未识别到文字")
    return text


def _extract_text_zai(b64: str) -> str:
    global _ZAI_VISION_BLOCKED_UNTIL
    if time.time() < _ZAI_VISION_BLOCKED_UNTIL:
        raise RuntimeError("GLM 视觉额度已用尽")
    key = _zai_key()
    if not key:
        raise RuntimeError("视觉模型密钥未配置")
    try:
        return _extract_text_single(
            "https://api.z.ai/api/coding/paas/v4/chat/completions", key, "glm-4.6v", b64
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            _ZAI_VISION_BLOCKED_UNTIL = time.time() + 600
        raise


def _extract_text_openai(b64: str) -> str:
    key = _openai_key()
    if not key:
        raise RuntimeError("OpenAI 视觉密钥未配置")
    return _extract_text_single(
        "https://api.openai.com/v1/chat/completions", key, "gpt-4o-mini", b64, {"detail": "high"}
    )


_RAPID_OCR = None


def _extract_text_local(b64: str) -> str:
    """本地 RapidOCR 兜底（离线中英文，不依赖外部额度）。"""
    global _RAPID_OCR
    import base64
    import numpy as np
    import cv2
    if _RAPID_OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _RAPID_OCR = RapidOCR()
    raw = base64.b64decode(b64)
    img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError("图片解码失败")
    res, _ = _RAPID_OCR(img)
    if not res:
        raise RuntimeError("未识别到文字")
    items = []
    for row in res:
        box, text = row[0], row[1]
        ys = [pt[1] for pt in box]
        xs = [pt[0] for pt in box]
        items.append((min(ys), min(xs), str(text)))
    items.sort(key=lambda item: (round(item[0] / 12), item[1]))
    lines: list[str] = []
    current: list[str] = []
    last_y = None
    for y, _x, text in items:
        if last_y is not None and abs(y - last_y) > 12:
            lines.append(" ".join(current))
            current = []
        current.append(text.strip())
        last_y = y
    if current:
        lines.append(" ".join(current))
    out = "\n".join(line for line in lines if line.strip()).strip()
    if not out:
        raise RuntimeError("未识别到文字")
    return out


def extract_text_from_image(image_bytes: bytes) -> str:
    """提取图片中的中英文文字：GLM 视觉 → OpenAI 视觉 → 本地 RapidOCR 兜底。"""
    import base64
    b64 = base64.b64encode(image_bytes).decode("ascii")
    errors: list[str] = []
    for fn in (_extract_text_zai, _extract_text_openai, _extract_text_local):
        try:
            return fn(b64)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{fn.__name__}: {exc}")
    raise RuntimeError("图片文字识别暂时不可用，请稍后重试（" + "；".join(errors) + "）")


# ---------- 查询历史 ----------

# ---------- 用户 ----------

def _users_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, "
        "pass_hash TEXT NOT NULL, token TEXT UNIQUE NOT NULL, "
        "is_manager INTEGER DEFAULT 0, created_at REAL)"
    )
    row = conn.execute("SELECT COUNT(*) FROM users WHERE is_manager=1").fetchone()
    if not row or row[0] == 0:
        import bcrypt
        import secrets as _secrets
        conn.execute(
            "INSERT INTO users (username, pass_hash, token, is_manager, created_at) VALUES (?,?,?,?,?)",
            ("以行践言", bcrypt.hashpw("Hello2010".encode(), bcrypt.gensalt()).decode(),
             _secrets.token_hex(32), 1, time.time()),
        )
        conn.commit()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(users)")]
    for col, ddl in (
        ("login_count", "INTEGER DEFAULT 0"),
        ("usage_seconds", "REAL DEFAULT 0"),
        ("last_seen", "REAL"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
            conn.commit()
    return conn


def user_login(username: str, password: str):
    import bcrypt
    with _users_db() as conn:
        row = conn.execute(
            "SELECT id, username, pass_hash, token, is_manager FROM users WHERE username = ?",
            (username.strip(),),
        ).fetchone()
    if not row:
        return None
    try:
        if not bcrypt.checkpw(password.encode(), row[2].encode()):
            return None
    except Exception:
        return None
    with _users_db() as conn:
        conn.execute(
            "UPDATE users SET login_count = COALESCE(login_count,0) + 1, last_seen = ? WHERE id = ?",
            (time.time(), row[0]),
        )
    return {"id": row[0], "username": row[1], "token": row[3], "is_manager": bool(row[4])}


def user_touch(token: str):
    """Heartbeat: accumulate usage time (capped per ping) and return the user."""
    user = user_by_token(token)
    if not user:
        return None
    now = time.time()
    with _users_db() as conn:
        row = conn.execute(
            "SELECT last_seen FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
        last = row[0] if row and row[0] else None
        delta = 0.0
        if last and 0 < (now - last) <= 600:
            delta = now - last
        conn.execute(
            "UPDATE users SET usage_seconds = COALESCE(usage_seconds,0) + ?, last_seen = ? WHERE id = ?",
            (delta, now, user["id"]),
        )
    return user


def users_list() -> list:
    with _users_db() as conn:
        rows = conn.execute(
            "SELECT username, is_manager, COALESCE(login_count,0), COALESCE(usage_seconds,0), created_at, last_seen "
            "FROM users ORDER BY id"
        ).fetchall()
    out = []
    for r in rows:
        out.append({
            "username": r[0],
            "is_manager": bool(r[1]),
            "login_count": r[2],
            "usage_seconds": round(r[3]),
            "created_at": r[4],
            "last_seen": r[5],
        })
    return out


def user_register(username: str, password: str):
    import bcrypt
    import secrets as _secrets
    username = username.strip()
    if not username or len(password) < 4:
        return None, "用户名或密码太短"
    if len(username) > 30:
        return None, "用户名过长"
    with _users_db() as conn:
        exists = conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone()
        if exists:
            return None, "用户名已存在"
        token = _secrets.token_hex(32)
        now = time.time()
        # 注册即首次登录：注册接口直接下发 token，客户端不会再走密码登录，
        # 所以这里记 1 次，避免「注册了但显示登录 0 次」被误当成异常账号。
        conn.execute(
            "INSERT INTO users (username, pass_hash, token, is_manager, created_at, login_count, last_seen) "
            "VALUES (?,?,?,?,?,1,?)",
            (username, bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode(), token, 0, now, now),
        )
    return {"username": username, "token": token, "is_manager": False}, None


def user_by_token(token: str):
    token = (token or "").strip()
    if not token:
        return None
    with _users_db() as conn:
        row = conn.execute(
            "SELECT id, username, is_manager FROM users WHERE token = ?", (token,)
        ).fetchone()
    if not row:
        return None
    return {"id": row[0], "username": row[1], "is_manager": bool(row[2])}


_USER_SETTINGS_TABLE = (
    "CREATE TABLE IF NOT EXISTS user_settings ("
    "user_id INTEGER NOT NULL, skey TEXT NOT NULL, svalue TEXT, "
    "PRIMARY KEY (user_id, skey))"
)


def user_settings_get(user_id: int) -> dict:
    """按客户读取持久化到后台的配置项。"""
    with _users_db() as conn:
        conn.execute(_USER_SETTINGS_TABLE)
        rows = conn.execute(
            "SELECT skey, svalue FROM user_settings WHERE user_id = ?", (int(user_id),)
        ).fetchall()
    return {str(k): str(v) for k, v in rows}


def user_settings_set(user_id: int, key: str, value: str) -> bool:
    """按客户写入/更新单个配置项（重复 key 覆盖）。"""
    key = (key or "").strip()
    if not key or len(key) > 64:
        return False
    with _users_db() as conn:
        conn.execute(_USER_SETTINGS_TABLE)
        conn.execute(
            "INSERT INTO user_settings (user_id, skey, svalue) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, skey) DO UPDATE SET svalue = excluded.svalue",
            (int(user_id), key, str(value)[:512]),
        )
    return True


_NEWS_PROGRESS_TABLE = (
    "CREATE TABLE IF NOT EXISTS news_progress ("
    "user_id INTEGER NOT NULL, news_id INTEGER NOT NULL, pos REAL NOT NULL DEFAULT 0, "
    "updated_at REAL, PRIMARY KEY (user_id, news_id))"
)


def news_progress_get(user_id: int, news_id: int) -> float:
    """按客户读取某篇每日新闻的朗读进度（秒）。"""
    with _users_db() as conn:
        conn.execute(_NEWS_PROGRESS_TABLE)
        row = conn.execute(
            "SELECT pos FROM news_progress WHERE user_id = ? AND news_id = ?",
            (int(user_id), int(news_id)),
        ).fetchone()
    return float(row[0]) if row else 0.0


def news_progress_set(user_id: int, news_id: int, pos: float) -> bool:
    """按客户写入每日新闻朗读进度（同篇覆盖）。非数值或超界拒绝。"""
    try:
        p = float(pos)
    except (TypeError, ValueError):
        return False
    if p < 0 or p > 86400:
        return False
    with _users_db() as conn:
        conn.execute(_NEWS_PROGRESS_TABLE)
        conn.execute(
            "INSERT INTO news_progress (user_id, news_id, pos, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, news_id) DO UPDATE SET pos = excluded.pos, updated_at = excluded.updated_at",
            (int(user_id), int(news_id), p, time.time()),
        )
    return True


def _history_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(history)")]
    if columns and "user_id" not in columns:
        conn.execute(
            "CREATE TABLE history_new (user_id INTEGER NOT NULL DEFAULT 1, q TEXT NOT NULL, "
            "created_at REAL, initial TEXT, PRIMARY KEY (user_id, q))"
        )
        conn.execute(
            "INSERT OR IGNORE INTO history_new (user_id, q, created_at, initial) "
            "SELECT 1, q, created_at, initial FROM history"
        )
        conn.execute("DROP TABLE history")
        conn.execute("ALTER TABLE history_new RENAME TO history")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS history ("
        "user_id INTEGER NOT NULL DEFAULT 1, q TEXT NOT NULL, created_at REAL, initial TEXT, "
        "PRIMARY KEY (user_id, q))"
    )
    conn.execute("UPDATE history SET initial = NULL WHERE initial IS NULL AND q IS NOT NULL")
    return conn


def _history_initial(q: str) -> str:
    q = q.strip()
    if not q:
        return "#"
    first = q[0]
    if first.isascii() and first.isalpha():
        return first.lower()
    try:
        from pypinyin import lazy_pinyin

        py = lazy_pinyin(first)
        if py and py[0] and py[0][0].isascii() and py[0][0].isalpha():
            return py[0][0].lower()
    except Exception:
        pass
    return "#"


HISTORY_MAX_ROWS = 50000


def record_history(q: str, user_token: str = "") -> None:
    q = q.strip()
    if not q or len(q) > 2000:   # v1.11: 500→2000，朗读模式整段入历史
        return
    user = user_by_token(user_token)
    if not user:
        return
    uid = user["id"]
    initial = _history_initial(q)
    with _history_db() as conn:
        updated = conn.execute(
            "UPDATE history SET q = ?, created_at = ?, initial = ? WHERE user_id = ? AND lower(q) = lower(?)",
            (q, time.time(), initial, uid, q),
        ).rowcount
        if not updated:
            conn.execute(
                "INSERT INTO history (user_id, q, created_at, initial) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, q) DO UPDATE SET created_at = excluded.created_at, initial = excluded.initial",
                (uid, q, time.time(), initial),
            )
        conn.execute(
            "DELETE FROM history WHERE user_id = ? AND q IN ("
            "SELECT q FROM history WHERE user_id = ? ORDER BY created_at DESC LIMIT -1 OFFSET ?)",
            (uid, uid, HISTORY_MAX_ROWS),
        )


def delete_history(user_token: str, q: str) -> int:
    user = user_by_token(user_token)
    if not user:
        return 0
    with _history_db() as conn:
        n = conn.execute(
            "DELETE FROM history WHERE user_id = ? AND lower(q) = lower(?)",
            (user["id"], q),
        ).rowcount
    return n


def load_history(user_token: str = "", limit: int = 50, offset: int = 0, sort: str = "time", filter_str: str = "") -> dict:
    user = user_by_token(user_token)
    if not user:
        return {"total": 0, "items": []}
    uid = user["id"]
    limit = max(1, min(int(limit), 50000))
    offset = max(0, int(offset))
    order_sql = (
        "initial ASC, q COLLATE NOCASE ASC" if sort == "alpha" else "created_at DESC"
    )
    with _history_db() as conn:
        conn.execute("UPDATE history SET initial = COALESCE(initial, substr(upper(q),1,1)) WHERE initial IS NULL")
        if filter_str:
            pattern = f"%{filter_str.lower()}%"
            total = conn.execute(
                "SELECT COUNT(*) FROM history WHERE user_id = ? AND lower(q) LIKE ?", (uid, pattern)
            ).fetchone()[0]
            rows = conn.execute(
                f"SELECT q, created_at FROM history WHERE user_id = ? AND lower(q) LIKE ? ORDER BY {order_sql} LIMIT ? OFFSET ?",
                (uid, pattern, limit, offset),
            ).fetchall()
        else:
            total = conn.execute(
                "SELECT COUNT(*) FROM history WHERE user_id = ?", (uid,)
            ).fetchone()[0]
            rows = conn.execute(
                f"SELECT q, created_at FROM history WHERE user_id = ? ORDER BY {order_sql} LIMIT ? OFFSET ?",
                (uid, limit, offset),
            ).fetchall()
    items = [{"q": r[0], "created_at": r[1]} for r in rows]
    return {"total": total, "items": items}

_FAST_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'-]{0,29}$")

_FAST_SYSTEM_PROMPT = (
    '你是中英互译引擎，只输出 JSON：{"translation":"译文","detected":"en 或 zh-CN"}。不要解释，不要词典内容。'
)


def glm_fast(q: str) -> dict | None:
    """快速通道：GLM-5.3 关思考、只出译文+语言检测（实测单词约 1.2s）。"""
    key = _zai_key()
    if not key:
        return None
    payload = json.dumps(
        {
            "model": "glm-5.3",
            "messages": [
                {"role": "system", "content": _FAST_SYSTEM_PROMPT},
                {"role": "user", "content": q},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": 800,
            "thinking": {"type": "disabled"},
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.z.ai/api/coding/paas/v4/chat/completions",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
    parsed = _extract_json_object(content)
    if parsed is None:
        raise RuntimeError("glm_fast json parse failed")
    translation = str(parsed.get("translation") or "").strip()
    if not translation:
        return None
    return {"translation": translation, "detected": str(parsed.get("detected") or "").strip() or "en"}


def youdao_dict(q: str) -> dict | None:
    """有道词典秒回层：英文单词返回音标+中文释义（实测约 0.05s）。"""
    word = q.strip()
    if not _FAST_WORD_RE.match(word):
        return None
    try:
        req = urllib.request.Request(
            "https://dict.youdao.com/jsonapi?q=" + urllib.parse.quote(word),
            headers={"User-Agent": UA},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        ec = (d.get("ec") or {}).get("word") or []
        if not ec:
            return None
        w = ec[0]
        phonetic = str(w.get("usphone") or w.get("ukphone") or "").strip()
        meanings: list[dict] = []
        for tr in (w.get("trs") or [])[:6]:
            i = ((tr.get("tr") or [{}])[0].get("l") or {}).get("i")
            if not i:
                continue
            text = "".join(i) if isinstance(i, list) else str(i)
            text = text.strip()
            pos = ""
            for head in ("adj.", "adv.", "vt.", "vi.", "n.", "v.", "prep.", "conj.", "pron.", "int."):
                if text.startswith(head):
                    pos = head
                    text = text[len(head):].strip()
                    break
            if text:
                meanings.append({"pos": pos, "definition": "", "zh": text})
        if not phonetic and not meanings:
            return None
        return {"phonetic": phonetic, "meanings": meanings}
    except Exception:
        return None


def deepseek_fast(q: str) -> dict | None:
    """快速通道主引擎：DeepSeek flash，只出译文+语言检测（与 glm_fast 同口径）。"""
    key = _deepseek_key()
    if not key:
        return None
    payload = json.dumps(
        {
            "model": "deepseek-flash",
            "messages": [
                {"role": "system", "content": _FAST_SYSTEM_PROMPT},
                {"role": "user", "content": q},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": 800,
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
    parsed = _extract_json_object(content)
    if parsed is None:
        raise RuntimeError("deepseek_fast json parse failed")
    translation = str(parsed.get("translation") or "").strip()
    if not translation:
        return None
    return {"translation": translation, "detected": str(parsed.get("detected") or "").strip() or "en"}


def translate_sentences(sentences: list, tl: str = "zh") -> list:
    """批量英译中：逐句翻译，返回与输入等长的中文列表。网络/解析失败时抛出异常。"""
    key = _deepseek_key()
    if not key:
        raise RuntimeError("no deepseek key")
    system = (
        "你是专业英译中翻译。用户给出一段文本（按行分隔的英文句子/片段），"
        "请把它们逐句翻译成自然流畅的简体中文，保持原有顺序与一一对应，不要合并或拆分。"
        '只输出 JSON：{"translations":["译文1","译文2",...]}，数组长度必须与输入行数一致。'
    )
    user = "\n".join(str(x).strip() for x in sentences)
    payload = json.dumps(
        {
            "model": "deepseek-flash",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
            "max_tokens": 4000,
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=75) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
    parsed = _extract_json_object(content)
    items = (parsed or {}).get("translations")
    if not isinstance(items, list) or len(items) != len(sentences):
        if len(sentences) > 1:
            mid = len(sentences) // 2
            return translate_sentences(sentences[:mid], tl) + translate_sentences(sentences[mid:], tl)
        raise RuntimeError("translate_sentences bad response")
    return [str(x or "").strip() for x in items]


def smart_translate_fast(q: str, sl: str = "auto", tl: str = "") -> dict:
    """快速通道：引擎级全量缓存命中→直接用；否则 DeepSeek flash 快速译文（GLM 备用）+ 有道词典（单词）。
    detail_pending=True 表示例句/影视台词需调 /api/translate-detail 异步补齐。"""
    base: dict = {
        "translation": "",
        "detected": "",
        "term": "",
        "phonetic": "",
        "meanings": [],
        "examples": [],
        "movie_examples": [],
    }
    full_cached = _cache_get(f"smart5:{sl}:{tl}:{q.strip().lower()}")
    if isinstance(full_cached, dict) and full_cached.get("translation"):
        return {**base, **full_cached, "detail_pending": False}
    fast = None
    try:
        fast = deepseek_fast(q)
    except Exception:
        fast = None
    if fast is None:
        try:
            fast = glm_fast(q)
        except Exception:
            fast = None
    if fast is None:
        # 快速通道失败：退回完整链（慢但可靠）
        try:
            result = smart_translate(q, sl=sl, tl=tl)
        except Exception:
            result = None
        if result:
            return {**base, **result, "detail_pending": False}
        return {**base, "detail_pending": False}
    detected = str(fast.get("detected") or "en")
    is_word = bool(_FAST_WORD_RE.match(q.strip())) and detected.startswith("en")
    out = {
        **base,
        "translation": fast["translation"],
        "detected": detected,
        "detail_pending": is_word,
    }
    yd = youdao_dict(q)
    if yd:
        out["term"] = q.strip().lower()
        out["phonetic"] = yd["phonetic"]
        out["meanings"] = yd["meanings"]
    return out


def glm_full(q: str, model: str = "glm-5.3") -> dict | None:
    """GLM 备用引擎（单模型，由 smart_translate 编排调用顺序）。"""
    key = _zai_key()
    if not key:
        return None
    last_error: Exception | None = None
    for model in (model,):
        payload = json.dumps(
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": _TRANSLATE_SYSTEM_PROMPT},
                    {"role": "user", "content": q},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
                "max_tokens": 2500,
            }
        ).encode()
        req = urllib.request.Request(
            "https://api.z.ai/api/coding/paas/v4/chat/completions",
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": UA},
        )
        try:
            with urllib.request.urlopen(req, timeout=75) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
            parsed = _extract_json_object(content)
            if parsed is None:
                last_error = RuntimeError("glm json parse failed")
                continue
            result = {
                "translation": str(parsed.get("translation") or "").strip(),
                "detected": str(parsed.get("detected") or "").strip() or "en",
                "term": str(parsed.get("term") or "").strip(),
                "phonetic": str(parsed.get("phonetic") or "").strip(),
                "meanings": [m for m in (parsed.get("meanings") or []) if isinstance(m, dict)][:6],
                "examples": [e for e in (parsed.get("examples") or []) if isinstance(e, dict)][:5],
                "movie_examples": [e for e in (parsed.get("movie_examples") or []) if isinstance(e, dict) and e.get("en")][:3],
            }
            if result["translation"]:
                return result
        except Exception as exc:
            last_error = exc
            continue
    if last_error:
        raise last_error
    return None

def _extract_json_object(text: str) -> dict | None:
    """括号配平提取首个完整 JSON 对象（容忍前后缀文本与换行）。"""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("` \n")
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        ch = text[index]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == chr(34):
                in_string = False
            continue
        if ch == chr(34):
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(text[start:index + 1])
                except json.JSONDecodeError:
                    return None
                return parsed if isinstance(parsed, dict) else None
    return None

def fetch_realtime_quote(code: str) -> dict:
    """获取港股/A股实时行情（新浪免费接口）。"""
    code = code.strip()
    if code.upper().startswith("HK") or code.isdigit() and len(code) == 5:
        full = "hk" + code.lstrip("HKhk").zfill(5)
    elif code.isdigit() and len(code) == 6:
        prefix = "sh" if code.startswith(("6", "9")) else "sz"
        full = prefix + code
    else:
        raise ValueError(f"unsupported code: {code}")
    url = f"https://hq.sinajs.cn/list={full}"
    req = urllib.request.Request(url, headers={"Referer": "https://finance.sina.com.cn", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10) as resp:
        text = resp.read().decode("gbk", errors="replace")
    parts = text.split('"')[1].split(",") if '"' in text else []
    if len(parts) < 10:
        raise ValueError("no data")
    if full.startswith("hk"):
        return {
            "code": full,
            "name": parts[1],
            "price": parts[4],
            "change": parts[7],
            "change_pct": parts[8],
        }
    return {
        "code": full,
        "name": parts[0],
        "price": parts[3],
        "change": str(round(float(parts[3]) - float(parts[2]), 2)),
        "change_pct": str(round((float(parts[3]) - float(parts[2])) / float(parts[2]) * 100, 2)) if parts[2] != "0.000" else "0",
    }


# ---------------------------------------------------------------- 口译 (speech interpretation)

_INTERPRET_SYSTEM_PROMPT = (
    "你是资深中英同传口译员。把用户的口语在中英文之间互译：中文翻成英文、英文翻成中文。"
    "译文必须像母语者日常对话一样自然地道，优先使用当前最常用的习语和口语表达（如 gonna、no big deal、拿捏、靠谱），"
    "避免书面腔和字面直译，保持说话人的语气和口语感。"
    '只输出 JSON：{"translation":"地道口语化译文","detected":"en 或 zh-CN"}'
)

_INTERPRET_TIMEOUT = 60


def _interpret_call(api_url: str, key: str, model: str, q: str) -> dict | None:
    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": _INTERPRET_SYSTEM_PROMPT},
                {"role": "user", "content": q},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.3,
            "max_tokens": 1000,
        }
    ).encode()
    req = urllib.request.Request(
        api_url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=_INTERPRET_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
    parsed = _extract_json_object(content)
    if parsed is None:
        return None
    tr = str(parsed.get("translation") or "").strip()
    if not tr:
        return None
    return {"translation": tr, "detected": str(parsed.get("detected") or "").strip()}


def interpret_translate(q: str) -> dict | None:
    """口译文译：deepseek 优先，GLM 兜底，均用口语化口译 prompt。"""
    q = (q or "").strip()
    if not q:
        return None
    try:
        key = _deepseek_key()
        if key:
            r = _interpret_call("https://api.deepseek.com/chat/completions", key, "deepseek-flash", q)
            if r:
                return r
    except Exception:
        pass
    try:
        key = _zai_key()
        if key:
            r = _interpret_call("https://api.z.ai/api/coding/paas/v4/chat/completions", key, "glm-5.3", q)
            if r:
                return r
    except Exception:
        pass
    return None


_WHISPER_MODEL = None


def interpret_transcribe(audio_bytes: bytes) -> dict:
    """本地 faster-whisper 语音识别（中英自动检测）。"""
    global _WHISPER_MODEL
    import os
    import tempfile

    if _WHISPER_MODEL is None:
        from faster_whisper import WhisperModel

        _WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8")
    suffix = ".webm"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(audio_bytes)
        tmp = f.name
    try:
        segments, info = _WHISPER_MODEL.transcribe(tmp, beam_size=1, vad_filter=True, initial_prompt="以下是普通话口语句子，请使用简体中文转写。")
        text = " ".join(getattr(s, "text", "") for s in segments).strip()
        return {"text": text, "lang": getattr(info, "language", "") or ""}
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass
