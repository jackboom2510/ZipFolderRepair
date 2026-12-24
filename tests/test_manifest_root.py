import tempfile
import unittest
import zipfile
from pathlib import Path

from extract_zip_gui import (
    display_mod_name,
    extract_zip_recovering_folders,
    filter_latin_text,
    parse_manifest,
    scan_local_mod_directories,
    sortable_column_key,
)


class ManifestRootExtractionTests(unittest.TestCase):
    def make_zip(self, path: Path, members: dict[str, bytes | str]) -> None:
        with zipfile.ZipFile(path, "w") as archive:
            for name, value in members.items():
                archive.writestr(name, value)

    def test_manifest_parent_becomes_extraction_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "wrapped-mod.zip"
            destination = root / "Mods" / "Example"
            self.make_zip(archive, {
                "outer/readme.txt": "wrapper metadata",
                "outer/package/manifest.xml": "<Mod><Name>Example</Name><ModVersion>1.0</ModVersion></Mod>",
                "outer/package/config.xml": "same-level file",
                "outer/package/Assets/icon.png": b"image-data",
                "outer/other-mod/not-this-one.txt": "outside selected manifest root",
            })

            files_written, byte_count = extract_zip_recovering_folders(archive, destination)

            self.assertEqual(files_written, 3)
            self.assertEqual(byte_count, len("same-level file".encode()) + len(b"image-data") + len(
                "<Mod><Name>Example</Name><ModVersion>1.0</ModVersion></Mod>".encode()
            ))
            self.assertEqual((destination / "config.xml").read_text(), "same-level file")
            self.assertEqual((destination / "Assets" / "icon.png").read_bytes(), b"image-data")
            self.assertFalse((destination / "outer").exists())
            self.assertFalse((destination / "readme.txt").exists())
            self.assertFalse((destination / "other-mod").exists())
            self.assertEqual(parse_manifest(destination)["name"], "Example")

    def test_case_insensitive_manifest_filename_is_supported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "uppercase-manifest.zip"
            destination = root / "Mod"
            self.make_zip(archive, {
                "bundle/MANIFEST.XML": "<Mod><Name>Case Test</Name></Mod>",
                "bundle/asset.dat": b"asset",
            })

            extract_zip_recovering_folders(archive, destination)

            self.assertTrue((destination / "MANIFEST.XML").is_file())
            self.assertEqual(parse_manifest(destination)["name"], "Case Test")

    def test_han_filter_preserves_latin_and_sorting_text(self) -> None:
        self.assertEqual(filter_latin_text("中文 Mod Café 42"), "Mod Café 42")
        self.assertEqual(filter_latin_text("한글/Korean! [Test]"), "Korean [Test]")
        self.assertEqual(filter_latin_text("中文 Mod (Latin 内容)"), "Mod (Latin)")
        self.assertEqual(filter_latin_text("Mod (中文) [한글]"), "Mod")
        self.assertEqual(filter_latin_text("Mod [A/B!]"), "Mod [A/B!]")
        self.assertEqual(filter_latin_text("Mod (A/B [C!])"), "Mod (A/B [C!])")
        self.assertEqual(filter_latin_text("Mod/Title [A/B!]"), "Mod Title [A/B!]")
        self.assertEqual(filter_latin_text("(Mod)"), "Mod")
        self.assertEqual(filter_latin_text("[Mod (v2)]"), "Mod (v2)")
        self.assertEqual(filter_latin_text("[Mod] version"), "[Mod] version")
        self.assertEqual(filter_latin_text("中文 Mod-name 42"), "Mod-name 42")
        self.assertEqual(filter_latin_text("Mod - Name"), "Mod Name")
        self.assertEqual(
            sortable_column_key("中文Mod 12", "name", latin_only=True),
            sortable_column_key("Mod 12", "name", latin_only=False),
        )

    def test_local_display_name_strips_han_without_changing_source_value(self) -> None:
        manifest_name = "中文 My Mod"
        shown_name = display_mod_name(manifest_name, filter_latin=True)
        self.assertEqual(shown_name, "My Mod")
        self.assertEqual(manifest_name, "中文 My Mod")
        self.assertEqual(display_mod_name("한글/中文!", filter_latin=True), "한글/中文!")
        self.assertEqual(display_mod_name("中文/Korean!", filter_latin=True), "Korean")

    def test_local_scan_marks_manifest_name_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            mod = root / "Folder"
            mod.mkdir()
            (mod / "manifest.xml").write_text(
                "<Mod><Name>Manifest Title</Name></Mod>", encoding="utf-8"
            )
            rows = scan_local_mod_directories(root)
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["has_manifest_name"])

    def test_local_scan_warns_on_duplicate_mods_with_different_versions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for folder, version in (("Mod Old", "1.0"), ("Mod New", "2.0")):
                mod = root / folder
                mod.mkdir()
                (mod / "manifest.xml").write_text(
                    f"<Mod><ID>7654</ID><Name>Shared Mod</Name><ModVersion>{version}</ModVersion></Mod>",
                    encoding="utf-8",
                )

            rows = scan_local_mod_directories(root)

            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row["duplicate_warning"] for row in rows))
            self.assertEqual(rows[0]["duplicate_versions"], ["1.0", "2.0"])
            self.assertEqual(rows[0]["duplicate_warning"], rows[1]["duplicate_warning"])

    def test_archives_without_manifest_keep_the_zip_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "no-manifest.zip"
            destination = root / "Mod"
            self.make_zip(archive, {"Folder/item.dat": b"item", "readme.txt": "readme"})

            extract_zip_recovering_folders(archive, destination)

            self.assertTrue((destination / "Folder" / "item.dat").is_file())
            self.assertEqual((destination / "readme.txt").read_text(), "readme")


if __name__ == "__main__":
    unittest.main()
