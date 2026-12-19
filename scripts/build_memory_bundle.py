"""从人工整理的 JSON 知识生成可直接安装的 A_Memorix 知识级记忆包。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List

import argparse
import hashlib
import json
import re
import zipfile


KNOWLEDGE_TYPES = {"structured", "narrative", "factual", "quote", "mixed"}


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _normalized_text(value: str) -> str:
    return re.sub(r"[^\S\n]+", " ", value.strip().replace("\r\n", "\n").replace("\r", "\n"))


def _nonempty_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须是非空字符串")
    return value.strip()


def _normalize_time_meta(raw: Dict[str, Any], label: str) -> Dict[str, Any]:
    """按现有记忆库使用的本地时间语义，将日期转为 Unix 时间戳。"""
    result: Dict[str, Any] = {}
    for key in ("event_time", "event_time_start", "event_time_end"):
        value = raw.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, (int, float)):
            result[key] = float(value)
            continue
        if not isinstance(value, str):
            raise ValueError(f"{label}.{key} 必须是日期字符串或时间戳")
        for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
            try:
                parsed = datetime.strptime(value, pattern)
                if key == "event_time_end" and "%H:%M" not in pattern:
                    parsed = parsed.replace(hour=23, minute=59)
                result[key] = parsed.timestamp()
                break
            except ValueError:
                continue
        else:
            raise ValueError(f"{label}.{key} 日期格式无效")
    if result.get("event_time_start", float("-inf")) > result.get("event_time_end", float("inf")):
        raise ValueError(f"{label} 的开始时间晚于结束时间")
    if raw.get("time_granularity"):
        result["time_granularity"] = str(raw["time_granularity"])
    if "time_confidence" in raw:
        confidence = float(raw["time_confidence"])
        if not 0 <= confidence <= 1:
            raise ValueError(f"{label}.time_confidence 必须介于 0 和 1")
        result["time_confidence"] = confidence
    return result


def _normalize_document(raw: Any, index: int) -> Dict[str, Any]:
    label = f"docs[{index}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{label} 必须是对象")
    passage = _nonempty_string(raw.get("passage"), f"{label}.passage")
    if len(passage) > 10000:
        raise ValueError(f"{label}.passage 超过 10000 字符，请按主题拆分")
    doc_id = _nonempty_string(raw.get("id"), f"{label}.id")
    knowledge_type = raw.get("knowledge_type", "factual")
    if knowledge_type not in KNOWLEDGE_TYPES:
        raise ValueError(f"{label}.knowledge_type 必须是 {', '.join(sorted(KNOWLEDGE_TYPES))} 之一")
    entities = raw.get("entities", [])
    triples = raw.get("triples", [])
    if not isinstance(entities, list) or not isinstance(triples, list):
        raise ValueError(f"{label}.entities 和 triples 必须是数组")
    clean_entities = list(dict.fromkeys(_nonempty_string(item, f"{label}.entities") for item in entities))
    clean_triples: List[List[str]] = []
    for triple_index, triple in enumerate(triples):
        if not isinstance(triple, list) or len(triple) != 3:
            raise ValueError(f"{label}.triples[{triple_index}] 必须是三个字符串组成的数组")
        clean_triples.append([_nonempty_string(item, f"{label}.triples[{triple_index}] 的字段") for item in triple])
    time_meta = raw.get("time_meta", {})
    metadata = raw.get("metadata", {})
    if not isinstance(time_meta, dict) or not isinstance(metadata, dict):
        raise ValueError(f"{label}.time_meta 和 metadata 必须是对象")
    metadata = dict(metadata)
    extension = raw.get("a_memorix", {})
    if not isinstance(extension, dict) or not isinstance(extension.get("metadata", {}), dict):
        raise ValueError(f"{label}.a_memorix 及其 metadata 必须是对象")
    for key in ("original_source", "document_id", "section_path", "chunk_index"):
        for location in (raw, extension, metadata, extension.get("metadata", {})):
            if key in location:
                metadata[key] = location[key]
                break
    reserved = {"scope_type", "chat_id", "knowledge_package_id", "knowledge_package_installation_id"}
    if reserved & metadata.keys():
        raise ValueError(f"{label}.metadata 含安装时生成的保留字段")
    return {
        "id": doc_id,
        "passage": passage,
        "extracted_entities": clean_entities,
        "extracted_triples": list(dict.fromkeys(tuple(item) for item in clean_triples)),
        "a_memorix": {
            "knowledge_type": knowledge_type,
            "source": str(raw.get("source", "") or "").strip(),
            "time_meta": _normalize_time_meta(time_meta, f"{label}.time_meta"),
            "metadata": metadata,
        },
    }


def build_bundle(source: Path, output: Path) -> Dict[str, Any]:
    """验证人工知识，并生成与现有导入器兼容的 v1 knowledge 包。"""
    if source.resolve() == output.resolve() or (output.exists() and source.samefile(output)):
        raise ValueError("知识源文件和输出路径必须不同")
    payload = json.loads(source.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError("源文件必须是 JSON 对象")
    package = payload.get("package")
    if not isinstance(package, dict):
        raise ValueError("package 必须是对象")
    package_info = {
        "id": _nonempty_string(package.get("id"), "package.id"),
        "version": _nonempty_string(package.get("version"), "package.version"),
        "name": _nonempty_string(package.get("name"), "package.name"),
        "description": str(package.get("description", "") or "").strip(),
        "author": str(package.get("author", "") or "").strip(),
    }
    raw_docs = payload.get("docs")
    if not isinstance(raw_docs, list) or not raw_docs:
        raise ValueError("docs 必须是非空数组")
    docs = [_normalize_document(raw, index) for index, raw in enumerate(raw_docs)]
    ids = [doc["id"] for doc in docs]
    hashes = [hashlib.sha256(_normalized_text(doc["passage"]).encode("utf-8")).hexdigest() for doc in docs]
    if len(set(ids)) != len(ids):
        raise ValueError("docs 中存在重复 id")
    if len(set(hashes)) != len(hashes):
        raise ValueError("docs 中存在重复段落内容")

    knowledge = {"format": "lpmm_openie", "format_version": 1, "docs": docs}
    content_digest = hashlib.sha256(_json_bytes({"knowledge": knowledge, "state": None})).hexdigest()
    entities = {entity for doc in docs for entity in doc["extracted_entities"]}
    entities.update(value for doc in docs for triple in doc["extracted_triples"] for value in (triple[0], triple[2]))
    relations = {tuple(triple) for doc in docs for triple in doc["extracted_triples"]}
    manifest = {
        "format": "a-memorix-memory-bundle",
        "format_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "content_level": "knowledge",
        "content_digest": content_digest,
        "package": package_info,
        "selector": {"type": "curated", "values": [], "precision": "exact"},
        "counts": {"paragraphs": len(docs), "entities": len(entities), "relations": len(relations)},
        "components": ["knowledge.json"],
        "embedding_fingerprint": None,
        "image_embedding_fingerprint": None,
        "compatibility": {"knowledge_semantics": "lpmm_openie", "minimum_a_memorix_bundle_version": 1},
    }
    members = {"knowledge.json": _json_bytes(knowledge), "manifest.json": _json_bytes(manifest)}
    checksums = {name: hashlib.sha256(content).hexdigest() for name, content in sorted(members.items())}
    members["checksums.json"] = _json_bytes({"algorithm": "sha256", "files": checksums})
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for name, content in members.items():
                archive.writestr(name, content)
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="从 JSON 制作 A_Memorix 记忆包")
    parser.add_argument("source", type=Path, help="整理好的 JSON 知识文件")
    parser.add_argument("output", type=Path, help="输出的 .amembundle 文件")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".amembundle":
        parser.error("输出文件必须使用 .amembundle 扩展名")
    manifest = build_bundle(args.source, args.output)
    print(
        json.dumps(
            {"path": str(args.output), "package": manifest["package"], "counts": manifest["counts"]}, ensure_ascii=False
        )
    )


if __name__ == "__main__":
    main()
