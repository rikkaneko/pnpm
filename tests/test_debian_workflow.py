from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Tuple


REPO_ROOT: Path = Path(__file__).resolve().parent.parent
FINGERPRINT_A: str = "0123456789ABCDEF0123456789ABCDEF01234567"
FINGERPRINT_B: str = "FEDCBA9876543210FEDCBA9876543210FEDCBA98"


def _write_executable(path: Path, content: str) -> None:
  """Write a script file and mark it executable for isolated fake-tool shims."""
  path.write_text(content, encoding="utf-8")
  path.chmod(0o755)


def _make_fake_deb(path: Path, package: str, version: str, arch: str, maintainer: str, payload: str = "bin") -> None:
  """Create a deterministic JSON-backed fake .deb file understood by fake dpkg-deb."""
  data: Dict[str, str] = {
    "Package": package,
    "Version": version,
    "Architecture": arch,
    "Maintainer": maintainer,
    "Payload": payload,
  }
  path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")


class TestDebianMetadata(unittest.TestCase):
  """Verify repository debian/ packaging definitions match pnpm's build contract."""

  def test_source_format_clean_install_and_docs(self) -> None:
    self.assertEqual((REPO_ROOT / "debian/source/format").read_text(encoding="utf-8").strip(), "3.0 (quilt)")
    self.assertEqual((REPO_ROOT / "debian/clean").read_text(encoding="utf-8").strip(), "target/debian/")
    self.assertEqual(
      (REPO_ROOT / "debian/pnpm.install").read_text(encoding="utf-8").strip(),
      "target/debian/${env:DEB_HOST_RUST_TYPE}/${env:PNPM_CARGO_PROFILE}/pnpm usr/bin",
    )
    docs_lines: List[str] = [
      line.strip()
      for line in (REPO_ROOT / "debian/pnpm.docs").read_text(encoding="utf-8").splitlines()
      if line.strip()
    ]
    self.assertEqual(docs_lines, ["README.md", "pnpm/npm/pnpm/THIRD-PARTY-NOTICES.md"])
    lintian_overrides: str = (REPO_ROOT / "debian/pnpm.lintian-overrides").read_text(encoding="utf-8")
    self.assertIn("pnpm: embedded-library libyaml*", lintian_overrides)

  def test_control_has_no_runtime_node_or_npm_dependency(self) -> None:
    control: str = (REPO_ROOT / "debian/control").read_text(encoding="utf-8")
    self.assertIn("Source: pnpm\n", control)
    self.assertIn("Package: pnpm\n", control)
    self.assertIn("Architecture: amd64 arm64\n", control)
    self.assertIn("debhelper-compat (= 13)", control)
    self.assertIn("cmake,", control)
    self.assertIn("pkg-config,", control)
    self.assertNotIn("rustc", control)
    self.assertNotIn("nodejs", control)
    self.assertIn("Depends: ${shlibs:Depends}, ${misc:Depends}\n", control)
    self.assertIn("Recommends: ca-certificates\n", control)
    self.assertIn("Suggests: git\n", control)

  def test_rules_is_executable_and_scoped_to_pnpm_cli(self) -> None:
    rules_path: Path = REPO_ROOT / "debian/rules"
    mode: int = rules_path.stat().st_mode
    self.assertTrue(bool(mode & stat.S_IXUSR), "debian/rules must be executable")
    rules: str = rules_path.read_text(encoding="utf-8")
    self.assertNotIn("include /usr/share/rustc/architecture.mk", rules)
    self.assertIn("x86_64-unknown-linux-gnu", rules)
    self.assertIn("ARCH_RUSTFLAGS := -C target-cpu=x86-64-v3", rules)
    self.assertIn("aarch64-unknown-linux-gnu", rules)
    self.assertIn("ARCH_RUSTFLAGS :=\n", rules)
    self.assertIn("PNPM_CARGO_PROFILE ?= release", rules)
    self.assertIn("ifneq ($(PNPM_CARGO_PROFILE),release)", rules)
    self.assertIn("ifneq ($(PNPM_CARGO_PROFILE),release-debug)", rules)
    self.assertIn("export PNPM_CARGO_PROFILE", rules)
    self.assertIn("export CARGO_NET_OFFLINE := true", rules)
    self.assertNotIn("CARGO_PROFILE_RELEASE_DEBUG", rules)
    self.assertNotIn("CARGO_PROFILE_RELEASE_STRIP", rules)
    self.assertNotIn("-C debuginfo=2", rules)
    self.assertNotIn('strip="none"', rules)
    self.assertIn("cargo build --profile $(PNPM_CARGO_PROFILE) --locked --offline -p pnpm-cli --bin pnpm", rules)
    self.assertIn("override_dh_strip:; dh_strip --no-automatic-dbgsym;", rules)
    self.assertIn(
      "TEST_CRATES := pnpm-lockfile pnpm-package-manifest pnpm-package-name pnpm-workspace pnpm-deps-path pnpm-tarball pnpm-store-dir",
      rules,
    )
    self.assertIn("cargo test --locked --offline --lib $(foreach crate,$(TEST_CRATES),-p $(crate))", rules)
    self.assertNotIn("cargo test --locked --offline -p pnpm-cli", rules)
    self.assertIn("dh_clean --exclude=.debian-cargo-home", rules)

  def test_changelog_matches_upstream_version_and_copyright_covers_licenses(self) -> None:
    pkg_json: Dict[str, object] = json.loads((REPO_ROOT / "pnpm/npm/pnpm/package.json").read_text(encoding="utf-8"))
    upstream_version: str = str(pkg_json["version"])
    defaults_rs: str = (REPO_ROOT / "pnpm/crates/config/src/defaults.rs").read_text(encoding="utf-8")
    self.assertIn(f'PNPM_VERSION: &str = "{upstream_version}"', defaults_rs)
    changelog: str = (REPO_ROOT / "debian/changelog").read_text(encoding="utf-8")
    self.assertTrue(changelog.startswith(f"pnpm ({upstream_version}-1) "))
    copyright_text: str = (REPO_ROOT / "debian/copyright").read_text(encoding="utf-8")
    self.assertIn("Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/", copyright_text)
    self.assertIn("License: MIT", copyright_text)
    self.assertIn("License: BSD-2-Clause", copyright_text)
    self.assertIn("Files: pnpr/*", copyright_text)
    self.assertIn("PolyForm-Shield-1.0.0", copyright_text)


