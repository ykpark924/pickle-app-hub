"""원심무형앱 — backend.

전체 미니앱 목록·설치 문구·개발 매뉴얼을 한곳에서 보는 허브 앱이다.
목록과 안내는 페이지(index.html)에 들어 있고, 서버는 앱을 연 사람 수와
설치 파일(.zip)만 책임진다.

  GET  api/state      앱을 연 사람 수(방장 응답에만 owner_stats)
  GET  api/load       보기 전용 링크가 여는 응답 — 개인 자료 없음
  GET  api/bundle     설치 파일(.zip)

신원은 페이지가 붙여 주는 X-User · X-User-Role 두 헤더로만 정한다.
헤더가 없으면 viewer 이고, 글을 바꾸는 경로는 없다.
"""

import base64
import io
import json
import os
import sqlite3
import time
import zipfile
import zlib
from pathlib import Path

from flask import Flask, Response, jsonify, request

app = Flask(__name__)

# 한글을 \uXXXX 로 부풀리지 않는다. 응답이 192KB 를 넘으면 플랫폼이 통째로 버린다.
try:  # Flask 2.2+ 의 JSON 설정
    app.json.ensure_ascii = False
    app.json.compact = True
    app.json.sort_keys = False
except Exception:  # noqa: BLE001  (예전 Flask)
    pass
app.config["JSON_AS_ASCII"] = False
app.config["JSON_SORT_KEYS"] = False

# 화면이 새 버전을 알아채는 데 쓰는 문자열. 페이지를 고쳐 배포할 때마다 올린다.
APP_VERSION = "2026.12.21-r2"


def data_dir():
    """지금 실행 폴더의 데이터 자리 (시험에서는 app.config 로 바꿔 끼운다)."""
    return (app.config.get("DATA_DIR")
            or os.environ.get("DATA_DIR")
            or os.path.join(os.path.dirname(os.path.abspath(__file__)), "_data"))


def db_path():
    return os.path.join(data_dir(), "visitors.db")


def now_ms():
    return int(time.time() * 1000)


def clean_text(raw, limit, default=""):
    """사용자가 쓴 글을 다듬는다 — 제어문자를 없애고 앞뒤 공백과 길이를 정리한다."""
    if raw is None or not isinstance(raw, str):
        return default
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit]
    return text or default


