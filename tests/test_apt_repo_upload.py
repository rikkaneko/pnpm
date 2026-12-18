from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional


REPO_ROOT: Path = Path(__file__).resolve().parent.parent
UPLOAD_SCRIPT: Path = REPO_ROOT / "scripts/update-apt-repo.sh"
FINGERPRINT_A: str = "0123456789ABCDEF0123456789ABCDEF01234567"
FINGERPRINT_B: str = "FEDCBA9876543210FEDCBA9876543210FEDCBA98"


def _write_executable(path: Path, content: str) -> None:
  """Write a script file and mark it executable for isolated fake-tool shims."""
  path.write_text(content, encoding="utf-8")
  path.chmod(0o755)


def _make_fake_deb(path: Path, package: str, version: str, arch: str) -> None:
  """Create a fake .deb metadata file consumed by fake dpkg-deb."""
  path.write_text(
    json.dumps({"Package": package, "Version": version, "Architecture": arch}, sort_keys=True),
    encoding="utf-8",
  )


class TestAptRepoHelperAndUpload(unittest.TestCase):
  """Exercise scripts/update-apt-repo.sh init, import, and rsync/S3 upload flows."""

  def setUp(self) -> None:
    self.temp_dir: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(prefix="pnpm-apt-test-")
    self.root: Path = Path(self.temp_dir.name)
    self.fake_bin: Path = self.root / "fake-bin"
    self.log_file: Path = self.root / "transport.log"
    self.fake_bin.mkdir()
    self._install_fake_tools()

  def tearDown(self) -> None:
    self.temp_dir.cleanup()

  def _install_fake_tools(self) -> None:
    """Provide simulated reprepro/gpg/gpgv/dpkg/rsync/ssh/aws boundaries."""
    py: str = shutil.which("python3") or "/usr/bin/python3"

    _write_executable(
      self.fake_bin / "dpkg",
      f"""#!{py}
import re, sys
if len(sys.argv) == 3 and sys.argv[1] == "--validate-version":
  sys.exit(0 if re.match(r"^([0-9]+:)?[0-9][A-Za-z0-9.+~:-]*$", sys.argv[2]) else 1)
sys.exit(1)
""",
    )
    _write_executable(
      self.fake_bin / "dpkg-deb",
      f"""#!{py}
import json, pathlib, sys
data = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
print(data.get(sys.argv[3], ""))
""",
    )
    _write_executable(
      self.fake_bin / "gpg",
      f"""#!{py}
import os, pathlib, sys
args = sys.argv[1:]
avail = os.environ.get("FAKE_GPG_KEY", {FINGERPRINT_A!r}).upper()
if "--list-secret-keys" in args:
  if args[-1].upper() == avail:
    print(f"fpr:::::::::{{avail}}:")
  sys.exit(0)
if "--detach-sign" in args:
  pathlib.Path(args[args.index("--output") + 1]).write_text("sig\\n", encoding="utf-8")
  sys.exit(0)
if "--export" in args:
  sys.stdout.write(f"KEY:{{avail}}\\n")
  sys.exit(0)
sys.exit(0)
""",
    )
    _write_executable(
      self.fake_bin / "gpgv",
      f"""#!{py}
import os, pathlib, sys
args = sys.argv[1:]
if os.environ.get("FAKE_FAIL_GPGV") == "1":
  sys.exit(1)
if "--output" in args:
  out_path = pathlib.Path(args[args.index("--output") + 1])
  in_release = pathlib.Path(args[-1]).read_text(encoding="utf-8")
  # Strip the simulated clearsigned wrapper to produce the verified plaintext Release.
  lines = [line for line in in_release.splitlines(keepends=True) if not line.startswith("-----")]
  out_path.write_text("".join(lines), encoding="utf-8")
sys.exit(0)
""",
    )
    _write_executable(
      self.fake_bin / "reprepro",
      f"""#!{py}
import hashlib, pathlib, shutil, sys
args = sys.argv[1:]
with pathlib.Path({str(self.log_file)!r}).open("a", encoding="utf-8") as fh:
  fh.write(f"reprepro {{' '.join(args)}}\\n")
outdir = pathlib.Path(args[args.index("--outdir") + 1])
if "includedeb" in args:
  deb = pathlib.Path(args[args.index("includedeb") + 2])
  pool = outdir / "pool/main/p/pnpm"
  pool.mkdir(parents=True, exist_ok=True)
  shutil.copy2(deb, pool / deb.name)
  sys.exit(0)
if "export" in args:
  dist = outdir / "dists/trixie"
  amd64 = dist / "main/binary-amd64"
  amd64.mkdir(parents=True, exist_ok=True)
  pkg_index = amd64 / "Packages"
  pkg_bytes = b"Package: pnpm\\nVersion: 12.30.1-1\\n"
  pkg_index.write_bytes(pkg_bytes)
  digest = hashlib.sha256(pkg_bytes).hexdigest()
  release_text = f"Codename: trixie\\nSHA256:\\n {{digest}} {{len(pkg_bytes)}} main/binary-amd64/Packages\\n"
  (dist / "Release").write_text(release_text, encoding="utf-8")
  (dist / "Release.gpg").write_text("detached-sig\\n", encoding="utf-8")
  (dist / "InRelease").write_text(f"-----BEGIN PGP SIGNED MESSAGE-----\\n{{release_text}}-----END PGP SIGNATURE-----\\n", encoding="utf-8")
  sys.exit(0)
sys.exit(0)
""",
    )
    _write_executable(
      self.fake_bin / "rsync",
      f"""#!{py}
import os, pathlib, sys
args = sys.argv[1:]
if args == ["--version"]:
  print(f"rsync  version {{os.environ.get('FAKE_RSYNC_VERSION', '3.2.7')}}  protocol version 31")
  sys.exit(0)
with pathlib.Path({str(self.log_file)!r}).open("a", encoding="utf-8") as fh:
  fh.write(f"rsync {{' '.join(args)}}\\n")
fail_on = os.environ.get("FAKE_RSYNC_FAIL_ON", "")
if fail_on and any(fail_on in a for a in args):
  sys.exit(23)
sys.exit(0)
""",
    )
    _write_executable(self.fake_bin / "ssh", "#!/usr/bin/env bash\nexit 0;\n")
    _write_executable(
      self.fake_bin / "aws",
      f"""#!{py}
import os, pathlib, sys
args = sys.argv[1:]
if args == ["--version"]:
  print(f"aws-cli/{{os.environ.get('FAKE_AWS_VERSION', '2.17.0')}} Python/3.12")
  sys.exit(0)
with pathlib.Path({str(self.log_file)!r}).open("a", encoding="utf-8") as fh:
  fh.write(f"aws {{' '.join(args)}}\\n")
fail_on = os.environ.get("FAKE_AWS_FAIL_ON", "")
if fail_on and any(fail_on in a for a in args):
  sys.exit(1)
sys.exit(0)
""",
    )

  def _run(self, args: List[str], extra_env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess[str]:
    env: Dict[str, str] = {"PATH": f"{self.fake_bin}:/usr/bin:/bin", "HOME": str(self.root)}
    if extra_env:
      env.update(extra_env)
    return subprocess.run(
      ["bash", str(UPLOAD_SCRIPT), *args],
      cwd=str(self.root),
      env=env,
      capture_output=True,
      text=True,
      check=False,
    )

  def _init_signed_repo(self, repo_dir: Path) -> None:
    """Create a valid signed repository fixture with real SHA256 Release entries."""
    res: subprocess.CompletedProcess[str] = self._run(
      [
        "init",
        "--repo-dir",
        str(repo_dir),
        "--signing-key",
        FINGERPRINT_A,
        "--origin",
        "Example Ops",
        "--label",
        "Example Packages",
      ],
    )
    self.assertEqual(res.returncode, 0, res.stderr)
    # Add an unrelated public file to verify upload excludes it.
    (repo_dir / "public/unrelated.txt").write_text("ignore me\n", encoding="utf-8")
    if self.log_file.exists():
      self.log_file.unlink()

  def test_help_and_init_import_contracts(self) -> None:
    help_res: subprocess.CompletedProcess[str] = self._run(["--help"])
    self.assertEqual(help_res.returncode, 0)
    self.assertIn("PNPM_UPLOAD_METHOD", help_res.stdout)

    repo_dir: Path = self.root / "apt-repo"
    # Ambient upload env vars must not affect init/import.
    init_res: subprocess.CompletedProcess[str] = self._run(
      [
        "init",
        "--repo-dir",
        str(repo_dir),
        "--signing-key",
        FINGERPRINT_A,
        "--origin",
        "Org",
        "--label",
        "Label",
      ],
      extra_env={"PNPM_UPLOAD_METHOD": "s3", "PNPM_UPLOAD_DESTINATION": "s3://bucket/debian/"},
    )
    self.assertEqual(init_res.returncode, 0, init_res.stderr)
    self.assertEqual(stat.S_IMODE((repo_dir / "conf").stat().st_mode), 0o700)
    self.assertEqual(stat.S_IMODE((repo_dir / "db").stat().st_mode), 0o700)
    self.assertFalse((repo_dir / ".pnpm-update.lock").exists())

    # Second init over existing repo must be refused.
    reinit: subprocess.CompletedProcess[str] = self._run(
      ["init", "--repo-dir", str(repo_dir), "--signing-key", FINGERPRINT_A, "--origin", "Org", "--label", "Label"],
    )
    self.assertNotEqual(reinit.returncode, 0)
    self.assertIn("Refusing to initialize", reinit.stderr)

    # Import two valid pnpm packages with matching versions.
    deb_amd64: Path = self.root / "pnpm_12.30.1-1_amd64.deb"
    deb_arm64: Path = self.root / "pnpm_12.30.1-1_arm64.deb"
    _make_fake_deb(deb_amd64, "pnpm", "12.30.1-1", "amd64")
    _make_fake_deb(deb_arm64, "pnpm", "12.30.1-1", "arm64")
    imp_res: subprocess.CompletedProcess[str] = self._run(
      ["import", "--repo-dir", str(repo_dir), "--signing-key", FINGERPRINT_A, "--", str(deb_amd64), str(deb_arm64)],
    )
    self.assertEqual(imp_res.returncode, 0, imp_res.stderr)
    log_lines: List[str] = self.log_file.read_text(encoding="utf-8").splitlines()
    includedebs: List[str] = [line for line in log_lines if "includedeb" in line]
    self.assertEqual(len(includedebs), 2)
    self.assertTrue(all("--keepunreferencedfiles --export=never" in line for line in includedebs))

    # Reject non-pnpm package and mismatched versions.
    bad_pkg: Path = self.root / "podlet_0.3.2-1_amd64.deb"
    _make_fake_deb(bad_pkg, "podlet", "0.3.2-1", "amd64")
    bad_res: subprocess.CompletedProcess[str] = self._run(
      ["import", "--repo-dir", str(repo_dir), "--signing-key", FINGERPRINT_A, "--", str(bad_pkg)],
    )
    self.assertNotEqual(bad_res.returncode, 0)
    self.assertIn("Expected pnpm", bad_res.stderr)

  def test_upload_validation_and_version_guards(self) -> None:
    repo_dir: Path = self.root / "val-repo"
    self._init_signed_repo(repo_dir)

    cases: List[tuple[List[str], Dict[str, str], str]] = [
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "ftp", "--destination", "x"], {}, "rsync|s3"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "rsync", "--destination", "host:/srv/www/", "--signing-key", FINGERPRINT_A], {}, "no signing-key"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "rsync", "--destination", "host:/"], {}, "non-root"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "rsync", "--destination", "host:/srv/../etc/"], {}, "non-root"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "rsync", "--destination", "host:/srv/www/", "--aws-profile", "p"], {}, "only to the s3"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "s3", "--destination", "https://example.com"], {}, "s3://BUCKET"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "s3", "--destination", "s3://bucket/debian/", "--s3-endpoint-url", "https://user:pass@obj.example.com"], {}, "without credentials"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "s3", "--destination", "s3://bucket/debian/", "--s3-endpoint-url", "https://obj.example.com?x=1"], {}, "without credentials"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "rsync", "--destination", "host:/srv/www/"], {"FAKE_RSYNC_VERSION": "2.6.9"}, "rsync 3"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "s3", "--destination", "s3://bucket/debian/"], {"FAKE_AWS_VERSION": "1.32.0"}, "AWS CLI v2"),
      (["upload", "--repo-dir", str(repo_dir), "--upload-method", "s3", "--destination", "s3://bucket/debian/"], {"PNPM_UPLOAD_DRY_RUN": "invalid"}, "Invalid upload dry-run"),
    ]
    for args, extra_env, expected in cases:
      with self.subTest(args=args, extra_env=extra_env):
        res: subprocess.CompletedProcess[str] = self._run(args, extra_env=extra_env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(expected, res.stderr)

  def test_upload_integrity_rejects_symlinks_mismatch_and_tampered_hashes(self) -> None:
    # 1. Symlink inside public/dists must be rejected before transfer.
    repo_sym: Path = self.root / "repo-sym"
    self._init_signed_repo(repo_sym)
    (repo_sym / "public/dists/evil-link").symlink_to("/etc/passwd")
    res_sym: subprocess.CompletedProcess[str] = self._run(
      ["upload", "--repo-dir", str(repo_sym), "--upload-method", "rsync", "--destination", "ops@host:/srv/www/debian/"],
    )
    self.assertNotEqual(res_sym.returncode, 0)
    self.assertIn("symlinks or special files", res_sym.stderr)
    self.assertFalse((repo_sym / ".pnpm-update.lock").exists())

    # 2. Tampered Packages index breaks real SHA256 verification.
    repo_hash: Path = self.root / "repo-hash"
    self._init_signed_repo(repo_hash)
    (repo_hash / "public/dists/trixie/main/binary-amd64/Packages").write_text("TAMPERED", encoding="utf-8")
    res_hash: subprocess.CompletedProcess[str] = self._run(
      ["upload", "--repo-dir", str(repo_hash), "--upload-method", "s3", "--destination", "s3://bucket/debian/"],
    )
    self.assertNotEqual(res_hash.returncode, 0)
    self.assertIn("size/checksum mismatch", res_hash.stderr)

    # 3. InRelease plaintext diverging from Release must fail cmp.
    repo_cmp: Path = self.root / "repo-cmp"
    self._init_signed_repo(repo_cmp)
    (repo_cmp / "public/dists/trixie/InRelease").write_text("-----BEGIN PGP SIGNED MESSAGE-----\nDifferent\n-----END PGP SIGNATURE-----\n", encoding="utf-8")
    res_cmp: subprocess.CompletedProcess[str] = self._run(
      ["upload", "--repo-dir", str(repo_cmp), "--upload-method", "s3", "--destination", "s3://bucket/debian/"],
    )
    self.assertNotEqual(res_cmp.returncode, 0)

    # 4. Path traversal inside Release SHA256 list must be rejected.
    repo_trav: Path = self.root / "repo-trav"
    self._init_signed_repo(repo_trav)
    bad_hash: str = hashlib.sha256(b"x").hexdigest()
    bad_rel: str = f"Codename: trixie\nSHA256:\n {bad_hash} 1 ../escape\n"
    (repo_trav / "public/dists/trixie/Release").write_text(bad_rel, encoding="utf-8")
    (repo_trav / "public/dists/trixie/InRelease").write_text(
      f"-----BEGIN PGP SIGNED MESSAGE-----\n{bad_rel}-----END PGP SIGNATURE-----\n",
      encoding="utf-8",
    )
    res_trav: subprocess.CompletedProcess[str] = self._run(
      ["upload", "--repo-dir", str(repo_trav), "--upload-method", "s3", "--destination", "s3://bucket/debian/"],
    )
    self.assertNotEqual(res_trav.returncode, 0)
    self.assertIn("Invalid or unsafe SHA256 index entry", res_trav.stderr)

  def test_rsync_upload_order_dry_run_and_short_circuit(self) -> None:
    repo_dir: Path = self.root / "repo-rsync"
    self._init_signed_repo(repo_dir)
    res: subprocess.CompletedProcess[str] = self._run(
      [
        "upload",
        "--repo-dir",
        str(repo_dir),
        "--upload-method",
        "rsync",
        "--destination",
        "ops@apt.example.com:/srv/www/debian///",
        "--dry-run",
      ],
    )
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("Upload dry run completed", res.stdout)
    rsync_calls: List[str] = [line for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.startswith("rsync ")]
    self.assertEqual(len(rsync_calls), 6)
    self.assertIn("ops@apt.example.com:/srv/www/debian/pool/", rsync_calls[0])
    self.assertIn("archive-keyring.gpg ops@apt.example.com:/srv/www/debian/", rsync_calls[1])
    self.assertIn("/indexes/dists/ ops@apt.example.com:/srv/www/debian/dists/", rsync_calls[2])
    self.assertTrue(rsync_calls[3].endswith("dists/trixie/Release"))
    self.assertTrue(rsync_calls[4].endswith("dists/trixie/Release.gpg"))
    self.assertTrue(rsync_calls[5].endswith("dists/trixie/InRelease"))
    self.assertTrue(all("--dry-run" in call and "--protect-args" in call and "--delete" not in call for call in rsync_calls))

    # Failure during indexes transfer must prevent Release/Release.gpg/InRelease publication and clean up.
    self.log_file.unlink()
    fail_res: subprocess.CompletedProcess[str] = self._run(
      ["upload", "--repo-dir", str(repo_dir), "--upload-method", "rsync", "--destination", "ops@apt.example.com:/srv/www/debian/"],
      extra_env={"FAKE_RSYNC_FAIL_ON": "/indexes/dists/"},
    )
    self.assertNotEqual(fail_res.returncode, 0)
    failed_calls: List[str] = [line for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.startswith("rsync ")]
    self.assertEqual(len(failed_calls), 3)
    self.assertFalse((repo_dir / ".pnpm-update.lock").exists())
    self.assertEqual(list(repo_dir.glob(".pnpm-upload.*")), [])

  def test_s3_upload_order_env_precedence_and_cache_control(self) -> None:
    repo_dir: Path = self.root / "repo-s3"
    self._init_signed_repo(repo_dir)
    res: subprocess.CompletedProcess[str] = self._run(
      ["upload", "--aws-region", "eu-west-1"],
      extra_env={
        "PNPM_REPO_DIR": str(repo_dir),
        "PNPM_UPLOAD_METHOD": "s3",
        "PNPM_UPLOAD_DESTINATION": "s3://my-linux-packages/debian",
        "PNPM_AWS_PROFILE": "packages",
        "PNPM_AWS_REGION": "us-east-1",
        "PNPM_S3_ENDPOINT_URL": "https://objects.example.com",
        "PNPM_UPLOAD_DRY_RUN": "0",
      },
    )
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("Repository upload completed: s3://my-linux-packages/debian/", res.stdout)
    aws_calls: List[str] = [line for line in self.log_file.read_text(encoding="utf-8").splitlines() if line.startswith("aws ")]
    self.assertEqual(len(aws_calls), 6)
    self.assertIn("s3 sync ", aws_calls[0])
    self.assertIn("s3://my-linux-packages/debian/pool/", aws_calls[0])
    self.assertIn("--profile packages --region eu-west-1 --endpoint-url https://objects.example.com", aws_calls[0])
    self.assertIn("s3://my-linux-packages/debian/archive-keyring.gpg", aws_calls[1])
    self.assertIn("s3://my-linux-packages/debian/dists/", aws_calls[2])
    self.assertIn("dists/trixie/Release ", aws_calls[3])
    self.assertIn("dists/trixie/Release.gpg ", aws_calls[4])
    self.assertIn("dists/trixie/InRelease ", aws_calls[5])
    for mutable_call in aws_calls[1:]:
      self.assertIn("--cache-control no-cache", mutable_call)
      self.assertNotIn("--delete", mutable_call)
      self.assertNotIn("--acl", mutable_call)


if __name__ == "__main__":
  unittest.main()
