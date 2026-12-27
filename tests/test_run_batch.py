"""pipeline.run_batch — 해시 차단·재시도·캐시 스킵·영수증 테스트."""

from __future__ import annotations

import contextlib
import io
import json
import shlex
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from pipeline import run_batch as rb
from pipeline.run_batch import (
    BatchInputError,
    build_images_command,
    build_prompt,
    compute_input_hash,
    load_scenes,
    parse_images_envelope,
    run_batch,
    verify_receipt,
)
from pipeline.spec import ReferenceNotFoundError, SpecHashMismatchError, get_spec, load_spec_document
from tests.helpers import (
    call_log,
    make_image,
    make_scenes,
    make_spec,
    reset_call_log,
    sha256_of,
    write_fake_images,
)


class RunBatchTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.spec_path, self.ref, self.digest = make_spec(self.tmp)
        self.scenes_path = make_scenes(self.tmp, [
            {"id": "scene-01", "prompt": "standing at a harbor at dawn, full body", "out": "scene-01.png",
             "metadata": {"caption": "항구의 아침"}},
            {"id": "scene-02", "prompt": "running through a rainy neon street"},
        ])
        self.out_dir = self.tmp / "out"
        self.fake_cmd = write_fake_images(self.tmp)
        self.logs: list[str] = []
        self.sleeps: list[float] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, **overrides):
        kwargs = dict(
            spec_file=self.spec_path,
            spec_id="mascot",
            scenes_file=self.scenes_path,
            out_dir=self.out_dir,
            images_cmd=self.fake_cmd,
            workspace_root=self.tmp,
            sleep_fn=self.sleeps.append,
            log_fn=self.logs.append,
        )
        kwargs.update(overrides)
        return run_batch(**kwargs)


class HashGateTest(RunBatchTestBase):
    def test_hash_mismatch_blocks_before_any_call(self) -> None:
        make_image(self.ref, color=(5, 6, 7))  # 레퍼런스 변경 → 고정 해시 불일치
        with self.assertRaises(SpecHashMismatchError):
            self._run()
        self.assertEqual(call_log(self.tmp), [], "images CLI must not be called when hash mismatches")
        self.assertFalse((self.out_dir / "receipt.json").exists())

    def test_main_returns_2_on_hash_mismatch(self) -> None:
        make_image(self.ref, color=(5, 6, 7))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rb.main([
                "--spec", str(self.spec_path), "--scenes", str(self.scenes_path),
                "--out-dir", str(self.out_dir), "--workspace-root", str(self.tmp),
                "--images-cmd", shlex.join(self.fake_cmd),
            ])
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_type"], "SpecHashMismatchError")
        self.assertEqual(call_log(self.tmp), [])

    def test_missing_extra_reference_blocks_batch(self) -> None:
        scenes = make_scenes(self.tmp, [
            {"id": "scene-01", "prompt": "ok", "extra_references": ["refs/missing.png"]},
        ])
        with self.assertRaises(ReferenceNotFoundError):
            self._run(scenes_file=scenes)
        self.assertEqual(call_log(self.tmp), [])


class PromptAndHashTest(RunBatchTestBase):
    def test_prompt_contains_tokens_forbidden_and_reference_instruction(self) -> None:
        doc = load_spec_document(self.spec_path)
        spec = get_spec(doc, "mascot")
        prompt = build_prompt("  a   calm   harbor  ", spec, use_reference=True)
        self.assertIn("a calm harbor", prompt)
        self.assertIn("Character lock", prompt)
        self.assertIn("round orange robot mascot; single green leaf antenna; teal visor eyes", prompt)
        self.assertIn("The attached reference image", prompt)
        self.assertIn("Never include: text, watermark, logo.", prompt)
        no_ref = build_prompt("harbor", spec, use_reference=False)
        self.assertNotIn("attached reference image", no_ref)

    def test_input_hash_is_deterministic_and_order_sensitive(self) -> None:
        refs = [{"role": "spec-reference", "sha256": "a" * 64}, {"role": "extra-reference", "sha256": "b" * 64}]
        h1 = compute_input_hash(spec_id="mascot", spec_fingerprint="f" * 64, prompt="p", references=refs)
        h2 = compute_input_hash(spec_id="mascot", spec_fingerprint="f" * 64, prompt="p", references=list(refs))
        self.assertEqual(h1, h2)
        h3 = compute_input_hash(spec_id="mascot", spec_fingerprint="f" * 64, prompt="p", references=list(reversed(refs)))
        self.assertNotEqual(h1, h3)
        h4 = compute_input_hash(spec_id="mascot", spec_fingerprint="f" * 64, prompt="p!", references=refs)
        self.assertNotEqual(h1, h4)

    def test_build_images_command_with_edit_flags(self) -> None:
        cmd = build_images_command("images", "prompt text", [{"cli_path": "refs/a.png"}, {"cli_path": "refs/b.png"}], "out/x.png")
        self.assertEqual(cmd, ["images", "--prompt", "prompt text", "--edit", "refs/a.png", "--edit", "refs/b.png",
                               "--out", "out/x.png"])

    def test_parse_images_envelope(self) -> None:
        self.assertEqual(parse_images_envelope('{"ok": true, "data": {"path": "a.png"}}\n')["data"]["path"], "a.png")
        self.assertIsNone(parse_images_envelope("no json here"))
        self.assertIsNone(parse_images_envelope(""))
        mixed = 'log line\n{"ok": false, "code": "x", "message": "y"}\n'
        self.assertEqual(parse_images_envelope(mixed)["code"], "x")