class TestPackageDebianWorkflow(unittest.TestCase):
  """Exercise scripts/package-debian.sh and update-apt-repo.sh with isolated fake tools."""

  def setUp(self) -> None:
    self.temp_dir: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(prefix="pnpm-deb-test-")
    self.root: Path = Path(self.temp_dir.name).resolve()
    self.project: Path = self.root / "project"
    self.fake_bin: Path = self.root / "fake-bin"
    self.state_dir: Path = self.root / "fake-state"
    self.log_file: Path = self.state_dir / "invocations.log"
    self.os_release: Path = self.state_dir / "os-release"
    self.project.mkdir()
    self.fake_bin.mkdir()
    self.state_dir.mkdir()

    self.os_release.write_text('ID=debian\nVERSION_ID="13"\n', encoding="utf-8")

    # Populate minimal pnpm checkout layout mirroring required files and local ignored dirs.
    (self.project / "Cargo.toml").write_text('[workspace]\nmembers = ["pnpm/crates/cli"]\n', encoding="utf-8")
    (self.project / "Cargo.lock").write_text("# lock v1\n", encoding="utf-8")
    (self.project / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.100.1"\n', encoding="utf-8")
    (self.project / "pnpm/npm/pnpm").mkdir(parents=True)
    (self.project / "pnpm/npm/pnpm/package.json").write_text(
      json.dumps({"name": "pnpm", "version": "12.30.1"}),
      encoding="utf-8",
    )
    (self.project / "pnpm/crates/config/src").mkdir(parents=True)
    (self.project / "pnpm/crates/config/src/defaults.rs").write_text(
      'pub const PNPM_VERSION: &str = "12.30.1";\n',
      encoding="utf-8",
    )
    shutil.copytree(REPO_ROOT / "debian", self.project / "debian")
    (self.project / "scripts").mkdir()
    # Point /etc/os-release at the fixture file inside the temporary test copy only.
    script_text: str = (REPO_ROOT / "scripts/package-debian.sh").read_text(encoding="utf-8")
    patched_script: str = script_text.replace("/etc/os-release", str(self.os_release))
    _write_executable(self.project / "scripts/package-debian.sh", patched_script)
    shutil.copy2(REPO_ROOT / "scripts/update-apt-repo.sh", self.project / "scripts/update-apt-repo.sh")
    (self.project / "scripts/update-apt-repo.sh").chmod(0o755)

    # Add local directories that must be excluded when copying working source.
    (self.project / "podlet").mkdir()
    (self.project / "podlet/sentinel.txt").write_text("must not copy\n", encoding="utf-8")
    (self.project / "node_modules/foo").mkdir(parents=True)
    (self.project / "node_modules/foo/index.js").write_text("module.exports = {};\n", encoding="utf-8")
    (self.project / ".git").mkdir()
    (self.project / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    self._install_fake_tools()

  def tearDown(self) -> None:
    self.temp_dir.cleanup()

  def _install_fake_tools(self) -> None:
    """Install fake Debian/Cargo/GPG/reprepro shims to test script logic without system mutation."""
    real_mv: str = shutil.which("mv") or "/bin/mv"
    py: str = shutil.which("python3") or "/usr/bin/python3"

    # GNU-compatible realpath (-m / -e), nproc, and mv (-T --no-clobber) for macOS host runs.
    _write_executable(
      self.fake_bin / "realpath",
      f"""#!{py}
import os, sys
mode = None
args = []
i = 1
while i < len(sys.argv):
  a = sys.argv[i]
  if a == "--":
    args.extend(sys.argv[i + 1:])
    break
  elif a in ("-m", "-e"):
    mode = a
  else:
    args.append(a)
  i += 1
if len(args) != 1:
  sys.exit(1)
target = args[0]
if mode == "-e" and not os.path.exists(target):
  sys.stderr.write(f"realpath: {{target}}: No such file or directory\\n")
  sys.exit(1)
print(os.path.realpath(target))
""",
    )
    _write_executable(
      self.fake_bin / "nproc",
      "#!/usr/bin/env bash\nprintf '%s\\n' 4;\n",
    )
    _write_executable(
      self.fake_bin / "mv",
      f"""#!{py}
import os, subprocess, sys
args = sys.argv[1:]
if "-T" in args and "--no-clobber" in args:
  filtered = [a for a in args if a not in ("-T", "--no-clobber", "--")]
  src, dst = filtered[0], filtered[1]
  if os.path.lexists(dst):
    sys.exit(0)
  os.rename(src, dst)
  sys.exit(0)
sys.exit(subprocess.call(["{real_mv}"] + args))
""",
    )
    _write_executable(
      self.fake_bin / "dpkg",
      f"""#!{py}
import os, re, sys
args = sys.argv[1:]
if args == ["--print-architecture"]:
  print(os.environ.get("FAKE_ARCH", "amd64"))
  sys.exit(0)
if len(args) == 2 and args[0] == "--validate-version":
  if not re.match(r"^([0-9]+:)?[0-9][A-Za-z0-9.+~:-]*$", args[1]):
    sys.stderr.write("invalid version\\n")
    sys.exit(1)
  sys.exit(0)
if len(args) == 4 and args[0] == "--compare-versions" and args[2] == "ge":
  def parse(v: str):
    return tuple(int(p) for p in v.split("-")[0].split("."))
  sys.exit(0 if parse(args[1]) >= parse(args[3]) else 1)
sys.exit(1)
""",
    )
    _write_executable(
      self.fake_bin / "dpkg-deb",
      f"""#!{py}
import json, os, pathlib, sys
args = sys.argv[1:]
if len(args) == 3 and args[0] == "-f":
  data = json.loads(pathlib.Path(args[1]).read_text(encoding="utf-8"))
  print(data.get(args[2], ""))
  sys.exit(0)
if len(args) == 2 and args[0] in ("--info", "--contents"):
  data = json.loads(pathlib.Path(args[1]).read_text(encoding="utf-8"))
  print(json.dumps(data))
  sys.exit(0)
if len(args) == 3 and args[0] == "--extract":
  pkg, dest = pathlib.Path(args[1]), pathlib.Path(args[2])
  bin_path = dest / "usr/bin/pnpm"
  bin_path.parent.mkdir(parents=True, exist_ok=True)
  ver = os.environ.get("FAKE_EXTRACTED_VERSION", "12.30.1")
  fail_init = os.environ.get("FAKE_FAIL_SMOKE_INIT", "0") == "1"
  bin_path.write_text(
    "#!/usr/bin/env bash\\n"
    f"printf 'smoke-cwd=%s manage=%s args=%s\\\\n' \\"$PWD\\" \\"${{{{PNPM_CONFIG_MANAGE_PACKAGE_MANAGER_VERSIONS:-}}}}\\" \\"$*\\" >> {str(self.log_file)!r};\\n"
    "if [[ \\"$1\\" == --version ]]; then\\n"
    f"  printf '%s\\\\n' {{ver!r}};\\n"
    "elif [[ \\"$1\\" == --help ]]; then\\n"
    "  printf 'Usage: pnpm [OPTIONS] <COMMAND>\\\\n';\\n"
    "elif [[ \\"$1\\" == init ]]; then\\n"
    f"  if [[ {{int(fail_init)}} == 1 ]]; then exit 0; fi;\\n"
    "  printf '{{\\\"name\\\": \\\"smoke\\\"}}\\\\n' > package.json;\\n"
    "fi;\\n",
    encoding="utf-8",
  )
  bin_path.chmod(0o755)
  sys.exit(0)
sys.exit(1)
""",
    )
    _write_executable(
      self.fake_bin / "rustc",
      f"""#!/usr/bin/env bash
printf 'rustc cwd=%s args=%s\\n' "$PWD" "$*" >> "{self.log_file}";
if [[ "$1" == --version ]]; then
  printf 'rustc %s (fake)\\n' "${{FAKE_RUSTC_VERSION:-1.100.1}}";
elif [[ "$1" == -vV ]]; then
  arch="${{FAKE_ARCH:-amd64}}";
  if [[ "$arch" == arm64 ]]; then default_host=aarch64-unknown-linux-gnu; else default_host=x86_64-unknown-linux-gnu; fi;
  printf 'host: %s\\n' "${{FAKE_RUST_HOST:-$default_host}}";
fi;
""",
    )
    _write_executable(
      self.fake_bin / "cargo",
      f"""#!/usr/bin/env bash
printf 'cargo offline=%s home=%s args=%s\\n' "${{CARGO_NET_OFFLINE:-}}" "${{CARGO_HOME:-}}" "$*" >> "{self.log_file}";
exit 0;
""",
    )
    _write_executable(
      self.fake_bin / "dpkg-parsechangelog",
      f"""#!{py}
import pathlib, re, sys
args = sys.argv[1:]
changelog = pathlib.Path("debian/changelog")
i = 0
while i < len(args):
  if args[i] == "--file":
    changelog = pathlib.Path(args[i + 1])
    i += 2
  elif args[i] == "--show-field":
    i += 2
  else:
    i += 1
first = changelog.read_text(encoding="utf-8").splitlines()[0]
m = re.match(r"^[^ ]+ \\(([^)]+)\\)", first)
if not m:
  sys.exit(1)
print(m.group(1))
""",
    )
    _write_executable(
      self.fake_bin / "dch",
      f"""#!{py}
import os, pathlib, sys
args = sys.argv[1:]
changelog = pathlib.Path("debian/changelog")
pkg = "pnpm"
ver = ""
dist = "trixie"
msg = args[-1]
for idx, a in enumerate(args):
  if a == "--changelog":
    changelog = pathlib.Path(args[idx + 1])
  elif a == "--package":
    pkg = args[idx + 1]
  elif a == "--newversion":
    ver = args[idx + 1]
  elif a == "--distribution":
    dist = args[idx + 1]
name = os.environ.get("DEBFULLNAME", "Unknown")
email = os.environ.get("DEBEMAIL", "unknown@example.com")
changelog.write_text(
  f"{{pkg}} ({{ver}}) {{dist}}; urgency=medium\\n\\n  * {{msg}}\\n\\n -- {{name}} <{{email}}>  Fri, 18 Dec 2026 12:00:00 +0800\\n",
  encoding="utf-8",
)
""",
    )
    _write_executable(
      self.fake_bin / "dpkg-buildpackage",
      f"""#!{py}
import json, os, pathlib, re, sys
log = pathlib.Path({str(self.log_file)!r})
with log.open("a", encoding="utf-8") as fh:
  fh.write(
    f"dpkg-buildpackage args={{' '.join(sys.argv[1:])}} "
    f"deb_opts={{os.environ.get('DEB_BUILD_OPTIONS', '')}} "
    f"deb_profiles={{os.environ.get('DEB_BUILD_PROFILES', '')}} "
    f"cargo_profile={{os.environ.get('PNPM_CARGO_PROFILE', '')}} "
    f"offline={{os.environ.get('CARGO_NET_OFFLINE', '')}} "
    f"has_podlet={{int(pathlib.Path('podlet').exists())}} "
    f"has_node_modules={{int(pathlib.Path('node_modules').exists())}} "
    f"has_git={{int(pathlib.Path('.git').exists())}}\\n"
  )
if os.environ.get("FAKE_MUTATE_LOCKFILE") == "1":
  pathlib.Path("Cargo.lock").write_text("# mutated\\n", encoding="utf-8")
if os.environ.get("FAKE_FAIL_BUILD") == "1":
  sys.exit(1)
control_text = pathlib.Path("debian/control").read_text(encoding="utf-8")
maint_match = re.search(r"^Maintainer: (.+)$", control_text, re.M)
maintainer = maint_match.group(1) if maint_match else ""
changelog_text = pathlib.Path("debian/changelog").read_text(encoding="utf-8")
ver = re.match(r"^[^ ]+ \\(([^)]+)\\)", changelog_text.splitlines()[0]).group(1)
with log.open("a", encoding="utf-8") as fh:
  fh.write(f"built-changelog-lines={{len(changelog_text.splitlines())}} maint={{maintainer}}\\n")
arch = os.environ.get("FAKE_ARCH", "amd64")
archive_ver = ver.split(":", 1)[-1]
parent = pathlib.Path("..").resolve()
pkg_name = os.environ.get("FAKE_BUILT_PKG_NAME", "pnpm")
deb_path = parent / f"pnpm_{{archive_ver}}_{{arch}}.deb"
dbgsym_path = parent / f"pnpm-dbgsym_{{archive_ver}}_{{arch}}.deb"
changes_path = parent / f"pnpm_{{archive_ver}}_{{arch}}.changes"
buildinfo_path = parent / f"pnpm_{{archive_ver}}_{{arch}}.buildinfo"
deb_path.write_text(json.dumps({{
  "Package": pkg_name,
  "Version": ver,
  "Architecture": arch,
  "Maintainer": maintainer,
  "Payload": f"built-{{ver}}-{{arch}}",
}}, sort_keys=True), encoding="utf-8")
if os.environ.get("PNPM_CARGO_PROFILE") == "release-debug":
  dbgsym_path.write_text("dbgsym-data\\n", encoding="utf-8")
signed_marker = "SIGNED" if "--no-sign" not in sys.argv[1:] else "UNSIGNED"
changes_path.write_text(f"Changes: {{ver}} {{signed_marker}}\\n", encoding="utf-8")
buildinfo_path.write_text(f"Buildinfo: {{ver}} {{signed_marker}}\\n", encoding="utf-8")
""",
    )
    _write_executable(
      self.fake_bin / "lintian",
      f"""#!/usr/bin/env bash
printf 'lintian %s\\n' "$*" >> "{self.log_file}";
if [[ "${{FAKE_FAIL_LINTIAN:-0}}" == 1 ]]; then exit 1; fi;
""",
    )
    _write_executable(
      self.fake_bin / "dscverify",
      f"""#!/usr/bin/env bash
printf 'dscverify %s\\n' "$*" >> "{self.log_file}";
if [[ "${{FAKE_FAIL_DSCVERIFY:-0}}" == 1 ]]; then exit 1; fi;
""",
    )
    _write_executable(
      self.fake_bin / "gpg",
      f"""#!{py}
import os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(self.log_file)!r}).open("a", encoding="utf-8") as fh:
  fh.write(f"gpg {{' '.join(args)}}\\n")
avail = os.environ.get("FAKE_GPG_KEY", {FINGERPRINT_A!r}).upper()
if "--list-secret-keys" in args:
  req = args[-1].upper()
  if req == avail:
    print(f"fpr:::::::::{{avail}}:")
  sys.exit(0)
if "--detach-sign" in args:
  out_idx = args.index("--output") + 1
  pathlib.Path(args[out_idx]).write_text("sig\\n", encoding="utf-8")
  sys.exit(0)
if "--export" in args:
  sys.stdout.write(f"PUBKEY:{{avail}}\\n")
  sys.exit(0)
sys.exit(0)
""",
    )
    _write_executable(
      self.fake_bin / "gpgv",
      f"""#!/usr/bin/env bash
printf 'gpgv %s\\n' "$*" >> "{self.log_file}";
if [[ "${{FAKE_FAIL_GPGV:-0}}" == 1 ]]; then exit 1; fi;
""",
    )
    _write_executable(
      self.fake_bin / "reprepro",
      f"""#!{py}
import json, os, pathlib, shutil, sys
args = sys.argv[1:]
with pathlib.Path({str(self.log_file)!r}).open("a", encoding="utf-8") as fh:
  fh.write(f"reprepro {{' '.join(args)}}\\n")
basedir = pathlib.Path(args[args.index("--basedir") + 1])
outdir = pathlib.Path(args[args.index("--outdir") + 1])
db_file = basedir / "db/packages.json"
db_file.parent.mkdir(parents=True, exist_ok=True)
records = json.loads(db_file.read_text(encoding="utf-8")) if db_file.exists() else {{}}
if "includedeb" in args:
  idx = args.index("includedeb")
  deb = pathlib.Path(args[idx + 2])
  meta = json.loads(deb.read_text(encoding="utf-8"))
  pool_dir = outdir / "pool/main/p/pnpm"
  pool_dir.mkdir(parents=True, exist_ok=True)
  dest = pool_dir / deb.name
  if os.environ.get("FAKE_SKIP_REPREPRO_IMPORT") != "1":
    shutil.copy2(deb, dest)
    records[f"{{meta['Package']}}:{{meta['Architecture']}}"] = {{
      "version": meta["Version"],
      "file": str(dest),
    }}
    db_file.write_text(json.dumps(records, sort_keys=True), encoding="utf-8")
  sys.exit(0)
if "export" in args:
  dist = outdir / "dists/trixie"
  dist.mkdir(parents=True, exist_ok=True)
  (dist / "Release").write_text("Suite: trixie\\n", encoding="utf-8")
  (dist / "Release.gpg").write_text("sig\\n", encoding="utf-8")
  (dist / "InRelease").write_text("Suite: trixie\\n", encoding="utf-8")
  sys.exit(0)
if "check" in args or "checkpool" in args:
  sys.exit(0)
if "list" in args:
  arch = args[args.index("--architecture") + 1]
  fmt = args[args.index("--list-format") + 1]
  pkg = args[-1]
  rec = records.get(f"{{pkg}}:{{arch}}")
  if rec:
    if "${{version}}" in fmt:
      print(rec["version"])
    elif "${{$fullfilename}}" in fmt:
      print(rec["file"])
  sys.exit(0)
sys.exit(0)
""",
    )
    _write_executable(
      self.fake_bin / "apt-get",
      f"""#!/usr/bin/env bash
printf 'apt-get %s\\n' "$*" >> "{self.log_file}";
""",
    )
    _write_executable(
      self.fake_bin / "sudo",
      f"""#!/usr/bin/env bash
printf 'sudo %s\\n' "$*" >> "{self.log_file}";
if [[ "$1" == -n ]]; then shift; fi;
exec "$@";
""",
    )
    for simple in ("dh", "cmake", "pkg-config", "git", "node", "jq"):
      if simple == "jq":
        _write_executable(
          self.fake_bin / "jq",
          f"""#!{py}
import json, pathlib, sys
data = json.loads(pathlib.Path(sys.argv[-1]).read_text(encoding="utf-8"))
val = data.get("version")
if not val:
  sys.exit(1)
print(val)
""",
        )
      else:
        _write_executable(self.fake_bin / simple, "#!/usr/bin/env bash\nexit 0;\n")

  def _run_workflow(
    self,
    args: List[str],
    extra_env: Optional[Dict[str, str]] = None,
    cwd: Optional[Path] = None,
    script: Optional[Path] = None,
  ) -> subprocess.CompletedProcess[str]:
    env: Dict[str, str] = {
      "PATH": f"{self.fake_bin}:/usr/bin:/bin",
      "HOME": str(self.root / "home"),
      "TMPDIR": str(self.root / "tmp"),
    }
    Path(env["HOME"]).mkdir(exist_ok=True)
    Path(env["TMPDIR"]).mkdir(exist_ok=True)
    if extra_env:
      env.update(extra_env)
    target_script: Path = script or (self.project / "scripts/package-debian.sh")
    return subprocess.run(
      ["bash", str(target_script), *args],
      cwd=str(cwd or self.project),
      env=env,
      capture_output=True,
      text=True,
      check=False,
    )

  def test_real_script_help_has_no_side_effects(self) -> None:
    res: subprocess.CompletedProcess[str] = self._run_workflow(
      ["--help"],
      script=REPO_ROOT / "scripts/package-debian.sh",
    )
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("PNPM_ACTION", res.stdout)
    self.assertIn("rust-toolchain.toml", res.stdout)
    self.assertFalse(self.log_file.exists())

  def test_rejects_non_debian_13_host(self) -> None:
    self.os_release.write_text('ID=debian\nVERSION_ID="12"\n', encoding="utf-8")
    res: subprocess.CompletedProcess[str] = self._run_workflow(
      ["--action", "build", "--username", "Dev Name", "--email", "dev@example.com", "--no-sign-build"],
    )
    self.assertNotEqual(res.returncode, 0)
    self.assertIn("native Debian 13", res.stderr)

  def test_validation_rejects_bad_inputs(self) -> None:
    cases: List[Tuple[List[str], Dict[str, str], str]] = [
      (["--action", "invalid"], {}, "Invalid action"),
      (["--action", "build", "--username", "Bad<Name>", "--email", "a@example.com", "--no-sign-build"], {}, "--username"),
      (["--action", "build", "--username", "Good Name", "--email", "not-an-email", "--no-sign-build"], {}, "--email"),
      (["--action", "build", "--username", "Good Name", "--email", "a@example.com", "--version", "-1", "--no-sign-build"], {}, "Invalid Debian version"),
      (["--action", "build", "--username", "Good Name", "--email", "a@example.com", "--jobs", "0", "--no-sign-build"], {}, "--jobs"),
      (["--action", "build", "--username", "Good Name", "--email", "a@example.com", "--profile", "dev", "--no-sign-build"], {}, "Invalid Cargo profile"),
      (["--action", "build", "--username", "Good Name", "--email", "a@example.com", "--gpg-sign-key", "SHORT"], {}, "full primary-key fingerprint"),
      (["--action", "repo", "--gpg-sign-key", FINGERPRINT_A], {}, "--amd64-package"),
      (["--action", "build", "--username", "Good Name", "--email", "a@example.com", "--no-sign-build", "--amd64-package", "/tmp/x.deb"], {}, "only to repo/all"),
      (["--action", "build", "--username", "Good Name", "--email", "a@example.com", "--no-sign-build"], {"PNPM_CI": "maybe"}, "Invalid boolean"),
      (["--action", "build", "--username", "Good Name", "--email", "a@example.com", "--no-sign-build", "--output-dir", str(self.project)], {}, "dedicated subdirectories"),
    ]
    for args, extra_env, expected in cases:
      with self.subTest(args=args, extra_env=extra_env):
        res: subprocess.CompletedProcess[str] = self._run_workflow(args, extra_env=extra_env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(expected, res.stderr)

  def test_rejects_older_rustc_and_reports_rustup_guidance(self) -> None:
    res: subprocess.CompletedProcess[str] = self._run_workflow(
      ["--action", "build", "--username", "Dev Name", "--email", "dev@example.com", "--no-sign-build"],
      extra_env={"FAKE_RUSTC_VERSION": "1.85.1"},
    )
    self.assertNotEqual(res.returncode, 0)
    self.assertIn("rustc >= 1.100.1", res.stderr)
    self.assertIn("rustup toolchain install 1.100.1", res.stderr)

  def test_missing_rustc_shows_rustup_hint_without_running_apt(self) -> None:
    (self.fake_bin / "rustc").unlink()
    res: subprocess.CompletedProcess[str] = self._run_workflow(
      ["--action", "build", "--username", "Dev Name", "--email", "dev@example.com", "--no-sign-build"],
    )
    self.assertNotEqual(res.returncode, 0)
    self.assertIn("Missing required tools: rustc", res.stderr)
    self.assertIn("rustup toolchain install 1.100.1", res.stderr)
    self.assertFalse(self.log_file.exists())

  def test_install_deps_is_opt_in_and_excludes_debian_rustc(self) -> None:
    res: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--action",
        "build",
        "--username",
        "CI User",
        "--email",
        "ci@example.com",
        "--no-sign-build",
        "--install-deps",
        "--ci",
      ],
    )
    self.assertEqual(res.returncode, 0, res.stderr)
    log_text: str = self.log_file.read_text(encoding="utf-8")
    self.assertIn("sudo -n env DEBIAN_FRONTEND=noninteractive apt-get update", log_text)
    apt_install_lines: List[str] = [
      line for line in log_text.splitlines() if line.startswith("apt-get install ")
    ]
    self.assertEqual(len(apt_install_lines), 1)
    self.assertIn("--no-install-recommends", apt_install_lines[0])
    self.assertIn("cmake", apt_install_lines[0])
    self.assertNotIn(" nodejs", apt_install_lines[0])
    self.assertNotIn(" rustc", apt_install_lines[0])
    self.assertNotIn(" cargo", apt_install_lines[0])

  def test_signed_all_amd64_happy_path_preserves_checkout_and_verifies_repo(self) -> None:
    orig_control: str = (self.project / "debian/control").read_text(encoding="utf-8")
    orig_changelog: str = (self.project / "debian/changelog").read_text(encoding="utf-8")
    orig_lock: str = (self.project / "Cargo.lock").read_text(encoding="utf-8")

    out_dir: Path = self.root / "out"
    repo_dir: Path = self.root / "repo"
    cache_dir: Path = self.root / "cache"
    caller_dir: Path = self.root / "caller"
    caller_dir.mkdir()

    res: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--username",
        "CLI Maintainer",
        "--email",
        "cli@example.com",
        "--gpg-sign-key",
        FINGERPRINT_A.lower(),
        "--output-dir",
        str(out_dir),
        "--repo-dir",
        str(repo_dir),
        "--cache-dir",
        str(cache_dir),
        "--jobs",
        "2",
      ],
      extra_env={
        "PNPM_USERNAME": "Env Maintainer",
        "DEBFULLNAME": "Debian Fallback",
        "DEB_BUILD_OPTIONS": "nocheck",
        "DEB_BUILD_PROFILES": "nocheck",
      },
      cwd=caller_dir,
    )
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("Verified build artifacts:", res.stdout)
    self.assertIn("Verified local APT repository:", res.stdout)

    # Original checkout files must remain untouched.
    self.assertEqual((self.project / "debian/control").read_text(encoding="utf-8"), orig_control)
    self.assertEqual((self.project / "debian/changelog").read_text(encoding="utf-8"), orig_changelog)
    self.assertEqual((self.project / "Cargo.lock").read_text(encoding="utf-8"), orig_lock)

    artifact_dir: Path = out_dir / "12.30.1-1/amd64"
    self.assertTrue((artifact_dir / "pnpm_12.30.1-1_amd64.deb").is_file())
    self.assertFalse((artifact_dir / "pnpm-dbgsym_12.30.1-1_amd64.deb").exists())
    self.assertTrue((artifact_dir / "pnpm_12.30.1-1_amd64.changes").is_file())
    self.assertTrue((artifact_dir / "pnpm_12.30.1-1_amd64.buildinfo").is_file())
    self.assertFalse((out_dir / "12.30.1-1/.amd64.lock").exists())

    log_text: str = self.log_file.read_text(encoding="utf-8")
    self.assertIn(f"rustc cwd={self.project}", log_text)
    self.assertIn("cargo offline=false", log_text)
    self.assertIn("fetch --locked --target x86_64-unknown-linux-gnu", log_text)
    self.assertIn("deb_opts=parallel=2 deb_profiles= cargo_profile=release offline=true", log_text)
    self.assertIn("has_podlet=0 has_node_modules=0 has_git=0", log_text)
    self.assertIn(f"--sign-key={FINGERPRINT_A} --force-sign", log_text)
    self.assertIn("maint=CLI Maintainer <cli@example.com>", log_text)
    self.assertIn("manage=false args=--version", log_text)
    self.assertIn("manage=false args=init --bare --no-init-package-manager", log_text)

    # Second build into the same artifact directory must be refused.
    rerun: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--action",
        "build",
        "--username",
        "CLI Maintainer",
        "--email",
        "cli@example.com",
        "--no-sign-build",
        "--output-dir",
        str(out_dir),
      ],
    )
    self.assertNotEqual(rerun.returncode, 0)
    self.assertIn("Refusing to replace artifact directory", rerun.stderr)

  def test_arm64_unsigned_skip_fetch_and_ci_signed_wrapper(self) -> None:
    out_dir: Path = self.root / "out-arm64"
    res: subprocess.CompletedProcess[str] = self._run_workflow(
      [],
      extra_env={
        "FAKE_ARCH": "arm64",
        "PNPM_ACTION": "build",
        "DEBFULLNAME": "Arm Builder",
        "DEBEMAIL": "arm@example.com",
        "PNPM_VERSION": "12.30.1-2",
        "PNPM_OUTPUT_DIR": str(out_dir),
        "PNPM_SKIP_FETCH": "1",
        "PNPM_NO_SIGN_BUILD": "true",
        "PNPM_CI": "1",
      },
    )
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertTrue((out_dir / "12.30.1-2/arm64/pnpm_12.30.1-2_arm64.deb").is_file())
    log_text: str = self.log_file.read_text(encoding="utf-8")
    self.assertNotIn("cargo offline=false", log_text)
    self.assertIn("--no-sign", log_text)
    self.assertIn("dscverify --no-conf --no-default-keyrings --nosigcheck", log_text)
    # New version keeps previous changelog history instead of replacing it.
    self.assertIn("built-changelog-lines=11", log_text)

    # Signed CI build with --profile release-debug overrides env and collects -dbgsym.
    self.log_file.unlink()
    out_ci: Path = self.root / "out-ci-signed"
    res_ci: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--action",
        "build",
        "--username",
        "CI Signer",
        "--email",
        "ci@example.com",
        "--gpg-sign-key",
        FINGERPRINT_A,
        "--output-dir",
        str(out_ci),
        "--profile",
        "release-debug",
        "--ci",
      ],
      extra_env={"PNPM_CARGO_PROFILE": "release"},
    )
    self.assertEqual(res_ci.returncode, 0, res_ci.stderr)
    self.assertTrue((out_ci / "12.30.1-1/amd64/pnpm-dbgsym_12.30.1-1_amd64.deb").is_file())
    ci_log: str = self.log_file.read_text(encoding="utf-8")
    self.assertIn("cargo_profile=release-debug", ci_log)
    self.assertIn("--pinentry-mode error", ci_log)
    self.assertIn("--sign-command=", ci_log)

  def test_verification_failures_cleanup_and_publish_nothing(self) -> None:
    failure_cases: List[Tuple[str, Dict[str, str], str]] = [
      ("lockfile-drift", {"FAKE_MUTATE_LOCKFILE": "1"}, ""),
      ("wrong-package-name", {"FAKE_BUILT_PKG_NAME": "other"}, "Unexpected Package"),
      ("lintian-fail", {"FAKE_FAIL_LINTIAN": "1"}, ""),
      ("dscverify-fail", {"FAKE_FAIL_DSCVERIFY": "1"}, ""),
      ("bad-extracted-version", {"FAKE_EXTRACTED_VERSION": "0.0.1"}, "Unexpected extracted executable version"),
      ("failed-smoke-init", {"FAKE_FAIL_SMOKE_INIT": "1"}, "did not pass offline CLI smoke checks"),
    ]
    for label, extra_env, expected_stderr in failure_cases:
      with self.subTest(case=label):
        out_dir: Path = self.root / f"out-{label}"
        res: subprocess.CompletedProcess[str] = self._run_workflow(
          [
            "--action",
            "build",
            "--username",
            "Tester",
            "--email",
            "tester@example.com",
            "--no-sign-build",
            "--output-dir",
            str(out_dir),
          ],
          extra_env=extra_env,
        )
        self.assertNotEqual(res.returncode, 0)
        if expected_stderr:
          self.assertIn(expected_stderr, res.stderr)
        self.assertFalse((out_dir / "12.30.1-1/amd64").exists())
        self.assertFalse((out_dir / "12.30.1-1/.amd64.lock").exists())

  def test_repo_only_imports_both_arches_and_detects_skipped_import(self) -> None:
    incoming: Path = self.root / "incoming"
    incoming.mkdir()
    amd64_deb: Path = incoming / "pnpm_12.30.1-1_amd64.deb"
    arm64_deb: Path = incoming / "pnpm_12.30.1-1_arm64.deb"
    _make_fake_deb(amd64_deb, "pnpm", "12.30.1-1", "amd64", "Maint <m@example.com>", payload="amd64-bytes")
    _make_fake_deb(arm64_deb, "pnpm", "12.30.1-1", "arm64", "Maint <m@example.com>", payload="arm64-bytes")

    repo_dir: Path = self.root / "shared-repo"
    res: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--action",
        "repo",
        "--gpg-sign-key",
        FINGERPRINT_A,
        "--amd64-package",
        str(amd64_deb),
        "--arm64-package",
        str(arm64_deb),
        "--repo-dir",
        str(repo_dir),
        "--origin",
        "Custom Origin",
        "--label",
        "Custom Label",
      ],
    )
    self.assertEqual(res.returncode, 0, res.stderr)
    conf_text: str = (repo_dir / "conf/distributions").read_text(encoding="utf-8")
    self.assertIn("Origin: Custom Origin", conf_text)
    self.assertIn("Label: Custom Label", conf_text)

    # Re-importing with a skipped reprepro import and changed bytes must fail verification.
    _make_fake_deb(amd64_deb, "pnpm", "12.30.1-1", "amd64", "Maint <m@example.com>", payload="different-bytes")
    res_skip: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--action",
        "repo",
        "--gpg-sign-key",
        FINGERPRINT_A,
        "--amd64-package",
        str(amd64_deb),
        "--repo-dir",
        str(repo_dir),
      ],
      extra_env={"FAKE_SKIP_REPREPRO_IMPORT": "1"},
    )
    self.assertNotEqual(res_skip.returncode, 0)
    self.assertIn("identical contents", res_skip.stderr)

    # Mismatched versions across architectures must be rejected before repository mutation.
    bad_arm64: Path = incoming / "pnpm_12.30.1-2_arm64.deb"
    _make_fake_deb(bad_arm64, "pnpm", "12.30.1-2", "arm64", "Maint <m@example.com>")
    res_mismatch: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--action",
        "repo",
        "--gpg-sign-key",
        FINGERPRINT_A,
        "--amd64-package",
        str(amd64_deb),
        "--arm64-package",
        str(bad_arm64),
        "--repo-dir",
        str(repo_dir),
      ],
    )
    self.assertNotEqual(res_mismatch.returncode, 0)
    self.assertIn("must match exactly", res_mismatch.stderr)

  def test_defaults_rs_version_mismatch_and_lock_contention(self) -> None:
    out_dir: Path = self.root / "out-lock"
    (out_dir / "12.30.1-1/.amd64.lock").mkdir(parents=True)
    res_lock: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--action",
        "build",
        "--username",
        "Tester",
        "--email",
        "tester@example.com",
        "--no-sign-build",
        "--output-dir",
        str(out_dir),
      ],
    )
    self.assertNotEqual(res_lock.returncode, 0)
    self.assertIn("artifact lock", res_lock.stderr)
    self.assertTrue((out_dir / "12.30.1-1/.amd64.lock").exists())

    (self.project / "pnpm/crates/config/src/defaults.rs").write_text(
      'pub const PNPM_VERSION: &str = "12.99.0";\n',
      encoding="utf-8",
    )
    out_drift: Path = self.root / "out-drift"
    res_drift: subprocess.CompletedProcess[str] = self._run_workflow(
      [
        "--action",
        "build",
        "--username",
        "Tester",
        "--email",
        "tester@example.com",
        "--no-sign-build",
        "--output-dir",
        str(out_drift),
      ],
    )
    self.assertNotEqual(res_drift.returncode, 0)
    self.assertIn("Upstream pnpm version mismatch", res_drift.stderr)
    self.assertFalse((out_drift / "12.30.1-1/amd64").exists())


if __name__ == "__main__":
  unittest.main()
