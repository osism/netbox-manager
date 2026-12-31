# SPDX-License-Identifier: Apache-2.0

"""Unit tests for ``import_archive`` (issue #256, Tier 8 of #232).

``import_archive`` (``netbox_manager.main``) extracts a ``netbox-export.tar.gz``
into a temporary directory, rsyncs each extracted **directory** into the
destination and leaves the archive's ``COMMIT_INFO.txt`` at its root. These tests
cover its branches -- the missing-input guard, the per-directory rsync fan-out
(argv, kwargs and call count), the commit info at the destination, the
rsync-failure branch, the outer failure wrapper and the path-traversal guard on
extraction -- using **real** tarballs under ``tmp_path`` and the shared
``mock_subprocess`` recorder, so no real rsync ever runs.

As with ``export_archive``, the command is Typer-decorated but directly
callable; its defaults are ``typer.OptionInfo`` objects, so ``input_file`` /
``destination`` are always passed explicitly. ``import_archive`` also calls
``init_logger()`` (dropping loguru sinks), so assertions are behavioral. The
rsync source path lives inside an ephemeral ``tempfile.TemporaryDirectory``, so
tests match its trailing ``/{item}/`` suffix rather than a full literal path.
"""

import io
import os
import tarfile

import pytest
import typer

from netbox_manager import main


def build_archive(tmp_path, name="netbox-export.tar.gz", commit_info=True):
    """Write a real ``.tar.gz`` under ``tmp_path`` and return its path.

    The archive holds three directories (``devicetypes/model.yml``,
    ``resources/100-init.yml`` and ``vars/000-global.yml``), which drive the
    per-directory rsync fan-out, plus a top-level regular ``COMMIT_INFO.txt``
    with the mode ``0600`` that ``export_archive`` gives it. ``commit_info=False``
    leaves the file out, as an export outside a Git repository does.
    """
    stage = tmp_path / "stage"
    (stage / "devicetypes").mkdir(parents=True)
    (stage / "devicetypes" / "model.yml").write_text("marker\n")
    (stage / "resources").mkdir(parents=True)
    (stage / "resources" / "100-init.yml").write_text("[]\n")
    (stage / "vars").mkdir(parents=True)
    (stage / "vars" / "000-global.yml").write_text("site: Discworld\n")
    if commit_info:
        (stage / "COMMIT_INFO.txt").write_text("commit info\n")
        (stage / "COMMIT_INFO.txt").chmod(0o600)

    archive = tmp_path / name
    with tarfile.open(archive, "w:gz") as tar:
        for entry in sorted(os.listdir(stage)):
            tar.add(stage / entry, arcname=entry)
    return str(archive)


def build_traversal_archive(tmp_path, member_name="../pwned", name="evil.tar.gz"):
    """Write a ``.tar.gz`` whose single member escapes the extraction root.

    ``member_name`` defaults to ``../pwned`` -- a classic CVE-2007-4559 path
    that, extracted naively, lands *outside* the temporary extraction
    directory. Returns the archive path.
    """
    archive = tmp_path / name
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(name=member_name)
        payload = b"pwned\n"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return str(archive)


def build_link_archive(tmp_path, link_type, name, linkname, arc="link.tar.gz"):
    """Write a ``.tar.gz`` holding a single symlink or hardlink member.

    ``link_type`` is ``tarfile.SYMTYPE`` or ``tarfile.LNKTYPE``; ``name`` is the
    member name and ``linkname`` its link target. Used to exercise the
    link-target validation in ``_safe_extractall``'s pre-PEP-706 fallback.
    Returns the archive path.
    """
    archive = tmp_path / arc
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(name=name)
        info.type = link_type
        info.linkname = linkname
        tar.addfile(info)
    return str(archive)


