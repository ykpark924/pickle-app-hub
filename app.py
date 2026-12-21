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
import tempfile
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
APP_VERSION = "2026.12.21-r4"


def data_dir():
    """지금 실행 폴더의 데이터 자리 (시험에서는 app.config 로 바꿔 끼운다).

    실행 폴더에 쓸 수 없으면(스토어 사본처럼 읽기만 되는 자리) 임시 폴더를 쓴다.
    """
    given = app.config.get("DATA_DIR") or os.environ.get("DATA_DIR")
    if given:
        return given
    near = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_data")
    try:
        os.makedirs(near, exist_ok=True)
        return near
    except OSError:
        return os.path.join(tempfile.gettempdir(), "pickle-empty-space")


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
    owner = is_owner(role)
    can_use = bool(user_id) and role in ("owner", "member")
    payload = dict(
        ok=True,
        role=role,
        is_owner=owner,
        can_edit=can_use,
        my_user_id=user_id,
        app_version=APP_VERSION,
        now=now_ms(),
    )
    try:
        conn = get_db()
        try:
            if can_use:
                record_visitor(conn, user_id, role)
            if owner:
                payload["owner_stats"] = owner_stats(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        pass  # 기록을 못 남겨도 화면은 뜨게 한다
    return jsonify(payload)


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

# 스토어 사본처럼 실행 폴더에 페이지 파일도 bundle_source.py 도 없을 때를 쓰는 페이지 사본.
# tools/build_ah_bundle_source.py 가 다시 만든다 (손으로 고치지 않는다).
# ==== PAGE-EMBED START ====
BUNDLED_PAGE_Z = (
    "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"
    "HGDCNDylNDNIckpPneuZyI4PJk5N9JwZGBywwD2VzWT602PuIY82zSvEaehsM60vYDMtGEmCZyZeJzrb15ew/gM/2tUP2Z07rFSx"
    "eyNnf+v7Sv/gk0ueDb0W/pszIB5W2i/aFMyv+6MS+2Yk0zvWM5Zxk0yxDEwdKvZ699F5fktz9+H3zbvzJxn00TFQEiwZ2mH+VjJk"
    "jvQupHSz7WSK/fZ77S5LAY57x9tH6TB1hmPUbGuyn1mTB9786CHxDuxUkesd2aRMd5yCdyXRkF7tINOBBlkwSVvVTKOzfRL2Vttq"
    "xhN6sFzc/kO6uJ0onSCjy2Nl+eOEbJ5g54DU2t8i4pu3axnx7xSnQ6g2eFCvuLCS4mZkQy7ICmpNO3uJDUPOvYSffwsOYLtetwDl"
    "BiE/FcntES817jw+STllqqLhC04TNPYB1bGcGBIRzWb3j4gG2Nj/EktCT3GBM7rJMXMrZtwfEJdOJ7K9iV48t99nGxYTY+ey5854"
    "o3ieXWqXMdZP3UYS1A10Dy0bCV6jpJuUZoABDRqTIQBTrLCGQiozaCTsOZJLLsw9lJ65nG9TIs8xzCNhWWBk2kRfOu6F1z4YDT3S"
    "FJ1Q7U7bFGqwYBZJO8lbYZHVU0NnzvSes0SoVb6h49RYfh+0z9KJbRyJ4Q4crqye3NH5SVU1C6LOZ032e7a7SMkJvyPvN/s5kWml"
    "wO57Vuhoj4Gz2dhZ5y5h7vMqAo6R0lM6XYJgHcDnw0k4gzn3cWyvnT5HXhULPk1NHtgnKHg7z3nKIhcJO//Y40Y66pCMNNc13M2K"
    "2Ax3swo+aIzDPyV5RigqomGQyjmRUeie1PiRdOs2TI/chgfIS9ZtWvogIuiqIo1E5MpURMBju/TU7EjEU6onMvrfX964A1BAD6wz"
    "bmTTZCPg4Bl/mR+4Zz3WrHfAYo4Icon8QFxERpvrC82tbaHxv3Ya1xbhvd2Hj+146spi44PtxtePgWXWdh8+bH6+3FxYG+7WGCzd"
    "AIwfLDwv4ADGT54ewqbjYyjfGKfXxCcZiTQe7jRv7Qh71x/srdwTmh88aP7pfvP2stBcXI0IlDJHM41vPuTx4RkB6x6R7uHHmbIM"
    "SzDzdP6O5wUqt6xXKLnRt6qqKRelcbw0ZzUAiTa1IWQewJNHKDwa88sCoAeAdK8hbUSW7i/D3bSHlmML5OA0hYD8DAcA+tziI94A"
    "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"
)
# ==== PAGE-EMBED END ====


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
    if bundle_source is not None:
        for name, entry in getattr(bundle_source, "FILES", {}).items():
            if not bundle_allowed(name):
                continue
            try:
                out[name] = zlib.decompress(base64.b64decode(entry["z"]))
            except Exception:  # noqa: BLE001
                continue
    if BUNDLE_PAGE not in out and BUNDLED_PAGE_Z:
        try:
            out[BUNDLE_PAGE] = zlib.decompress(base64.b64decode(BUNDLED_PAGE_Z))
        except Exception:  # noqa: BLE001
            pass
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
