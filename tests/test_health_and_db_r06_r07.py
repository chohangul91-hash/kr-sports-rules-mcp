"""PR 3 (R06·R07) 실패 우선 테스트: /health 정보 노출 차단·FTS 점검 및 DB 무결성 검증."""

from __future__ import annotations

import gzip
import hashlib
import sqlite3
from pathlib import Path

import pytest

from src.db_builder import build_database
from src.mcp_server import (
    _HEALTH_DB_CACHE,
    _ensure_db_ready,
    _get_health_payload,
    search_regulations,
)


def _make_valid_db(tmp_path: Path, name: str = "valid.db") -> Path:
    parsed_dir = tmp_path / f"parsed_{name}"
    parsed_dir.mkdir(exist_ok=True)
    doc = {
        "org_name": "대한체육회",
        "doc_type": "정관",
        "effective_date": "20260101",
        "source_file": "대한체육회_정관_20260101.hwp",
        "file_format": ".hwp",
        "kordoc_converted": True,
        "article_count": 1,
        "annex_count": 0,
        "chunks": [
            {
                "chunk_type": "article",
                "article_num": "제1조",
                "article_title": "목적",
                "chapter": "제1장",
                "content": "제1조(목적) 이 정관은 대한체육회의 조직과 운영을 정한다.",
                "has_table": False,
            }
        ],
    }
    import json

    (parsed_dir / "doc.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    db_path = tmp_path / name
    build_database(parsed_json_dir=parsed_dir, db_path=db_path)
    return db_path


def test_r07_health_hides_user_input_and_includes_db_version(tmp_path: Path, monkeypatch) -> None:
    """R07: /health는 top_not_found_orgs를 노출하지 않고 db_version·db_built_at·fts_ok를 포함해야 한다."""
    db_path = _make_valid_db(tmp_path)
    monkeypatch.setenv("SPORTS_RULES_DB_PATH", str(db_path))
    _HEALTH_DB_CACHE["key"] = None
    _HEALTH_DB_CACHE["stats"] = None

    # 사용자 입력이 포함된 NOT_FOUND 유발
    search_regulations(query="없는검색어", org_name="비밀사용자입력단체XYZ")

    payload, code = _get_health_payload()
    assert code == 200
    assert payload["status"] == "ok"
    assert "db_version" in payload and len(payload["db_version"]) >= 8
    assert "db_built_at" in payload
    assert payload.get("fts_ok") is True
    assert "top_not_found_orgs" not in payload.get("telemetry", {})
    assert "비밀사용자입력단체XYZ" not in str(payload)


def test_r07_health_503_on_fts_corruption_without_raw_exception(tmp_path: Path, monkeypatch) -> None:
    """R07: FTS 테이블 손상/누락 시 /health는 503을 반환하고 내부 예외 원문을 숨겨야 한다."""
    bad_db = tmp_path / "broken_fts.db"
    conn = sqlite3.connect(str(bad_db))
    conn.execute("CREATE TABLE regulations (id INTEGER PRIMARY KEY, org_name TEXT, is_latest INTEGER)")
    conn.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    monkeypatch.setenv("SPORTS_RULES_DB_PATH", str(bad_db))
    _HEALTH_DB_CACHE["key"] = None
    _HEALTH_DB_CACHE["stats"] = None

    payload, code = _get_health_payload()
    assert code == 503
    assert payload["status"] == "error"
    assert payload["error"] == "database_unavailable"
    assert "no such table" not in str(payload).lower()


def test_r06_ensure_db_ready_rejects_bad_sha256_and_preserves_existing(tmp_path: Path, monkeypatch) -> None:
    """R06: .sha256 불일치 시 다운로드를 거부하고 기존 정상 DB를 유지해야 한다."""
    valid_db = _make_valid_db(tmp_path, "seed.db")
    gz_path = tmp_path / "remote.db.gz"
    with open(valid_db, "rb") as fin, gzip.open(gz_path, "wb") as fout:
        fout.write(fin.read())
    sha_path = tmp_path / "remote.db.gz.sha256"
    sha_path.write_text("0" * 64 + "  remote.db.gz\n", encoding="utf-8")

    target_db = tmp_path / "live" / "sports_rules.db"
    target_db.parent.mkdir()
    target_db.write_bytes(valid_db.read_bytes())
    orig_hash = hashlib.sha256(target_db.read_bytes()).hexdigest()

    monkeypatch.setenv("SPORTS_RULES_DB_PATH", str(target_db))
    monkeypatch.setenv("SPORTS_RULES_DB_URL", gz_path.as_uri())

    with pytest.raises(ValueError, match="SHA-256"):
        _ensure_db_ready(force_download=True)

    assert target_db.exists()
    assert hashlib.sha256(target_db.read_bytes()).hexdigest() == orig_hash


def test_r06_ensure_db_ready_rejects_missing_schema_and_min_regs(tmp_path: Path, monkeypatch) -> None:
    """R06: 스키마/FTS가 빠졌거나 최소 규정 수 미달인 SQLite DB는 교체를 거부해야 한다."""
    # 1) 스키마 없는 빈 SQLite DB
    empty_db = tmp_path / "empty.db"
    conn = sqlite3.connect(str(empty_db))
    conn.execute("CREATE TABLE dummy (x INTEGER)")
    conn.commit()
    conn.close()

    empty_gz = tmp_path / "empty.db.gz"
    with open(empty_db, "rb") as fin, gzip.open(empty_gz, "wb") as fout:
        fout.write(fin.read())
    (tmp_path / "empty.db.gz.sha256").write_text(
        f"{hashlib.sha256(empty_gz.read_bytes()).hexdigest()}  empty.db.gz\n",
        encoding="utf-8",
    )

    target1 = tmp_path / "case1" / "sports_rules.db"
    monkeypatch.setenv("SPORTS_RULES_DB_PATH", str(target1))
    monkeypatch.setenv("SPORTS_RULES_DB_URL", empty_gz.as_uri())
    with pytest.raises(ValueError, match="스키마|테이블"):
        _ensure_db_ready()
    assert not target1.exists()

    # 2) 최소 규정 수 미달 차단
    valid_db = _make_valid_db(tmp_path, "small.db")
    small_gz = tmp_path / "small.db.gz"
    with open(valid_db, "rb") as fin, gzip.open(small_gz, "wb") as fout:
        fout.write(fin.read())
    (tmp_path / "small.db.gz.sha256").write_text(
        f"{hashlib.sha256(small_gz.read_bytes()).hexdigest()}  small.db.gz\n",
        encoding="utf-8",
    )
    target2 = tmp_path / "case2" / "sports_rules.db"
    monkeypatch.setenv("SPORTS_RULES_DB_PATH", str(target2))
    monkeypatch.setenv("SPORTS_RULES_DB_URL", small_gz.as_uri())
    monkeypatch.setenv("SPORTS_RULES_MIN_REGS", "50")
    with pytest.raises(ValueError, match="최소 규정 수"):
        _ensure_db_ready()
    assert not target2.exists()