def build_member_archive(tmp_path, sizes, name="bomb.tar.gz"):
    """Write a ``.tar.gz`` holding one regular member per entry in ``sizes``.

    Each ``sizes`` value is a member's declared/actual byte count (members are
    named ``m0``, ``m1``, ...). Used to exercise ``_safe_extractall``'s
    decompression-bomb caps: a long ``sizes`` trips the member-count ceiling, a
    single large value trips the cumulative-size ceiling. Returns the archive
    path.
    """
    archive = tmp_path / name
    with tarfile.open(archive, "w:gz") as tar:
        for index, size in enumerate(sizes):
            info = tarfile.TarInfo(name=f"m{index}")
            info.size = size
            tar.addfile(info, io.BytesIO(b"\0" * size))
    return str(archive)


class TestExtractionCaps:
    """Group 6 -- decompression-bomb caps in ``_safe_extractall``.

    The extraction guard bounds both the member count and the cumulative
    decompressed size so a crafted archive cannot exhaust the extraction
    filesystem. The ceilings are module constants; the tests shrink them via
    ``monkeypatch`` and assert an over-cap archive is rejected with a
    ``tarfile.TarError`` *before* anything is written to the destination.
    """

    def _extract(self, archive, dest):
        with tarfile.open(archive, "r:gz") as tar:
            main._safe_extractall(tar, str(dest))

    def test_member_count_cap_rejects_archive(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main, "_MAX_EXTRACT_MEMBERS", 2)
        archive = build_member_archive(tmp_path, [0, 0, 0])
        dest = tmp_path / "extract"
        dest.mkdir()

        with pytest.raises(tarfile.TarError):
            self._extract(archive, dest)

        # Rejected during the header pre-scan, so nothing was extracted.
        assert list(dest.iterdir()) == []

    def test_cumulative_size_cap_rejects_archive(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main, "_MAX_EXTRACT_BYTES", 10)
        archive = build_member_archive(tmp_path, [20])
        dest = tmp_path / "extract"
        dest.mkdir()

        with pytest.raises(tarfile.TarError):
            self._extract(archive, dest)

        assert list(dest.iterdir()) == []

    def test_archive_within_caps_extracts(self, tmp_path, monkeypatch):
        # A member count and size under both ceilings must not be blocked.
        monkeypatch.setattr(main, "_MAX_EXTRACT_MEMBERS", 5)
        monkeypatch.setattr(main, "_MAX_EXTRACT_BYTES", 100)
        archive = build_member_archive(tmp_path, [10, 10])
        dest = tmp_path / "extract"
        dest.mkdir()

        self._extract(archive, dest)

        assert {p.name for p in dest.iterdir()} == {"m0", "m1"}


class TestMissingInput:
    """Group 1 -- missing-input guard (main.py:1168-1170)."""

    def test_missing_input_exits_before_extraction(self, tmp_path, mock_subprocess):
        missing = str(tmp_path / "no-such.tar.gz")

        with pytest.raises(typer.Exit) as exc_info:
            main.import_archive(input_file=missing, destination=str(tmp_path / "dest"))

        assert exc_info.value.exit_code == 1
        assert mock_subprocess.run_calls == []


class TestRsyncFanOut:
    """Group 2 -- per-directory rsync."""

    def test_rsync_invoked_per_directory(self, tmp_path, mock_subprocess):
        archive = build_archive(tmp_path)
        destination = tmp_path / "dest"

        main.import_archive(input_file=archive, destination=str(destination))

        # One rsync per extracted directory; none for the plain COMMIT_INFO.txt.
        assert len(mock_subprocess.run_calls) == 3
        synced = set()
        for argv, kwargs in mock_subprocess.run_calls:
            assert kwargs == {"capture_output": True, "text": True}
            assert argv[:3] == ["rsync", "-av", "--delete"]
            source, target = argv[3], argv[4]
            item = os.path.basename(target.rstrip("/"))
            assert target == f"{destination}/{item}/"
            # Source lives in the ephemeral extraction dir -> suffix match only.
            assert source.endswith(f"/{item}/")
            # Target directory was created (os.makedirs) before the rsync call.
            assert os.path.isdir(destination / item)
            synced.add(item)
        # os.listdir order is arbitrary -> compare as a set.
        assert synced == {"devicetypes", "resources", "vars"}


