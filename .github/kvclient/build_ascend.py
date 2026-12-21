"""Build the ARM64 Ascend FAKE candidate and write its download manifest."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile


def check_registration(archive):
    # Validate the shipped shared object, even if a packaging backend ignores the CMake setting.
    native = archive.read("ucm/store/asu/libkv_transport.so")
    if (native[:4] != b"\x7fELF" or b"\0aclrtHostRegister\0" not in native
            or b"\0aclrtHostRegisterV2\0" in native):
        raise ValueError("Expected the Ascend host mapping path built with ASCEND_SUPPORTS_REGISTER_PIN=OFF")
    print("VERIFIED libkv_transport.so uses aclrtHostRegister", flush=True)


def main(version, source):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}rc[0-9]+", version) or not re.fullmatch(r"[0-9a-f]{40}", source):
        raise ValueError("Expected a candidate version and source commit")
    project = Path("pyproject.toml")
    original = project.read_text(encoding="utf-8")
    updated, count = re.subn(r'^name = "uc-manager"$', 'name = "uc-manager-kvclient-fake"', original, flags=re.M)
    if count != 1:
        raise ValueError("Expected a single UCM distribution name")
    project.write_text(updated, encoding="utf-8")
    version_file = Path("version.ini")
    original = version_file.read_text(encoding="utf-8")
    updated, count = re.subn(r"^UCM_VERSION=.+$", "UCM_VERSION=" + version, original, flags=re.M)
    if count != 1:
        raise ValueError("Expected a single UCM version field")
    version_file.write_text(updated, encoding="utf-8")
    out = Path("/out")
    out.mkdir()
    # setup.py does not consume CMAKE_ARGS. Use CMake's initial toolchain file in a fresh build.
    # Only this isolated candidate build changes the cache option. Leave the upstream sources intact.
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "a5.cmake"
        config.write_text('set(ASCEND_SUPPORTS_REGISTER_PIN OFF CACHE BOOL "Use host mapping" FORCE)\n',
                          encoding="utf-8")
        env = dict(os.environ, CMAKE_TOOLCHAIN_FILE=str(config))
        subprocess.run([sys.executable, "-m", "build", "--no-isolation", "--wheel", "--outdir", str(out)],
                       env=env, check=True)
    wheel, = out.glob("*.whl")
    expected = f"uc_manager_kvclient_fake-{version}-cp312-cp312-linux_aarch64.whl"
    if wheel.name != expected:
        raise ValueError(f"Expected {expected}, got {wheel.name}")
    with ZipFile(wheel) as archive:
        check_registration(archive)
        found = {name.rsplit("/", 1)[-1] for name in archive.namelist()}
    missing = {"libasustore.so", "libkv_client.so", "libkv_transport.so"} - found
    if missing:
        raise ValueError(f"Missing native libraries: {sorted(missing)}")
    with wheel.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest = {
        "distribution": "uc-manager-kvclient-fake", "version": version,
        "runtime": "ascend", "backend": "FAKE", "platform": "linux_aarch64",
        "source_sha": source, "filename": wheel.name, "sha256": checksum,
    }
    (out / "wheel-result.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (out / "SHA256SUMS").write_text(f"{checksum}  {wheel.name}\n", encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