# ---------------------------------------------------------------- SQLite
def get_db():
    folder = data_dir()
    os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_visitors (
            user_id TEXT PRIMARY KEY,
            role TEXT NOT NULL DEFAULT '',
            first_seen REAL NOT NULL DEFAULT 0,
            last_seen REAL NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    return conn


# ---------------------------------------------------------------- 사용자 수 (방장만)
# 정상 호출(owner·member)이 올 때마다 사람별로 한 줄씩 남긴다. 익명(viewer)은 넣지 않는다.
def record_visitor(conn, uid, role):
    uid = (uid or "").strip()
    if not uid or role not in ("owner", "member"):
        return
    ts = time.time()
    try:
        conn.execute(
            "INSERT INTO app_visitors(user_id, role, first_seen, last_seen) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET last_seen = excluded.last_seen, "
            "role = CASE WHEN app_visitors.role = 'owner' THEN 'owner' ELSE excluded.role END",
            (uid, role, ts, ts),
        )
        conn.commit()
    except sqlite3.OperationalError:
        pass


def owner_stats(conn):
    """방장 화면에만 내려 줄 사용자 수. count = 본인 포함 서로 다른 사람 수."""
    rows = conn.execute("SELECT user_id, role FROM app_visitors").fetchall()
    members = sum(1 for r in rows if (r["role"] or "") != "owner")
    return {"count": len(rows), "total_users": len(rows), "member_users": members}


def get_caller():
    """요청한 사람. 페이지가 붙여 주는 X-User / X-User-Role 헤더로만 정한다.

    헤더가 없는 호출(보기 전용 링크, 앱 밖의 api/load)은 신원 없는 viewer 다.
    """
    user_id = clean_text(request.headers.get("X-User"), 80)
    role = (request.headers.get("X-User-Role") or "").strip().lower()
    if role not in ("owner", "member"):
        role = "viewer"
    if not user_id:
        return "", "viewer"
    return user_id, role


def is_owner(role):
    return role == "owner"


# ---------------------------------------------------------------- API: 읽기
@app.get("/api/state")
def state():
    """앱을 연 사람을 세고, 방장에게는 사용자 수(owner_stats)를 돌려준다."""
    user_id, role = get_caller()
    conn = get_db()
    try:
        owner = is_owner(role)
        can_use = bool(user_id) and role in ("owner", "member")
        if can_use:
            record_visitor(conn, user_id, role)
        payload = dict(
            ok=True,
            role=role,
            is_owner=owner,
            can_edit=can_use,
            my_user_id=user_id,
            app_version=APP_VERSION,
            now=now_ms(),
        )
        if owner:
            payload["owner_stats"] = owner_stats(conn)
        return jsonify(payload)
    finally:
        conn.close()


@app.get("/api/load")
def load():
    """보기 전용 링크가 여는 응답.

    이 응답은 주소를 아는 누구나 받는다. 개인 자료·통계는 담지 않는다.
    """
    _user_id, role = get_caller()
    return jsonify(
        ok=True,
        role=role,
        is_owner=is_owner(role),
        can_edit=False,
        app_version=APP_VERSION,
        note="원심무형앱은 누구나 목록과 설치 안내를 볼 수 있어요.",
    )


# ---------------------------------------------------------------- 자체 빌드(.zip)
# 이 플랫폼의 백엔드 실행 폴더에는 .py 만 들어가고 페이지(index.html)는 들어가지 않는다.
# 그래서 실행 폴더에 원본이 있으면 그것을, 없으면 bundle_source.py 에 담아 둔 사본을 상자에 담는다.
BUNDLE_NAME = "app-hub.zip"
BUNDLE_PAGE = "index.html"
BUNDLE_FILES = (BUNDLE_PAGE, "app.py", "dev_app_list.py", "bundle_source.py")
BUNDLE_SKIP_DIRS = ("__pycache__", "tests", "test", "_data")
BUNDLE_SKIP_EXT = (
    ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".zip",
)

try:  # 배포본에 담아 둔 원본 사본 (없으면 실행 폴더의 원본만 쓴다)
    import bundle_source
except Exception:  # noqa: BLE001
    bundle_source = None


def bundle_allowed(rel_path):
    for part in rel_path.replace("\\", "/").split("/"):
        if not part or part.startswith("."):
            return False
        if part in BUNDLE_SKIP_DIRS:
            return False
    return not rel_path.lower().endswith(BUNDLE_SKIP_EXT)


def bundle_files_from_disk(root):
    out = []
    for name in BUNDLE_FILES:
        path = Path(root) / name
        if path.is_file() and bundle_allowed(name):
            out.append((name, str(path)))
    return out


def bundle_bytes_from_source():
    out = {}
    if bundle_source is None:
        return out
    for name, entry in getattr(bundle_source, "FILES", {}).items():
        if not bundle_allowed(name):
            continue
        try:
            out[name] = zlib.decompress(base64.b64decode(entry["z"]))
        except Exception:  # noqa: BLE001
            continue
    return out


def bundle_zip_info(name):
    """같은 원본이면 같은 바이트가 나오도록 시각을 고정한다."""
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


@app.get("/api/bundle")
def bundle():
    """설치 파일(.zip) — 페이지·서버 코드·원본 상자를 담는다."""
    root = Path(__file__).resolve().parent
    buf = io.BytesIO()
    written = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name, path in bundle_files_from_disk(root):
            with open(path, "rb") as fh:
                data = fh.read()
            zf.writestr(bundle_zip_info(name), data,
                        compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
            written.append(name)
        for name, data in sorted(bundle_bytes_from_source().items()):
            if name in written:
                continue
            zf.writestr(bundle_zip_info(name), data,
                        compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
            written.append(name)
    if BUNDLE_PAGE not in written or "app.py" not in written:
        return jsonify(ok=False, message="설치 파일로 담을 원본을 찾지 못했어요."), 500
    return Response(
        buf.getvalue(),
        mimetype="application/zip",
        headers={
            "Content-Disposition": "attachment; filename=%s" % BUNDLE_NAME,
            "Cache-Control": "no-store",
        },
    )


if __name__ == "__main__":
    app.run(debug=True)