class GenerationTest(RunBatchTestBase):
    def test_generates_all_scenes_and_writes_receipt(self) -> None:
        receipt = self._run()
        calls = call_log(self.tmp)
        self.assertEqual(len(calls), 2)
        self.assertEqual(receipt["summary"], {"total": 2, "generated": 2, "cached": 0, "failed": 0, "planned": 0})
        self.assertEqual(receipt["spec"]["reference_sha256"], self.digest)
        self.assertEqual(len(receipt["spec"]["fingerprint"]), 64)

        for call in calls:
            argv = call["argv"]
            self.assertIn("--prompt", argv)
            self.assertIn("--edit", argv)
            self.assertEqual(argv[argv.index("--edit") + 1], "refs/mascot.png")  # workspace_root 기준 상대 경로
            self.assertIn("--out", argv)

        for scene, expected_out in zip(receipt["scenes"], ["scene-01.png", "scene-02.png"]):
            target = self.out_dir / expected_out
            self.assertEqual(scene["status"], "generated")
            self.assertEqual(scene["attempts"], 1)
            self.assertEqual(scene["out"], expected_out)
            self.assertTrue(target.is_file())
            self.assertEqual(scene["out_sha256"], sha256_of(target))
            self.assertEqual(scene["out_bytes"], target.stat().st_size)
            self.assertEqual(len(scene["input_hash"]), 64)
            self.assertGreaterEqual(scene["duration_s"], 0.0)
            self.assertNotIn(str(self.tmp), json.dumps(scene["references"]), "receipt must not leak absolute paths")

        self.assertEqual(receipt["scenes"][0]["metadata"], {"caption": "항구의 아침"})
        self.assertEqual(receipt["scenes"][0]["references"][0]["role"], "spec-reference")
        self.assertEqual(receipt["scenes"][0]["references"][0]["path"], "refs/mascot.png")

        # receipt 와 manifest 가 디스크에 있다
        on_disk = json.loads((self.out_dir / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["summary"]["generated"], 2)
        manifest = json.loads((self.out_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["entries"]), 2)
        for entry in manifest["entries"].values():
            self.assertEqual(entry["out_sha256"], sha256_of(self.out_dir / entry["out"]))

        report = verify_receipt(self.out_dir / "receipt.json", base_dir=self.tmp)
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked"], 2)

    def test_scene_without_reference_omits_edit_flag(self) -> None:
        scenes = make_scenes(self.tmp, [{"id": "text-only", "prompt": "a calm sea", "use_reference": False}])
        receipt = self._run(scenes_file=scenes)
        self.assertEqual(receipt["summary"]["generated"], 1)
        argv = call_log(self.tmp)[0]["argv"]
        self.assertNotIn("--edit", argv)
        self.assertIn("Character lock", argv[argv.index("--prompt") + 1])

    def test_extra_references_are_attached_after_spec_reference(self) -> None:
        extra = self.tmp / "refs" / "boat.png"
        make_image(extra, color=(20, 200, 20))
        scenes = make_scenes(self.tmp, [
            {"id": "harbor", "prompt": "on a boat", "extra_references": ["refs/boat.png"]},
        ])
        receipt = self._run(scenes_file=scenes)
        argv = call_log(self.tmp)[0]["argv"]
        edits = [argv[i + 1] for i, a in enumerate(argv) if a == "--edit"]
        self.assertEqual(edits, ["refs/mascot.png", "refs/boat.png"])
        refs = receipt["scenes"][0]["references"]
        self.assertEqual([r["role"] for r in refs], ["spec-reference", "extra-reference"])
        self.assertEqual(refs[1]["sha256"], sha256_of(extra))


class CacheTest(RunBatchTestBase):
    def test_second_run_is_cached_without_calling_images(self) -> None:
        first = self._run()
        self.assertEqual(len(call_log(self.tmp)), 2)
        second = self._run()
        self.assertEqual(len(call_log(self.tmp)), 2, "cached run must not call images CLI")
        self.assertEqual(second["summary"], {"total": 2, "generated": 0, "cached": 2, "failed": 0, "planned": 0})
        for a, b in zip(first["scenes"], second["scenes"]):
            self.assertEqual(b["status"], "cached")
            self.assertEqual(a["input_hash"], b["input_hash"])
            self.assertEqual(a["out_sha256"], b["out_sha256"])

    def test_changed_prompt_regenerates_only_that_scene(self) -> None:
        self._run()
        make_scenes(self.tmp, [
            {"id": "scene-01", "prompt": "standing at a harbor at dawn, full body", "out": "scene-01.png"},
            {"id": "scene-02", "prompt": "running through a sunny street", "out": "scene-02.png"},
        ])
        receipt = self._run()
        self.assertEqual(len(call_log(self.tmp)), 3)
        statuses = {s["id"]: s["status"] for s in receipt["scenes"]}
        self.assertEqual(statuses, {"scene-01": "cached", "scene-02": "generated"})

    def test_tampered_output_is_regenerated(self) -> None:
        self._run()
        target = self.out_dir / "scene-01.png"
        make_image(target, size=(10, 10), color=(0, 0, 0))
        receipt = self._run()
        self.assertEqual(len(call_log(self.tmp)), 3)
        self.assertEqual(receipt["scenes"][0]["status"], "generated")
        self.assertEqual(receipt["scenes"][1]["status"], "cached")
        self.assertEqual(receipt["scenes"][0]["out_sha256"], sha256_of(target))

    def test_same_input_new_out_name_copies_instead_of_regenerating(self) -> None:
        self._run()
        make_scenes(self.tmp, [
            {"id": "scene-01", "prompt": "standing at a harbor at dawn, full body", "out": "renamed/scene-01.png"},
        ])
        receipt = self._run()
        self.assertEqual(len(call_log(self.tmp)), 2, "same inputs → no new generation")
        self.assertEqual(receipt["scenes"][0]["status"], "cached")
        renamed = self.out_dir / "renamed" / "scene-01.png"
        self.assertTrue(renamed.is_file())
        self.assertEqual(sha256_of(renamed), sha256_of(self.out_dir / "scene-01.png"))
        self.assertEqual(receipt["scenes"][0]["out"], "renamed/scene-01.png")
        self.assertEqual(receipt["scenes"][0]["out_sha256"], sha256_of(renamed))

    def test_force_regenerates_even_if_cached(self) -> None:
        self._run()
        receipt = self._run(force=True, only=["scene-01"])
        self.assertEqual(len(call_log(self.tmp)), 3)
        self.assertEqual(receipt["summary"]["generated"], 1)
        self.assertEqual(receipt["scenes"][0]["id"], "scene-01")

    def test_changed_reference_hash_in_spec_changes_input_hash(self) -> None:
        self._run()
        make_image(self.ref, color=(40, 50, 60))
        data = json.loads(self.spec_path.read_text(encoding="utf-8"))
        data["specs"]["mascot"]["reference_sha256"] = sha256_of(self.ref)
        self.spec_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        receipt = self._run()
        self.assertEqual(receipt["summary"]["generated"], 2)
        self.assertEqual(len(call_log(self.tmp)), 4)


class RetryAndFailureTest(RunBatchTestBase):
    def test_retries_with_exponential_backoff_then_succeeds(self) -> None:
        self.fake_cmd = write_fake_images(self.tmp, fail_first_n=2)
        reset_call_log(self.tmp)
        receipt = self._run(only=["scene-01"], backoff_base=0.5, backoff_max=10.0, max_attempts=4)
        scene = receipt["scenes"][0]
        self.assertEqual(scene["status"], "generated")
        self.assertEqual(scene["attempts"], 3)
        self.assertEqual(self.sleeps, [0.5, 1.0])
        self.assertEqual(len(call_log(self.tmp)), 3)

    def test_backoff_is_capped(self) -> None:
        self.fake_cmd = write_fake_images(self.tmp, fail_first_n=10)
        reset_call_log(self.tmp)
        receipt = self._run(only=["scene-01"], backoff_base=2.0, backoff_max=3.0, max_attempts=3)
        self.assertEqual(receipt["scenes"][0]["status"], "failed")
        self.assertEqual(self.sleeps, [2.0, 3.0])

    def test_all_attempts_fail_records_error_and_no_manifest_entry(self) -> None:
        self.fake_cmd = write_fake_images(self.tmp, fail_first_n=99)
        reset_call_log(self.tmp)
        receipt = self._run(only=["scene-01"], max_attempts=2, backoff_base=0.25)
        scene = receipt["scenes"][0]
        self.assertEqual(scene["status"], "failed")
        self.assertEqual(scene["attempts"], 2)
        self.assertEqual(scene["error"]["code"], "upstream_error")
        self.assertIn("simulated failure", scene["error"]["message"])
        self.assertIsNone(scene["out_sha256"])
        self.assertEqual(receipt["summary"], {"total": 1, "generated": 0, "cached": 0, "failed": 1, "planned": 0})
        manifest = json.loads((self.out_dir / "manifest.json").read_text(encoding="utf-8")) if \
            (self.out_dir / "manifest.json").exists() else {"entries": {}}
        self.assertEqual(manifest["entries"], {})
        self.assertFalse((self.out_dir / "scene-01.png").exists())

    def test_main_returns_1_when_any_scene_failed(self) -> None:
        self.fake_cmd = write_fake_images(self.tmp, fail_first_n=99)
        reset_call_log(self.tmp)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rb.main([
                "--spec", str(self.spec_path), "--scenes", str(self.scenes_path),
                "--out-dir", str(self.out_dir), "--workspace-root", str(self.tmp),
                "--images-cmd", shlex.join(self.fake_cmd), "--max-attempts", "1",
                "--backoff-base", "0", "--only", "scene-01",
            ])
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["summary"]["failed"], 1)

    def test_reported_success_without_output_file_is_failure(self) -> None:
        self.fake_cmd = write_fake_images(self.tmp, omit_output_file=True)
        reset_call_log(self.tmp)
        receipt = self._run(only=["scene-01"], max_attempts=1)
        scene = receipt["scenes"][0]
        self.assertEqual(scene["status"], "failed")
        self.assertEqual(scene["error"]["code"], "missing_output")