class TestCommitInfo:
    """``COMMIT_INFO.txt`` at the root of the destination."""

    @pytest.fixture
    def destination(self, tmp_path):
        directory = tmp_path / "dest"
        directory.mkdir()
        return directory

    @pytest.fixture
    def earlier_import(self, destination):
        """The file an earlier import left at the destination."""
        commit_info = destination / "COMMIT_INFO.txt"
        commit_info.write_text("earlier commit\n")
        return commit_info

    def test_commit_info_written_to_destination(self, tmp_path, mock_subprocess):
        archive = build_archive(tmp_path)
        destination = tmp_path / "dest"

        main.import_archive(input_file=archive, destination=str(destination))

        assert (destination / "COMMIT_INFO.txt").read_text() == "commit info\n"

    def test_commit_info_creates_missing_destination(self, tmp_path, mock_subprocess):
        # Without a directory in the archive, no rsync target creates the destination.
        commit_info = tmp_path / "commit-info"
        commit_info.write_text("commit info\n")
        archive = tmp_path / "netbox-export.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(commit_info, arcname="COMMIT_INFO.txt")
        destination = tmp_path / "missing" / "dest"

        main.import_archive(input_file=str(archive), destination=str(destination))

        assert (destination / "COMMIT_INFO.txt").read_text() == "commit info\n"

    def test_commit_info_replaces_earlier_import(
        self, tmp_path, mock_subprocess, destination, earlier_import
    ):
        archive = build_archive(tmp_path)

        main.import_archive(input_file=archive, destination=str(destination))

        assert earlier_import.read_text() == "commit info\n"

    def test_commit_info_replaces_dangling_link(
        self, tmp_path, mock_subprocess, destination
    ):
        archive = build_archive(tmp_path)
        outside = tmp_path / "outside.txt"
        commit_info = destination / "COMMIT_INFO.txt"
        commit_info.symlink_to(outside)

        main.import_archive(input_file=archive, destination=str(destination))

        # Written in place of the link, not through it.
        assert not commit_info.is_symlink()
        assert commit_info.read_text() == "commit info\n"
        assert not outside.exists()

    def test_commit_info_mode_follows_umask(
        self, tmp_path, mock_subprocess, destination
    ):
        archive = build_archive(tmp_path)

        # A umask whose result is neither 0600 (the mode in the archive) nor 0644.
        previous = os.umask(0o027)
        try:
            main.import_archive(input_file=archive, destination=str(destination))
        finally:
            os.umask(previous)

        mode = (destination / "COMMIT_INFO.txt").stat().st_mode & 0o777
        assert mode == 0o666 & ~0o027

    def test_archive_without_commit_info_removes_stale_file(
        self, tmp_path, mock_subprocess, destination, earlier_import
    ):
        archive = build_archive(tmp_path, commit_info=False)

        # Returns without typer.Exit, which is exit code 0.
        main.import_archive(input_file=archive, destination=str(destination))

        assert not earlier_import.exists()
        assert len(mock_subprocess.run_calls) == 3

    @pytest.mark.parametrize("earlier", [True, False])
    def test_rsync_failure_leaves_no_commit_info(
        self, tmp_path, mock_subprocess, destination, earlier
    ):
        archive = build_archive(tmp_path)
        commit_info = destination / "COMMIT_INFO.txt"
        if earlier:
            commit_info.write_text("earlier commit\n")
        mock_subprocess.run_returncode = 1

        with pytest.raises(typer.Exit) as exc_info:
            main.import_archive(input_file=archive, destination=str(destination))

        assert exc_info.value.exit_code == 1
        assert not commit_info.exists()

    def test_bad_tarball_keeps_existing_commit_info(
        self, tmp_path, mock_subprocess, destination, earlier_import
    ):
        bad = tmp_path / "netbox-export.tar.gz"
        bad.write_bytes(b"not a tarball at all")

        with pytest.raises(typer.Exit) as exc_info:
            main.import_archive(input_file=str(bad), destination=str(destination))

        assert exc_info.value.exit_code == 1
        # Nothing was synced, so the earlier commit still describes the files.
        assert earlier_import.read_text() == "earlier commit\n"


