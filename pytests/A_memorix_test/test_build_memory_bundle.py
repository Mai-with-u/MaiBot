from pathlib import Path
from unittest.mock import Mock

import json
import zipfile

import pytest

from scripts.build_memory_bundle import build_bundle
from src.A_memorix.core.runtime.services.bundle_admin_service import MemoryBundleAdminService


def test_curated_bundle_passes_existing_import_validator(tmp_path: Path) -> None:
    source = tmp_path / "source.json"
    target = tmp_path / "guide.amembundle"
    source.write_text(
        json.dumps(
            {
                "package": {"id": "example.guide", "version": "1.0.0", "name": "指南"},
                "docs": [
                    {
                        "id": "item-1",
                        "passage": "示例项目由维护组维护。",
                        "entities": ["示例项目", "维护组"],
                        "triples": [["示例项目", "维护方", "维护组"]],
                        "time_meta": {"event_time": "2026-09-01"},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    manifest = build_bundle(source, target)
    loaded = MemoryBundleAdminService(Mock())._load_bundle(target)

    assert loaded["manifest"]["content_digest"] == manifest["content_digest"]
    assert loaded["knowledge"]["docs"][0]["a_memorix"]["time_meta"]["event_time"] > 0
    with zipfile.ZipFile(target) as archive:
        assert set(archive.namelist()) == {"manifest.json", "knowledge.json", "checksums.json"}


def test_curated_bundle_rejects_duplicate_passage(tmp_path: Path) -> None:
    source = tmp_path / "duplicate.json"
    source.write_text(
        json.dumps(
            {
                "package": {"id": "example.duplicate", "version": "1.0.0", "name": "重复"},
                "docs": [{"id": "a", "passage": "同一事实。"}, {"id": "b", "passage": " 同一事实。 "}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="重复段落内容"):
        build_bundle(source, tmp_path / "duplicate.amembundle")