class CliAndPlanTest(RunBatchTestBase):
    def test_dry_run_plans_without_calling_or_writing(self) -> None:
        receipt = self._run(dry_run=True)
        self.assertEqual(call_log(self.tmp), [])
        self.assertFalse(self.out_dir.exists())
        self.assertEqual(receipt["summary"]["planned"], 2)
        self.assertFalse(receipt["scenes"][0]["cache_hit"])
        self.assertIn("--prompt", receipt["scenes"][0]["command"])
        self.assertIn("--edit", receipt["scenes"][0]["command"])

    def test_only_filter_rejects_unknown_scene(self) -> None:
        with self.assertRaises(BatchInputError):
            self._run(only=["nope"])

    def test_scene_validation_errors(self) -> None:
        bad_cases = [
            [{"id": "bad id", "prompt": "x"}],
            [{"id": "dup", "prompt": "a"}, {"id": "dup", "prompt": "b"}],
            [{"id": "ok", "prompt": "   "}],
            [{"id": "ok", "prompt": "a", "out": "../escape.png"}],
            [{"id": "ok", "prompt": "a", "use_reference": "yes"}],
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                p = make_scenes(self.tmp, case)
                with self.assertRaises(BatchInputError):
                    load_scenes(p)

    def test_verify_receipt_detects_tampering(self) -> None:
        self._run()
        receipt_path = self.out_dir / "receipt.json"
        self.assertTrue(verify_receipt(receipt_path, base_dir=self.tmp)["ok"])
        make_image(self.out_dir / "scene-02.png", size=(8, 8), color=(0, 0, 0))
        report = verify_receipt(receipt_path, base_dir=self.tmp)
        self.assertFalse(report["ok"])
        self.assertEqual(report["failures"][0]["id"], "scene-02")

    def test_main_success_prints_json_summary(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rb.main([
                "--spec", str(self.spec_path), "--scenes", str(self.scenes_path),
                "--out-dir", str(self.out_dir), "--workspace-root", str(self.tmp),
                "--images-cmd", shlex.join(self.fake_cmd),
            ])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"]["generated"], 2)
        self.assertTrue(self.out_dir.joinpath("receipt.json").is_file())
        for scene in payload["scenes"]:
            self.assertEqual(scene["status"], "generated")
            self.assertTrue((self.out_dir / scene["out"]).is_file())


class SpecIdTest(RunBatchTestBase):
    def test_scenes_spec_id_mismatch_is_rejected(self) -> None:
        scenes = make_scenes(self.tmp, [{"id": "s", "prompt": "p"}], spec_id="other")
        with self.assertRaises(BatchInputError):
            self._run(scenes_file=scenes)

    def test_spec_id_from_scenes_file_is_used(self) -> None:
        receipt = self._run(only=["scene-01"])
        self.assertEqual(receipt["spec"]["spec_id"], "mascot")
        self.assertEqual(receipt["summary"]["generated"], 1)


if __name__ == "__main__":
    unittest.main()
