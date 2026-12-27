"""테스트 공용 도우미 — 가짜 images CLI, 임시 이미지/명세 파일 생성."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from PIL import Image

FAKE_IMAGES_SOURCE = r'''
import hashlib
import json
import os
import sys
from pathlib import Path

from PIL import Image

STATE = Path(__STATE__)
LOG = Path(__LOG__)
COUNTER = Path(__COUNTER__)


def record(payload):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def next_call_index():
    if COUNTER.exists():
        n = int(COUNTER.read_text().strip() or "0")
    else:
        n = 0
    n += 1
    COUNTER.write_text(str(n))
    return n


def main():
    argv = sys.argv[1:]
    call_index = next_call_index()
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    record({"index": call_index, "argv": argv})

    prompt = None
    out = None
    edits = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--prompt" and i + 1 < len(argv):
            prompt = argv[i + 1]
            i += 2
        elif a == "--out" and i + 1 < len(argv):
            out = argv[i + 1]
            i += 2
        elif a == "--edit" and i + 1 < len(argv):
            edits.append(argv[i + 1])
            i += 2
        else:
            i += 1

    fail_until = int(state.get("fail_first_n", 0))
    if call_index <= fail_until:
        print(json.dumps({"ok": False, "code": "upstream_error",
                          "message": f"simulated failure #{call_index}", "data": {}}))
        return 1

    if out is None:
        print(json.dumps({"ok": False, "code": "invalid_input", "message": "missing --out", "data": {}}))
        return 1

    target = Path(out)
    if not target.is_absolute():
        target = Path.cwd() / target
    target.parent.mkdir(parents=True, exist_ok=True)

    digest = hashlib.sha256((prompt or "").encode("utf-8")).digest()
    color = (digest[0], digest[1], digest[2])
    edits_digest = hashlib.sha256("|".join(edits).encode("utf-8")).digest()
    size = 96 + edits_digest[0] % 32
    Image.new("RGB", (size, size), color).save(target, format="PNG")

    reported = out
    if state.get("omit_output_file"):
        target.unlink(missing_ok=True)
    print(json.dumps({"ok": True, "data": {"path": reported}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_image(path: Path, size=(64, 64), color=(190, 80, 40), mode="RGB") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size, color).save(path)
    return path


def write_fake_images(tmp: Path, *, fail_first_n: int = 0, omit_output_file: bool = False) -> list[str]:
    """가짜 images CLI 스크립트를 만들고 실행 명령(list)을 돌려준다."""
    tools = tmp / "_tools"
    tools.mkdir(parents=True, exist_ok=True)
    script = tools / "fake_images.py"
    state = tools / "state.json"
    state.write_text(json.dumps({"fail_first_n": fail_first_n, "omit_output_file": omit_output_file}), encoding="utf-8")
    source = (FAKE_IMAGES_SOURCE
              .replace("__STATE__", repr(str(state)))
              .replace("__LOG__", repr(str(tools / "call_log.jsonl")))
              .replace("__COUNTER__", repr(str(tools / "counter.txt"))))
    script.write_text(source, encoding="utf-8")
    return [sys.executable, str(script)]


def call_log(tmp: Path) -> list[dict]:
    log = tmp / "_tools" / "call_log.jsonl"
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def reset_call_log(tmp: Path) -> None:
    tools = tmp / "_tools"
    for name in ("call_log.jsonl", "counter.txt"):
        (tools / name).unlink(missing_ok=True)


def make_spec(
    tmp: Path,
    *,
    spec_id: str = "mascot",
    reference_rel: str = "refs/mascot.png",
    prompt_tokens: list[str] | None = None,
    forbidden: list[str] | None = None,
    kind: str = "character",
    attach_reference: bool = True,
    extra_specs: dict | None = None,
) -> tuple[Path, Path, str]:
    ref = tmp / reference_rel
    if not ref.exists():
        make_image(ref)
    digest = sha256_of(ref)
    spec = {
        "schema_version": 1,
        "specs": {
            spec_id: {
                "kind": kind,
                "display_name": "Test Mascot",
                "reference_image": reference_rel,
                "reference_sha256": digest,
                "prompt_tokens": prompt_tokens if prompt_tokens is not None else
                ["round orange robot mascot", "single green leaf antenna", "teal visor eyes"],
                "forbidden": forbidden if forbidden is not None else ["text", "watermark", "logo"],
                "attach_reference": attach_reference,
            }
        },
    }
    if extra_specs:
        spec["specs"].update(extra_specs)
    spec_path = tmp / "character-spec.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
    return spec_path, ref, digest


def make_scenes(tmp: Path, scenes: list[dict], *, spec_id: str | None = "mascot", defaults: dict | None = None) -> Path:
    doc: dict = {"schema_version": 1, "scenes": scenes}
    if spec_id is not None:
        doc["spec_id"] = spec_id
    if defaults is not None:
        doc["defaults"] = defaults
    path = tmp / "scenes.json"
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
