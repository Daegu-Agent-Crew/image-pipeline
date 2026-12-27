#!/usr/bin/env python3
"""장면(scene) 배치 생성기 — `images` CLI 호출 + 해시 고정 검증 + 재시도·캐시·영수증.

흐름:
  1. character-spec.json 로드 → 레퍼런스 SHA-256 대조 (불일치면 아무것도 생성하지 않고 차단)
  2. scenes.json 의 각 장면마다 최종 프롬프트 + 입력 해시(프롬프트·레퍼런스 해시·고정 토큰·금지 요소) 계산
  3. 캐시 manifest 에 같은 입력 해시의 산출물이 있고 파일 해시가 일치하면 건너뜀 (cached)
  4. 아니면 `images --prompt <...> [--edit <ref>]... --out <...>` 호출
     실패 시 지수 백오프(backoff_base * 2^(n-1), 상한 backoff_max)로 재시도
  5. 결과를 manifest.json(캐시) 과 receipt.json(영수증: 입력 해시·출력 경로·출력 SHA-256·소요시간·상태)에 기록

scenes.json 최소 예:
    {
      "schema_version": 1,
      "spec_id": "my-mascot",
      "defaults": {"use_reference": true},
      "scenes": [
        {"id": "scene-01", "prompt": "standing at a harbor at dawn, full body", "out": "scene-01.png"}
      ]
    }

CLI:
    python -m pipeline.run_batch --spec demo/character-spec.json --scenes demo/scenes.json \\
        --out-dir demo/out --workspace-root /path/to/workspace
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Sequence

_PKG_ROOT = Path(__file__).resolve().parent.parent
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from pipeline import PIPELINE_NAME, PIPELINE_VERSION  # noqa: E402
from pipeline import spec as spec_mod  # noqa: E402
from pipeline.spec import (  # noqa: E402
    ReferenceNotFoundError,
    ReferenceSpec,
    SpecDocument,
    SpecError,
    SpecHashMismatchError,
    SpecValidationError,
    canonical_json,
    get_spec,
    load_spec_document,
    resolve_reference_path,
    sha256_bytes,
    sha256_file,
    verify_reference,
)

RECEIPT_SCHEMA_VERSION = "1.0"
MANIFEST_SCHEMA_VERSION = 1
SCENES_SCHEMA_VERSION = 1
INPUT_SCHEMA_VERSION = 1

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_BASE = 2.0
DEFAULT_BACKOFF_MAX = 30.0
DEFAULT_TIMEOUT_S = 420.0

SCENE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

__all__ = [
    "Scene",
    "PreparedScene",
    "InvocationResult",
    "BatchInputError",
    "load_scenes",
    "build_prompt",
    "compute_input_hash",
    "parse_images_envelope",
    "build_images_command",
    "run_batch",
    "verify_receipt",
    "main",
]


class BatchInputError(SpecError):
    """scenes.json 또는 실행 인자가 잘못됨."""


@dataclass(frozen=True)
class Scene:
    id: str
    prompt: str
    out: str
    use_reference: bool = True
    extra_references: tuple[str, ...] = ()
    extra_reference_dir: Path | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedScene:
    scene: Scene
    final_prompt: str
    references: tuple[dict[str, Any], ...]
    input_hash: str
    out_rel: str


@dataclass
class InvocationResult:
    ok: bool
    returncode: int | None
    code: str | None
    message: str | None
    reported_path: str | None
    duration_s: float
    stdout: str = ""
    stderr: str = ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _normalize_out_rel(raw: str, scene_id: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise BatchInputError(f"scene '{scene_id}': 'out' must be a non-empty relative path")
    p = PurePosixPath(raw.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts:
        raise BatchInputError(f"scene '{scene_id}': 'out' must stay inside out_dir (got {raw!r})")
    normalized = str(p)
    if not normalized or normalized == ".":
        raise BatchInputError(f"scene '{scene_id}': 'out' must name a file")
    return normalized


def load_scenes(path: str | Path, spec_id: str | None = None) -> tuple[list[Scene], dict[str, Any], str | None]:
    """scenes.json 을 읽어 Scene 목록과 최상위 defaults, spec_id 를 돌려준다."""
    p = Path(path)
    if not p.is_file():
        raise BatchInputError(f"scenes file not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BatchInputError(f"{p}: invalid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise BatchInputError(f"{p}: top level must be a JSON object")
    version = data.get("schema_version", SCENES_SCHEMA_VERSION)
    if version != SCENES_SCHEMA_VERSION:
        raise BatchInputError(f"{p}: schema_version must be {SCENES_SCHEMA_VERSION} (got {version!r})")

    defaults = data.get("defaults", {})
    if not isinstance(defaults, dict):
        raise BatchInputError(f"{p}: 'defaults' must be an object")
    default_use_reference = defaults.get("use_reference", True)
    if not isinstance(default_use_reference, bool):
        raise BatchInputError(f"{p}: defaults.use_reference must be true/false")

    raw_scenes = data.get("scenes")
    if not isinstance(raw_scenes, list) or len(raw_scenes) == 0:
        raise BatchInputError(f"{p}: 'scenes' must be a non-empty list")

    base_dir = p.resolve().parent
    scenes: list[Scene] = []
    seen: set[str] = set()
    for i, raw in enumerate(raw_scenes):
        where = f"{p}: scenes[{i}]"
        if not isinstance(raw, dict):
            raise BatchInputError(f"{where}: must be an object")
        sid = raw.get("id")
        if not isinstance(sid, str) or SCENE_ID_RE.match(sid) is None:
            raise BatchInputError(f"{where}.id: must match [A-Za-z0-9][A-Za-z0-9._-]*")
        if sid in seen:
            raise BatchInputError(f"{where}.id: duplicate scene id '{sid}'")
        seen.add(sid)

        prompt = raw.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise BatchInputError(f"{where}.prompt: must be a non-empty string")

        out_rel = _normalize_out_rel(raw.get("out", f"{sid}.png"), sid)

        use_ref = raw.get("use_reference", default_use_reference)
        if not isinstance(use_ref, bool):
            raise BatchInputError(f"{where}.use_reference: must be true/false")

        extra = raw.get("extra_references", [])
        if not isinstance(extra, list) or not all(isinstance(e, str) and e.strip() for e in extra):
            raise BatchInputError(f"{where}.extra_references: must be a list of non-empty path strings")

        metadata = raw.get("metadata", {})
        if not isinstance(metadata, dict):
            raise BatchInputError(f"{where}.metadata: must be an object")

        scenes.append(
            Scene(
                id=sid,
                prompt=prompt.strip(),
                out=out_rel,
                use_reference=use_ref,
                extra_references=tuple(extra),
                extra_reference_dir=base_dir,
                metadata=dict(metadata),
            )
        )

    file_spec_id = data.get("spec_id")
    if file_spec_id is not None and not isinstance(file_spec_id, str):
        raise BatchInputError(f"{p}: 'spec_id' must be a string")
    return scenes, dict(defaults), (spec_id or file_spec_id)


def build_prompt(scene_prompt: str, spec: ReferenceSpec, *, use_reference: bool) -> str:
    """장면 프롬프트 + 고정 정체성 토큰 + 레퍼런스 지시 + 금지 요소를 결정적으로 조립."""
    parts: list[str] = [" ".join(scene_prompt.split())]
    tokens = [t.strip() for t in spec.prompt_tokens if t.strip()]
    if tokens:
        label = "Character lock" if spec.kind == "character" else "Style lock"
        parts.append(f"{label} (always keep these exact traits): " + "; ".join(tokens) + ".")
    if use_reference and spec.attach_reference:
        subject = "character" if spec.kind == "character" else "art style"
        parts.append(
            f"The attached reference image defines this exact {subject}; "
            "reproduce its design, proportions, colors and style faithfully and do not redesign it."
        )
    forbidden = [f.strip() for f in spec.forbidden if f.strip()]
    if forbidden:
        parts.append("Never include: " + ", ".join(forbidden) + ".")
    return " ".join(parts)


def compute_input_hash(*, spec_id: str, spec_fingerprint: str, prompt: str, references: Sequence[dict]) -> str:
    """모델에 들어가는 입력 전체의 결정적 해시. 레퍼런스 순서까지 반영한다."""
    payload = {
        "pipeline": PIPELINE_NAME,
        "input_schema": INPUT_SCHEMA_VERSION,
        "spec_id": spec_id,
        "spec_fingerprint": spec_fingerprint,
        "prompt": prompt,
        "references": [{"role": r["role"], "sha256": r["sha256"]} for r in references],
    }
    return sha256_bytes(canonical_json(payload).encode("utf-8"))


def _cli_path(path: Path, workspace_root: Path) -> str:
    """images CLI 에 넘길 경로. workspace_root 안이면 상대 경로, 밖이면 절대 경로."""
    try:
        return os.path.relpath(path, workspace_root)
    except ValueError:
        return str(path)


def _prepare_scenes(
    scenes: Sequence[Scene],
    spec: ReferenceSpec,
    doc: SpecDocument,
    workspace_root: Path,
    out_dir: Path,
) -> list[PreparedScene]:
    spec_ref_path = resolve_reference_path(spec, doc)  # verify_reference 로 이미 존재·해시 확인됨
    prepared: list[PreparedScene] = []
    for scene in scenes:
        refs: list[dict[str, Any]] = []
        if scene.use_reference and spec.attach_reference:
            refs.append({
                "role": "spec-reference",
                "declared_path": spec.reference_image,
                "abs_path": spec_ref_path,
                "cli_path": _cli_path(spec_ref_path, workspace_root),
                "sha256": sha256_file(spec_ref_path),
            })
        for raw_ref in scene.extra_references:
            ref_path = Path(raw_ref).expanduser()
            if not ref_path.is_absolute():
                ref_path = (scene.extra_reference_dir or Path.cwd()) / ref_path
            ref_path = ref_path.resolve()
            if not ref_path.is_file():
                raise ReferenceNotFoundError(
                    f"scene '{scene.id}': extra reference not found: {ref_path} (declared as {raw_ref!r})"
                )
            refs.append({
                "role": "extra-reference",
                "declared_path": raw_ref,
                "abs_path": ref_path,
                "cli_path": _cli_path(ref_path, workspace_root),
                "sha256": sha256_file(ref_path),
            })
        final_prompt = build_prompt(scene.prompt, spec, use_reference=scene.use_reference)
        input_hash = compute_input_hash(
            spec_id=spec.id,
            spec_fingerprint=spec.fingerprint,
            prompt=final_prompt,
            references=refs,
        )
        prepared.append(PreparedScene(
            scene=scene,
            final_prompt=final_prompt,
            references=tuple(refs),
            input_hash=input_hash,
            out_rel=scene.out,
        ))
    return prepared


def parse_images_envelope(stdout: str) -> dict[str, Any] | None:
    """images CLI 의 JSON 봉투({"ok": ..., "data": {"path": ...}})를 찾아 파싱."""
    if not stdout:
        return None
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "ok" in parsed:
            return parsed
    try:
        parsed = json.loads(stdout.strip())
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) and "ok" in parsed else None


def build_images_command(
    images_cmd: str | Sequence[str],
    prompt: str,
    references: Sequence[dict[str, Any]],
    out_cli: str,
) -> list[str]:
    """`images --prompt <p> [--edit <ref>]... --out <out>` 인자 목록."""
    base = shlex.split(images_cmd) if isinstance(images_cmd, str) else list(images_cmd)
    if not base:
        raise BatchInputError("images command is empty")
    cmd = [*base, "--prompt", prompt]
    for ref in references:
        cmd.extend(["--edit", ref["cli_path"]])
    cmd.extend(["--out", out_cli])
    return cmd


def _invoke_images(cmd: list[str], *, timeout_s: float, cwd: Path) -> InvocationResult:
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, cwd=str(cwd))
    except FileNotFoundError as exc:
        return InvocationResult(False, None, "cli_not_found", f"images CLI not found: {exc}", None,
                                time.monotonic() - t0)
    except subprocess.TimeoutExpired:
        return InvocationResult(False, None, "timeout", f"images CLI timed out after {timeout_s}s", None,
                                time.monotonic() - t0)
    except OSError as exc:
        return InvocationResult(False, None, "os_error", str(exc), None, time.monotonic() - t0)

    duration = time.monotonic() - t0
    envelope = parse_images_envelope(proc.stdout)
    if envelope is None:
        msg = (proc.stderr or proc.stdout or "").strip()[:500]
        if proc.returncode == 0:
            return InvocationResult(False, proc.returncode, "unparseable_output",
                                    f"images CLI printed no JSON envelope (stdout: {msg!r})", None, duration,
                                    proc.stdout, proc.stderr)
        return InvocationResult(False, proc.returncode, "nonzero_exit",
                                f"images CLI exited with {proc.returncode}: {msg}", None, duration,
                                proc.stdout, proc.stderr)

    ok = envelope.get("ok") is True and proc.returncode == 0
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    reported_path = data.get("path") if isinstance(data.get("path"), str) else None
    if not ok:
        code = envelope.get("code") if isinstance(envelope.get("code"), str) else "images_error"
        message = envelope.get("message") if isinstance(envelope.get("message"), str) else "images CLI returned ok=false"
        return InvocationResult(False, proc.returncode, code, message, reported_path, duration,
                                proc.stdout, proc.stderr)
    return InvocationResult(True, proc.returncode, None, None, reported_path, duration, proc.stdout, proc.stderr)


def _load_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": MANIFEST_SCHEMA_VERSION, "entries": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"schema_version": MANIFEST_SCHEMA_VERSION, "entries": {}}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        return {"schema_version": MANIFEST_SCHEMA_VERSION, "entries": {}}
    data.setdefault("schema_version", MANIFEST_SCHEMA_VERSION)
    return data


def _check_cache(
    manifest: dict[str, Any],
    out_dir: Path,
    input_hash: str,
    requested_rel: str,
) -> tuple[Path, str] | None:
    """캐시 적중 시 (요청된 출력 경로, 파일 SHA-256)을 돌려준다. 없거나 오염됐으면 None."""
    entry = manifest["entries"].get(input_hash)
    if not isinstance(entry, dict):
        return None
    src_rel = entry.get("out")
    src_sha = entry.get("out_sha256")
    if not isinstance(src_rel, str) or not isinstance(src_sha, str):
        return None
    src = out_dir / src_rel
    if not src.is_file() or sha256_file(src) != src_sha:
        return None
    requested = out_dir / requested_rel
    if requested.resolve() == src.resolve():
        return requested, src_sha
    # 같은 입력을 다른 파일명으로 요청 → 재생성 없이 복사
    requested.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, requested)
    copied_sha = sha256_file(requested)
    if copied_sha != src_sha:
        return None
    return requested, copied_sha


def _public_ref(ref: dict[str, Any]) -> dict[str, Any]:
    """영수증에 남길 레퍼런스 정보 (기계 절대 경로 제외)."""
    return {"role": ref["role"], "path": ref["declared_path"], "sha256": ref["sha256"]}


def run_batch(
    *,
    spec_file: str | Path,
    spec_id: str,
    scenes_file: str | Path,
    out_dir: str | Path,
    receipt_path: str | Path | None = None,
    manifest_path: str | Path | None = None,
    images_cmd: str | Sequence[str] = "images",
    workspace_root: str | Path | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_base: float = DEFAULT_BACKOFF_BASE,
    backoff_max: float = DEFAULT_BACKOFF_MAX,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    force: bool = False,
    dry_run: bool = False,
    only: Sequence[str] | None = None,
    fail_fast: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """장면 배치를 실행하고 receipt dict 를 반환한다 (dry_run 이 아니면 파일도 기록)."""
    if log_fn is None:
        log_fn = lambda message: print(message, file=sys.stderr)  # noqa: E731
    if max_attempts < 1:
        raise BatchInputError("max_attempts must be >= 1")

    started = time.monotonic()
    started_at = _now_iso()

    # 1) 명세 로드 + 레퍼런스 해시 대조 — 불일치면 여기서 예외로 차단(이미지 호출 0회)
    doc = load_spec_document(spec_file)
    spec = get_spec(doc, spec_id)
    verify_reference(spec, doc)

    # 2) 장면 로드
    scenes, _defaults, file_spec_id = load_scenes(scenes_file, spec_id=None)
    if file_spec_id not in (None, spec.id):
        raise BatchInputError(
            f"scenes file declares spec_id '{file_spec_id}' but this run uses spec '{spec.id}'"
        )
    if only:
        wanted = list(only)
        by_id = {s.id: s for s in scenes}
        missing = [sid for sid in wanted if sid not in by_id]
        if missing:
            raise BatchInputError(f"--only: unknown scene id(s): {', '.join(missing)}")
        scenes = [by_id[sid] for sid in wanted]

    out_path = Path(out_dir)
    if not dry_run:
        out_path.mkdir(parents=True, exist_ok=True)
    workspace = Path(workspace_root).resolve() if workspace_root else Path.cwd().resolve()

    prepared = _prepare_scenes(scenes, spec, doc, workspace, out_path)

    manifest_file = Path(manifest_path) if manifest_path else out_path / "manifest.json"
    receipt_file = Path(receipt_path) if receipt_path else out_path / "receipt.json"
    manifest = _load_manifest(manifest_file)

    images_cmd_str = images_cmd if isinstance(images_cmd, str) else " ".join(shlex.quote(c) for c in images_cmd)

    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "tool": {"name": PIPELINE_NAME, "version": PIPELINE_VERSION},
        "started_at": started_at,
        "finished_at": None,
        "duration_s": None,
        "dry_run": dry_run,
        "spec": {
            "file": str(spec_file),
            "spec_id": spec.id,
            "kind": spec.kind,
            "display_name": spec.display_name,
            "reference_image": spec.reference_image,
            "reference_sha256": spec.reference_sha256,
            "fingerprint": spec.fingerprint,
        },
        "scenes_file": str(scenes_file),
        "out_dir": str(out_dir),
        "images_cmd": images_cmd_str,
        "summary": {},
        "scenes": [],
    }

    def write_receipt() -> None:
        receipt["summary"] = _summarize(receipt["scenes"])
        if dry_run:
            return
        receipt["finished_at"] = _now_iso()
        receipt["duration_s"] = round(time.monotonic() - started, 3)
        _write_json_atomic(receipt_file, receipt)

    for index, item in enumerate(prepared, start=1):
        scene = item.scene
        prefix = f"[{index}/{len(prepared)}] {scene.id}"
        entry: dict[str, Any] = {
            "id": scene.id,
            "status": "planned" if dry_run else "pending",
            "input_hash": item.input_hash,
            "out": item.out_rel,
            "out_sha256": None,
            "out_bytes": None,
            "attempts": 0,
            "duration_s": 0.0,
            "error": None,
            "prompt": item.final_prompt,
            "references": [_public_ref(r) for r in item.references],
            "metadata": scene.metadata,
        }

        if dry_run:
            hit = _peek_cache(manifest, out_path, item.input_hash, item.out_rel) if not force else False
            entry["cache_hit"] = hit
            entry["command"] = build_images_command(
                images_cmd, item.final_prompt, item.references, _cli_path(out_path / item.out_rel, workspace)
            )
            receipt["scenes"].append(entry)
            log_fn(f"{prefix}: plan (cache_hit={hit})")
            continue

        # 3) 캐시 확인
        if not force:
            cached = _check_cache(manifest, out_path, item.input_hash, item.out_rel)
            if cached is not None:
                cached_path, cached_sha = cached
                entry.update({
                    "status": "cached",
                    "out_sha256": cached_sha,
                    "out_bytes": cached_path.stat().st_size,
                })
                receipt["scenes"].append(entry)
                log_fn(f"{prefix}: cached ({item.out_rel})")
                write_receipt()
                continue

        # 4) images CLI 호출 (+ 지수 백오프 재시도)
        target = out_path / item.out_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        out_cli = _cli_path(target, workspace)
        cmd = build_images_command(images_cmd, item.final_prompt, item.references, out_cli)

        scene_started = time.monotonic()
        last_error: dict[str, Any] | None = None
        succeeded = False
        attempts = 0
        for attempt in range(1, max_attempts + 1):
            attempts = attempt
            result = _invoke_images(cmd, timeout_s=timeout_s, cwd=workspace)
            if result.ok:
                if target.is_file() and target.stat().st_size > 0:
                    succeeded = True
                    log_fn(f"{prefix}: attempt {attempt} ok in {result.duration_s:.1f}s")
                    break
                last_error = {
                    "code": "missing_output",
                    "message": f"images CLI reported success but output is missing or empty: {target}",
                }
                log_fn(f"{prefix}: attempt {attempt} failed ({last_error['code']})")
            else:
                last_error = {"code": result.code or "images_error", "message": result.message or "unknown error"}
                log_fn(f"{prefix}: attempt {attempt} failed ({last_error['code']}: {last_error['message']})")
            if attempt < max_attempts:
                delay = min(backoff_max, backoff_base * (2 ** (attempt - 1)))
                log_fn(f"{prefix}: retrying in {delay:g}s")
                sleep_fn(delay)

        entry["attempts"] = attempts
        entry["duration_s"] = round(time.monotonic() - scene_started, 3)

        if succeeded:
            digest = sha256_file(target)
            size = target.stat().st_size
            manifest["entries"][item.input_hash] = {
                "scene_id": scene.id,
                "out": item.out_rel,
                "out_sha256": digest,
                "out_bytes": size,
                "created_at": _now_iso(),
                "duration_s": entry["duration_s"],
                "spec_id": spec.id,
                "spec_fingerprint": spec.fingerprint,
                "prompt": item.final_prompt,
            }
            _write_json_atomic(manifest_file, manifest)
            entry.update({"status": "generated", "out_sha256": digest, "out_bytes": size})
        else:
            entry.update({"status": "failed", "error": last_error})
            if target.exists() and target.stat().st_size == 0:
                target.unlink(missing_ok=True)
            log_fn(f"{prefix}: FAILED after {attempts} attempt(s)")

        receipt["scenes"].append(entry)
        write_receipt()
        if not succeeded and fail_fast:
            break

    write_receipt()
    return receipt


def _peek_cache(manifest: dict[str, Any], out_dir: Path, input_hash: str, requested_rel: str) -> bool:
    entry = manifest["entries"].get(input_hash)
    if not isinstance(entry, dict):
        return False
    src_rel = entry.get("out")
    src_sha = entry.get("out_sha256")
    if not isinstance(src_rel, str) or not isinstance(src_sha, str):
        return False
    src = out_dir / src_rel
    if not src.is_file():
        return False
    if sha256_file(src) != src_sha:
        return False
    return True


def _summarize(entries: Sequence[dict[str, Any]]) -> dict[str, int]:
    summary = {"total": len(entries), "generated": 0, "cached": 0, "failed": 0, "planned": 0}
    for entry in entries:
        status = entry.get("status")
        if status in summary and status != "total":
            summary[status] += 1
    return summary


def verify_receipt(receipt_path: str | Path, *, base_dir: str | Path | None = None) -> dict[str, Any]:
    """영수증에 기록된 출력 경로·SHA-256 을 디스크와 다시 대조한다."""
    p = Path(receipt_path)
    if not p.is_file():
        return {"ok": False, "checked": 0, "failures": [{"error": f"receipt not found: {p}"}]}
    try:
        receipt = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"ok": False, "checked": 0, "failures": [{"error": f"invalid JSON: {exc}"}]}
    base = Path(base_dir).resolve() if base_dir else Path.cwd().resolve()
    out_dir = Path(receipt.get("out_dir", "out"))
    if not out_dir.is_absolute():
        out_dir = base / out_dir
    failures: list[dict[str, Any]] = []
    checked = 0
    for entry in receipt.get("scenes", []):
        if entry.get("status") not in ("generated", "cached"):
            continue
        checked += 1
        out_rel = entry.get("out")
        expected = entry.get("out_sha256")
        if not out_rel or not expected:
            failures.append({"id": entry.get("id"), "error": "missing out or out_sha256 in receipt"})
            continue
        target = out_dir / out_rel
        if not target.is_file():
            failures.append({"id": entry.get("id"), "path": str(out_rel), "error": "file missing"})
            continue
        actual = sha256_file(target)
        if actual != expected:
            failures.append({"id": entry.get("id"), "path": str(out_rel),
                             "error": "sha256 mismatch", "expected": expected, "actual": actual})
    return {"ok": not failures, "checked": checked, "failures": failures}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline.run_batch",
        description="character-spec.json 으로 레퍼런스를 고정하고 scenes.json 을 배치 생성한다.",
    )
    parser.add_argument("--spec", help="character-spec.json 경로")
    parser.add_argument("--spec-id", default=None, help="사용할 spec id (scenes.json 의 spec_id 보다 우선)")
    parser.add_argument("--scenes", help="scenes.json 경로")
    parser.add_argument("--out-dir", default="out", help="생성 이미지·manifest·receipt 를 둘 디렉터리")
    parser.add_argument("--receipt", default=None, help="영수증 경로 (기본: <out-dir>/receipt.json)")
    parser.add_argument("--manifest", default=None, help="캐시 manifest 경로 (기본: <out-dir>/manifest.json)")
    parser.add_argument("--images-cmd", default="images", help="images CLI 실행 문자열 (기본: images)")
    parser.add_argument("--workspace-root", default=None,
                        help="images CLI 에 넘길 상대 경로의 기준 (기본: 현재 디렉터리)")
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    parser.add_argument("--backoff-base", type=float, default=DEFAULT_BACKOFF_BASE)
    parser.add_argument("--backoff-max", type=float, default=DEFAULT_BACKOFF_MAX)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, dest="timeout_s")
    parser.add_argument("--force", action="store_true", help="캐시를 무시하고 다시 생성")
    parser.add_argument("--dry-run", action="store_true", help="호출·기록 없이 계획만 출력")
    parser.add_argument("--only", default=None, help="쉼표로 구분한 장면 id 만 실행")
    parser.add_argument("--fail-fast", action="store_true", help="첫 실패에서 중단")
    parser.add_argument("--verify-receipt", default=None,
                        help="이미 만든 영수증의 출력 해시를 디스크와 대조하고 종료")
    parser.add_argument("--base-dir", default=None, help="--verify-receipt 의 상대 경로 기준")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.verify_receipt:
        report = verify_receipt(args.verify_receipt, base_dir=args.base_dir)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    if not args.spec or not args.scenes:
        parser.error("--spec and --scenes are required (or use --verify-receipt)")

    try:
        _scenes, _defaults, file_spec_id = load_scenes(args.scenes, spec_id=None)
        spec_id = args.spec_id or file_spec_id
        if not spec_id:
            raise BatchInputError("no spec id: pass --spec-id or set 'spec_id' in scenes.json")
        only = [s.strip() for s in args.only.split(",") if s.strip()] if args.only else None
        receipt = run_batch(
            spec_file=args.spec,
            spec_id=spec_id,
            scenes_file=args.scenes,
            out_dir=args.out_dir,
            receipt_path=args.receipt,
            manifest_path=args.manifest,
            images_cmd=args.images_cmd,
            workspace_root=args.workspace_root,
            max_attempts=args.max_attempts,
            backoff_base=args.backoff_base,
            backoff_max=args.backoff_max,
            timeout_s=args.timeout_s,
            force=args.force,
            dry_run=args.dry_run,
            only=only,
            fail_fast=args.fail_fast,
            log_fn=lambda message: print(message, file=sys.stderr),
        )
    except SpecError as exc:
        code = "input_error" if isinstance(exc, BatchInputError) else "spec_error"
        print(json.dumps({"ok": False, "code": code, "error_type": type(exc).__name__, "message": str(exc)},
                         ensure_ascii=False))
        return 2

    summary = receipt.get("summary") or _summarize(receipt["scenes"])
    ok = summary.get("failed", 0) == 0
    result = {
        "ok": ok,
        "dry_run": receipt["dry_run"],
        "summary": summary,
        "receipt": str(args.receipt) if args.receipt else str(Path(args.out_dir) / "receipt.json"),
        "scenes": [
            {"id": s["id"], "status": s["status"], "out": s.get("out"),
             "out_sha256": s.get("out_sha256"), "input_hash": s["input_hash"],
             "attempts": s.get("attempts", 0), "duration_s": s.get("duration_s"),
             "cache_hit": s.get("cache_hit"), "error": s.get("error")}
            for s in receipt["scenes"]
        ],
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.dry_run:
        return 0
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
