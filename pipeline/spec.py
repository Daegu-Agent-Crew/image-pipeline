#!/usr/bin/env python3
"""캐릭터/화풍 레퍼런스 명세(character-spec.json) 로더와 SHA-256 해시 고정 검증.

character-spec.json 한 파일에 여러 레퍼런스(캐릭터 또는 화풍)를 담고,
``reference_image`` 파일의 SHA-256 을 ``reference_sha256`` 에 고정한다.
배치 실행기는 생성을 시작하기 **전에** 이 해시를 대조해, 레퍼런스가
바뀐 상태(해시 불일치)면 즉시 실행을 차단한다.

CLI:
    python -m pipeline.spec pin <image>                 # SHA-256 계산 → JSON 출력
    python -m pipeline.spec verify character-spec.json  # 전체(또는 --spec-id 하나) 검증
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

SPEC_SCHEMA_VERSION = 1
ALLOWED_KINDS = ("character", "style")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

__all__ = [
    "SPEC_SCHEMA_VERSION",
    "ALLOWED_KINDS",
    "SpecError",
    "SpecValidationError",
    "SpecNotFoundError",
    "ReferenceNotFoundError",
    "SpecHashMismatchError",
    "ReferenceSpec",
    "SpecDocument",
    "canonical_json",
    "sha256_bytes",
    "sha256_file",
    "pin_image",
    "load_spec_document",
    "get_spec",
    "resolve_reference_path",
    "verify_reference",
    "load_and_verify",
    "main",
]


class SpecError(Exception):
    """모든 명세 관련 오류의 상위 클래스."""


class SpecValidationError(SpecError):
    """character-spec.json 구조·값이 스키마에 맞지 않음."""


class SpecNotFoundError(SpecError):
    """요청한 spec_id 가 명세 파일에 없음."""


class ReferenceNotFoundError(SpecError):
    """레퍼런스 이미지 파일이 없음."""


class SpecHashMismatchError(SpecError):
    """레퍼런스 이미지의 SHA-256 이 고정값과 다름 — 실행 차단."""


def canonical_json(obj: Any) -> str:
    """해시 계산용 결정적 JSON 직렬화 (키 정렬·공백 제거·UTF-8 유지)."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pin_image(path: str | Path) -> str:
    """레퍼런스 이미지의 SHA-256(소문자 64자리 hex)을 반환."""
    p = Path(path)
    if not p.is_file():
        raise ReferenceNotFoundError(f"reference image not found: {p}")
    return sha256_file(p)


@dataclass(frozen=True)
class ReferenceSpec:
    """character-spec.json 안의 레퍼런스(캐릭터 또는 화풍) 한 건."""

    id: str
    kind: str
    display_name: str
    reference_image: str
    reference_sha256: str
    prompt_tokens: tuple[str, ...]
    forbidden: tuple[str, ...]
    description: str = ""
    defaults: Mapping[str, Any] = field(default_factory=dict)
    attach_reference: bool = True
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def fingerprint(self) -> str:
        """모델 입력에 영향을 주는 고정 요소만 모은 지문 (description 은 제외)."""
        payload = {
            "kind": self.kind,
            "reference_sha256": self.reference_sha256,
            "prompt_tokens": list(self.prompt_tokens),
            "forbidden": list(self.forbidden),
            "defaults": _jsonable(self.defaults),
            "attach_reference": self.attach_reference,
        }
        return sha256_bytes(canonical_json(payload).encode("utf-8"))


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))


@dataclass(frozen=True)
class SpecDocument:
    path: Path
    schema_version: int
    specs: Mapping[str, ReferenceSpec]


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise SpecValidationError(message)


def _validate_spec_entry(spec_id: str, raw: Any) -> ReferenceSpec:
    where = f"specs.{spec_id}"
    _require(isinstance(spec_id, str) and spec_id.strip() != "", f"{where}: spec id must be a non-empty string")
    _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", spec_id) is not None,
             f"{where}: id must match [A-Za-z0-9][A-Za-z0-9._-]*")
    _require(isinstance(raw, dict), f"{where}: must be a JSON object")

    kind = raw.get("kind")
    _require(kind in ALLOWED_KINDS, f"{where}.kind: must be one of {list(ALLOWED_KINDS)} (got {kind!r})")

    display_name = raw.get("display_name", spec_id)
    _require(isinstance(display_name, str) and display_name.strip() != "", f"{where}.display_name: must be a non-empty string")

    reference_image = raw.get("reference_image")
    _require(isinstance(reference_image, str) and reference_image.strip() != "",
             f"{where}.reference_image: must be a non-empty path string (relative to this spec file)")

    reference_sha256 = raw.get("reference_sha256")
    _require(isinstance(reference_sha256, str) and _SHA256_RE.match(reference_sha256) is not None,
             f"{where}.reference_sha256: must be 64 lowercase hex characters "
             f"(pin it with: python -m pipeline.spec pin <image>)")

    prompt_tokens = raw.get("prompt_tokens")
    _require(isinstance(prompt_tokens, list) and len(prompt_tokens) > 0,
             f"{where}.prompt_tokens: must be a non-empty list of prompt token strings")
    for i, token in enumerate(prompt_tokens):
        _require(isinstance(token, str) and token.strip() != "",
                 f"{where}.prompt_tokens[{i}]: each token must be a non-empty string")

    forbidden = raw.get("forbidden")
    _require(isinstance(forbidden, list), f"{where}.forbidden: must be a list (may be empty)")
    for i, token in enumerate(forbidden):
        _require(isinstance(token, str) and token.strip() != "",
                 f"{where}.forbidden[{i}]: each forbidden item must be a non-empty string")

    description = raw.get("description", "")
    _require(isinstance(description, str), f"{where}.description: must be a string")

    defaults = raw.get("defaults", {})
    _require(isinstance(defaults, dict), f"{where}.defaults: must be an object when present")

    attach_reference = raw.get("attach_reference", True)
    _require(isinstance(attach_reference, bool), f"{where}.attach_reference: must be true/false")

    return ReferenceSpec(
        id=spec_id,
        kind=kind,
        display_name=display_name,
        reference_image=reference_image,
        reference_sha256=reference_sha256,
        prompt_tokens=tuple(t.strip() for t in prompt_tokens),
        forbidden=tuple(t.strip() for t in forbidden),
        description=description,
        defaults=dict(defaults),
        attach_reference=attach_reference,
        raw=dict(raw),
    )


