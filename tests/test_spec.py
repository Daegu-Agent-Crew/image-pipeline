"""pipeline.spec — character-spec.json 로더와 SHA-256 고정 검증 테스트."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from pipeline import spec as spec_mod
from pipeline.spec import (
    ReferenceNotFoundError,
    SpecHashMismatchError,
    SpecNotFoundError,
    SpecValidationError,
    get_spec,
    load_and_verify,
    load_spec_document,
    pin_image,
    resolve_reference_path,
    verify_reference,
)
from tests.helpers import make_image, make_spec, sha256_of


class SpecLoaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.spec_path, self.ref, self.digest = make_spec(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_load_and_verify_ok(self) -> None:
        doc, spec, ref_path = load_and_verify(self.spec_path, "mascot")
        self.assertEqual(spec.id, "mascot")
        self.assertEqual(spec.kind, "character")
        self.assertEqual(spec.reference_sha256, self.digest)
        self.assertEqual(ref_path, self.ref.resolve())
        self.assertEqual(len(spec.fingerprint), 64)
        self.assertEqual(spec.prompt_tokens[0], "round orange robot mascot")

    def test_relative_reference_resolves_from_spec_dir(self) -> None:
        doc = load_spec_document(self.spec_path)
        spec = get_spec(doc, "mascot")
        resolved = resolve_reference_path(spec, doc)
        self.assertEqual(resolved, self.ref.resolve())
        self.assertTrue(resolved.is_file())

    def test_hash_mismatch_raises(self) -> None:
        # 레퍼런스 파일을 바꾸면 해시가 달라져야 한다
        make_image(self.ref, color=(1, 2, 3))
        doc = load_spec_document(self.spec_path)
        spec = get_spec(doc, "mascot")
        with self.assertRaises(SpecHashMismatchError) as ctx:
            verify_reference(spec, doc)
        self.assertIn("hash mismatch", str(ctx.exception))
        self.assertIn("Execution blocked", str(ctx.exception))
        with self.assertRaises(SpecHashMismatchError):
            load_and_verify(self.spec_path, "mascot")

    def test_missing_reference_raises(self) -> None:
        self.ref.unlink()
        doc = load_spec_document(self.spec_path)
        spec = get_spec(doc, "mascot")
        with self.assertRaises(ReferenceNotFoundError):
            verify_reference(spec, doc)

    def test_fingerprint_ignores_description_but_tracks_tokens(self) -> None:
        doc = load_spec_document(self.spec_path)
        base = get_spec(doc, "mascot").fingerprint

        data = json.loads(self.spec_path.read_text(encoding="utf-8"))
        data["specs"]["mascot"]["description"] = "메모만 바꿈"
        self.spec_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(get_spec(load_spec_document(self.spec_path), "mascot").fingerprint, base)

        data["specs"]["mascot"]["prompt_tokens"].append("golden scarf")
        self.spec_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertNotEqual(get_spec(load_spec_document(self.spec_path), "mascot").fingerprint, base)

    def test_unknown_spec_id_raises(self) -> None:
        doc = load_spec_document(self.spec_path)
        with self.assertRaises(SpecNotFoundError):
            get_spec(doc, "nobody")

    def test_pin_image(self) -> None:
        self.assertEqual(pin_image(self.ref), sha256_of(self.ref))
        with self.assertRaises(ReferenceNotFoundError):
            pin_image(self.tmp / "nope.png")


class SpecValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.spec_path, _, _ = make_spec(self.tmp)
        self.valid = json.loads(self.spec_path.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, data: dict) -> Path:
        p = self.tmp / "bad-spec.json"
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return p

    def _mutate(self, mutator) -> Path:
        data = json.loads(json.dumps(self.valid))
        mutator(data)
        return self._write(data)

    def test_rejects_bad_structures(self) -> None:
        cases = {
            "wrong schema_version": lambda d: d.__setitem__("schema_version", 2),
            "empty specs": lambda d: d.__setitem__("specs", {}),
            "bad kind": lambda d: d["specs"]["mascot"].__setitem__("kind", "animal"),
            "uppercase sha": lambda d: d["specs"]["mascot"].__setitem__("reference_sha256", "A" * 64),
            "short sha": lambda d: d["specs"]["mascot"].__setitem__("reference_sha256", "abc123"),
            "empty tokens": lambda d: d["specs"]["mascot"].__setitem__("prompt_tokens", []),
            "blank token": lambda d: d["specs"]["mascot"].__setitem__("prompt_tokens", ["ok", "  "]),
            "missing forbidden": lambda d: d["specs"]["mascot"].pop("forbidden"),
            "bad attach_reference": lambda d: d["specs"]["mascot"].__setitem__("attach_reference", "yes"),
            "bad spec id": lambda d: d["specs"].__setitem__("bad id!", d["specs"].pop("mascot")),
            "bad defaults": lambda d: d["specs"]["mascot"].__setitem__("defaults", [1, 2]),
        }
        for name, mutator in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(SpecValidationError):
                    load_spec_document(self._mutate(mutator))

    def test_invalid_json_and_missing_file(self) -> None:
        bad = self.tmp / "broken.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(SpecValidationError):
            load_spec_document(bad)
        with self.assertRaises(SpecValidationError):
            load_spec_document(self.tmp / "missing.json")


class SpecCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.spec_path, self.ref, self.digest = make_spec(self.tmp)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, argv: list[str]) -> tuple[int, dict]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = spec_mod.main(argv)
        return code, json.loads(out.getvalue())

    def test_pin_cli(self) -> None:
        code, payload = self._run(["pin", str(self.ref)])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["sha256"], self.digest)

    def test_verify_cli(self) -> None:
        code, payload = self._run(["verify", str(self.spec_path)])
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])

        make_image(self.ref, color=(9, 9, 9))
        code, payload = self._run(["verify", str(self.spec_path), "--spec-id", "mascot"])
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["results"][0]["ok"])


if __name__ == "__main__":
    unittest.main()
