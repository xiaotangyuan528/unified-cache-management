"""Build and verify an independent KV Client FAKE candidate Wheel."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from packaging.version import Version

PLATFORM = "manylinux_2_28_aarch64"
DISTRIBUTION = "uc-manager-kvclient-fake"


def replace_setting(path, pattern, replacement):
    content = path.read_text(encoding="utf-8")
    updated, count = re.subn(pattern, replacement, content, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"Expected one matching setting in {path}")
    path.write_text(updated, encoding="utf-8")


def run(*args, output=None):
    subprocess.run([sys.executable, *args], check=True, stdout=output)


def build(version, source_sha):
    parsed = Version(version)
    if str(parsed) != version or parsed.pre is None or parsed.pre[0] != "rc":
        raise ValueError("Use a canonical candidate version, such as 0.1.0rc2")
    project = Path("pyproject.toml")
    config = Path("version.ini")
    base, = re.findall(r"^UCM_VERSION=(.+)$", config.read_text(encoding="utf-8"), re.MULTILINE)
    replace_setting(project, r'^name = "uc-manager"$', f'name = "{DISTRIBUTION}"')
    replace_setting(config, r"^UCM_VERSION=.+$", f"UCM_VERSION={version}")

    out = Path("/out")
    out.mkdir(exist_ok=False)
    with TemporaryDirectory() as scratch:
        run("-m", "build", "--no-isolation", "--wheel", "--outdir", scratch)
        raw, = Path(scratch).glob("*.whl")
        run("-m", "auditwheel", "repair", "--only-plat", "--plat", PLATFORM, "-w", str(out), str(raw))
    wheel, = out.glob("*.whl")
    if not wheel.name.startswith(f"uc_manager_kvclient_fake-{version}-cp312-cp312-"):
        raise ValueError(f"Unexpected candidate filename: {wheel.name}")
    if not wheel.name.endswith(f"-{PLATFORM}.whl"):
        raise ValueError(f"Incorrect platform tag in {wheel.name}")
    with (out / "auditwheel-show.txt").open("w", encoding="utf-8") as report:
        run("-m", "auditwheel", "show", str(wheel), output=report)

    with ZipFile(wheel) as package:
        members = [PurePosixPath(item) for item in package.namelist()]
    missing = {"libkv_client.so", "libkv_transport.so"} - {item.name for item in members}
    if missing:
        raise ValueError(f"Missing KV Client libraries: {sorted(missing)}")
    if any(item.parts[0].endswith(".libs") for item in members):
        raise ValueError("Unexpected external library bundled by auditwheel")
    checksum = hashlib.sha256(wheel.read_bytes()).hexdigest()
    (out / "SHA256SUMS").write_text(f"{checksum}  {wheel.name}\n", encoding="utf-8")
    result = {
        "distribution": DISTRIBUTION,
        "version": version,
        "ucm_base_version": base,
        "backend": "FAKE",
        "platform": PLATFORM,
        "source_sha": source_sha,
        "filename": wheel.name,
        "sha256": checksum,
    }
    (out / "wheel-result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    build(sys.argv[1], sys.argv[2])