def load_spec_document(path: str | Path) -> SpecDocument:
    """character-spec.json 을 읽고 구조를 검증한다 (파일 해시 대조는 verify_reference 가 한다)."""
    p = Path(path)
    if not p.is_file():
        raise SpecValidationError(f"spec file not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SpecValidationError(f"{p}: invalid JSON ({exc})") from exc
    except OSError as exc:
        raise SpecValidationError(f"{p}: cannot read ({exc})") from exc

    _require(isinstance(data, dict), f"{p}: top level must be a JSON object")
    version = data.get("schema_version")
    _require(isinstance(version, int) and not isinstance(version, bool) and version == SPEC_SCHEMA_VERSION,
             f"{p}: schema_version must be {SPEC_SCHEMA_VERSION} (got {version!r})")

    specs_raw = data.get("specs")
    _require(isinstance(specs_raw, dict) and len(specs_raw) > 0,
             f"{p}: 'specs' must be a non-empty object keyed by spec id")

    specs: dict[str, ReferenceSpec] = {}
    for spec_id, raw in specs_raw.items():
        specs[spec_id] = _validate_spec_entry(spec_id, raw)

    return SpecDocument(path=p, schema_version=version, specs=specs)


def get_spec(doc: SpecDocument, spec_id: str) -> ReferenceSpec:
    try:
        return doc.specs[spec_id]
    except KeyError as exc:
        known = ", ".join(sorted(doc.specs)) or "(none)"
        raise SpecNotFoundError(f"spec id '{spec_id}' not found in {doc.path} (available: {known})") from exc


def resolve_reference_path(spec: ReferenceSpec, doc: SpecDocument) -> Path:
    """reference_image 경로를 명세 파일 디렉터리 기준으로 해석한다."""
    ref = Path(spec.reference_image).expanduser()
    if not ref.is_absolute():
        ref = doc.path.resolve().parent / ref
    return ref.resolve()


def verify_reference(spec: ReferenceSpec, doc: SpecDocument) -> Path:
    """레퍼런스 파일 존재 + SHA-256 고정값 일치를 확인. 불일치면 SpecHashMismatchError."""
    ref_path = resolve_reference_path(spec, doc)
    if not ref_path.is_file():
        raise ReferenceNotFoundError(
            f"reference image for spec '{spec.id}' not found: {ref_path} "
            f"(declared as {spec.reference_image!r} in {doc.path})"
        )
    actual = sha256_file(ref_path)
    if actual != spec.reference_sha256:
        raise SpecHashMismatchError(
            f"reference image hash mismatch for spec '{spec.id}': "
            f"pinned {spec.reference_sha256}, actual {actual} ({ref_path}). "
            f"Execution blocked. If the reference was intentionally updated, re-pin it with "
            f"`python -m pipeline.spec pin <image>` and update reference_sha256 in {doc.path}."
        )
    return ref_path


def load_and_verify(spec_file: str | Path, spec_id: str) -> tuple[SpecDocument, ReferenceSpec, Path]:
    """명세 로드 → spec_id 조회 → 레퍼런스 해시 대조까지 한 번에."""
    doc = load_spec_document(spec_file)
    spec = get_spec(doc, spec_id)
    ref_path = verify_reference(spec, doc)
    return doc, spec, ref_path


def _cmd_pin(args: argparse.Namespace) -> int:
    try:
        digest = pin_image(args.image)
    except SpecError as exc:
        print(json.dumps({"ok": False, "code": "pin_failed", "message": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, "path": args.image, "sha256": digest, "bytes": Path(args.image).stat().st_size},
                     ensure_ascii=False))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    try:
        doc = load_spec_document(args.spec_file)
        ids = [args.spec_id] if args.spec_id else sorted(doc.specs)
        results = []
        failed = False
        for spec_id in ids:
            spec = get_spec(doc, spec_id)
            try:
                ref_path = verify_reference(spec, doc)
                results.append({"id": spec_id, "ok": True, "reference": str(ref_path),
                                "sha256": spec.reference_sha256, "fingerprint": spec.fingerprint})
            except SpecError as exc:
                failed = True
                results.append({"id": spec_id, "ok": False, "error": str(exc)})
    except SpecError as exc:
        print(json.dumps({"ok": False, "code": "spec_error", "message": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": not failed, "spec_file": args.spec_file, "results": results}, ensure_ascii=False, indent=2))
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline.spec", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_pin = sub.add_parser("pin", help="print the SHA-256 to pin in character-spec.json")
    p_pin.add_argument("image")
    p_pin.set_defaults(func=_cmd_pin)

    p_verify = sub.add_parser("verify", help="verify pinned reference hashes of a character-spec.json")
    p_verify.add_argument("spec_file")
    p_verify.add_argument("--spec-id", default=None)
    p_verify.set_defaults(func=_cmd_verify)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
