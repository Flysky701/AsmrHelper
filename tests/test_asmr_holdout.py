"""Scope-only tests. These never inspect, select or decode any audio."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import TestCase, main, mock

from scripts import asmr_holdout as h


class HoldoutScopeTests(TestCase):
    catalog = Path("mock-catalog.json")
    exclusions = Path("mock-exclusions.json")

    def cli(self, *args):
        # Keep even metadata inspection virtual. Any selection would fail the test.
        with (
            mock.patch.object(h, "load_pool", return_value=["fixture"]) as load,
            mock.patch.object(h, "inspect_pool", return_value={}) as inspect,
            mock.patch.object(h, "draw", side_effect=AssertionError("No selection permitted")),
            mock.patch.object(h, "wave_bytes", side_effect=AssertionError("No decoding permitted")),
            redirect_stdout(StringIO()),
        ):
            h.main(
                [
                    "inspect",
                    "--catalog",
                    str(self.catalog),
                    "--exclude",
                    str(self.exclusions),
                    *args,
                ]
            )
            return load.call_args.args[2], inspect.call_args.args[1]

    def test_default_panel(self):
        requested, spec = self.cli()
        self.assertEqual(requested, ["ja", "en"])
        self.assertEqual(spec["languages"], requested)
        self.assertEqual(spec["per_language"], 18)
        self.assertEqual(spec["seconds"], 18)
        self.assertEqual(spec["gap"], 2)
        self.assertEqual(spec["split"], "A")
        self.assertEqual(spec["seeds"], {"A": 20261219, "B": 20261220})

    def test_explicit_quota_and_languages(self):
        requested, spec = self.cli(
            "--languages", "en", "ja", "ko", "--per-language", "12", "--split", "B"
        )
        self.assertEqual(requested, ["en", "ja", "ko"])
        self.assertEqual(spec["per_language"], 12)
        self.assertEqual(spec["split"], "B")
        self.assertEqual(spec["languages"], requested)

    def test_reject_bad_requests_before_io(self):
        for args in (("--languages", "ja", "ja"), ("--languages", "!"), ("--per-language", "0")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.cli(*args)

    def test_default_ignores_out_of_scope_before_path_resolution(self):
        # There is intentionally no path or permission for the out-of-scope row.
        rows = [{"language": "ko"}, {"language": "ja"}, {"language": "en"}]

        def inspect_record(row, *unused):
            self.assertIn(row["language"], ("ja", "en"))
            return {"recording_id": row["language"], "source_sha256": row["language"]}

        with (
            mock.patch.object(h, "read_json", side_effect=[{"work_ids": []}, {"sources": rows}]),
            mock.patch.object(h, "recording", side_effect=inspect_record) as rec,
            mock.patch.object(Path, "resolve", side_effect=AssertionError("No audio paths")),
            mock.patch.object(h.sf, "info", side_effect=AssertionError("No audio metadata")),
            mock.patch.object(h, "sha256", side_effect=AssertionError("No audio hashes")),
        ):
            pool = h.load_pool([self.catalog], self.exclusions)
        self.assertEqual(rec.call_count, 2)
        self.assertEqual([r["recording_id"] for r in pool], ["en", "ja"])

    def test_explicit_scope_only(self):
        with (
            mock.patch.object(
                h,
                "read_json",
                side_effect=[
                    {"work_ids": []},
                    {"sources": [{"language": "ja"}, {"language": "ko"}]},
                ],
            ),
            mock.patch.object(
                h, "recording", return_value={"recording_id": "k", "source_sha256": "abc"}
            ) as rec,
        ):
            h.load_pool([self.catalog], self.exclusions, ["ko"])
            rec.assert_called_once_with({"language": "ko"}, self.catalog, {"work_ids": []})

    def test_scope_cannot_silently_produce_empty_pool(self):
        with (
            mock.patch.object(
                h, "read_json", side_effect=[{"work_ids": []}, {"sources": [{"language": "ko"}]}]
            ),
            mock.patch.object(
                h, "recording", side_effect=AssertionError("Off-scope source touched")
            ),
            self.assertRaisesRegex(ValueError, "Empty catalog"),
        ):
            h.load_pool([self.catalog], self.exclusions)

    def test_replay_uses_manifest_scope(self):
        # Stop at the virtual pool boundary. Nothing is drawn or opened.
        _, spec = self.cli("--languages", "en", "--per-language", "1")
        doc = {
            "sampler_sha256": "mock",
            "selection": spec,
            "catalogs": [{"path": str(self.catalog), "sha256": "mock"}],
            "exclusions": {"path": str(self.exclusions), "sha256": "mock"},
            "pipeline_lock": None,
        }

        class StopBeforeReplay(Exception):
            pass

        with (
            mock.patch.object(h, "sealed", return_value=(doc, "mock")),
            mock.patch.object(h, "sha256", return_value="mock"),
            mock.patch.object(h, "load_pool", side_effect=StopBeforeReplay) as pool,
            mock.patch.object(h, "draw", side_effect=AssertionError("No selection permitted")),
            self.assertRaises(StopBeforeReplay),
        ):
            h.verify(Path("virtual.json"))
        pool.assert_called_once_with([self.catalog], self.exclusions, ["en"])


if __name__ == "__main__":
    main()