class TestFailureBranches:
    """Group 3 -- rsync failure and the outer wrapper (main.py:1203-1213)."""

    def test_rsync_failure_exits(self, tmp_path, mock_subprocess):
        archive = build_archive(tmp_path)
        mock_subprocess.run_returncode = 1
        mock_subprocess.run_stderr = "permission denied"

        with pytest.raises(typer.Exit) as exc_info:
            main.import_archive(input_file=archive, destination=str(tmp_path / "dest"))

        assert exc_info.value.exit_code == 1

    def test_bad_tarball_exits_via_wrapper(self, tmp_path, mock_subprocess):
        # Exists (passes the input gate) but is not a valid gzip tarball.
        bad = tmp_path / "netbox-export.tar.gz"
        bad.write_bytes(b"not a tarball at all")

        with pytest.raises(typer.Exit) as exc_info:
            main.import_archive(input_file=str(bad), destination=str(tmp_path / "dest"))

        assert exc_info.value.exit_code == 1
        # Extraction failed before any directory was reached.
        assert mock_subprocess.run_calls == []


class TestPathTraversal:
    """Group 4 -- malicious tarball is rejected on extraction (main.py:1176-1177)."""

    def test_traversal_member_is_rejected(self, tmp_path, mock_subprocess):
        archive = build_traversal_archive(tmp_path)
        destination = tmp_path / "dest"

        with pytest.raises(typer.Exit) as exc_info:
            main.import_archive(input_file=archive, destination=str(destination))

        assert exc_info.value.exit_code == 1
        # The escaping member is rejected before extraction completes, so no
        # rsync ever runs and the destination is never created.
        assert mock_subprocess.run_calls == []
        assert not destination.exists()


class TestFallbackLinkTraversal:
    """Group 5 -- link-target validation in the pre-PEP-706 fallback.

    ``_safe_extractall`` prefers the ``data`` extraction filter, but on
    interpreters lacking ``tarfile.data_filter`` it falls back to an explicit
    per-member check. These tests force that fallback (``delattr`` on
    ``tarfile.data_filter``) and assert it rejects symlink/hardlink members
    whose *targets* escape the extraction root -- a check ``member.name``
    validation alone misses, since a benign link name can still point outside.
    """

    def _extract(self, archive, dest):
        with tarfile.open(archive, "r:gz") as tar:
            main._safe_extractall(tar, str(dest))

    def test_escaping_symlink_target_rejected(self, tmp_path, monkeypatch):
        monkeypatch.delattr(tarfile, "data_filter", raising=False)
        archive = build_link_archive(
            tmp_path, tarfile.SYMTYPE, "link", "../../../../etc/passwd"
        )
        dest = tmp_path / "extract"
        dest.mkdir()

        with pytest.raises(tarfile.TarError):
            self._extract(archive, dest)

    def test_escaping_hardlink_target_rejected(self, tmp_path, monkeypatch):
        monkeypatch.delattr(tarfile, "data_filter", raising=False)
        archive = build_link_archive(
            tmp_path, tarfile.LNKTYPE, "hl", "../outside", arc="hl.tar.gz"
        )
        dest = tmp_path / "extract"
        dest.mkdir()

        with pytest.raises(tarfile.TarError):
            self._extract(archive, dest)

    def test_in_root_symlink_is_allowed(self, tmp_path, monkeypatch):
        # A symlink whose target stays inside the root must not be over-blocked.
        monkeypatch.delattr(tarfile, "data_filter", raising=False)
        archive = build_link_archive(
            tmp_path, tarfile.SYMTYPE, "link", "target", arc="ok.tar.gz"
        )
        dest = tmp_path / "extract"
        dest.mkdir()

        self._extract(archive, dest)

        assert os.path.islink(dest / "link")
