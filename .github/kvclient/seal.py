"""Verify and bind all three files to the original plan before upload."""

import hashlib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kv_contract as contract  # noqa: E402

out = Path("out")
manifest = out / "wheel-result.json"
spec = json.loads(os.environ["SPEC"])
wheel = out / contract.wheel_filename(spec["version"])
sums = out / "SHA256SUMS"
if set(out.iterdir()) != {wheel, sums, manifest} or any(
    p.is_symlink() or not p.is_file() or p.stat().st_nlink != 1 for p in out.iterdir()
):
    raise SystemExit("Unexpected output files")
contract.delivery_limits(wheel.name, {p.name: p.stat().st_size for p in out.iterdir()})
row = contract.checked_json(manifest.read_bytes())
if spec["build_type"] == "nightly":
    contract.check_spec(
        spec,
        "seal",
        original=contract.checked_json(os.environ["INITIAL_PLAN"]),
        attempt=int(os.environ["BUILT_ATTEMPT"]),
        issued=int(os.environ["SLOT"]),
    )
else:
    contract.check_spec(spec, "seal")
(ucm,) = re.findall(r"^UCM_VERSION=(\S+)$", Path("sdk/version.ini").read_text(), re.M)
digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
contract.check_product(row, spec, digest, ucm)
if sums.read_bytes() != f"{digest}  {wheel.name}\n".encode():
    raise SystemExit("Unexpected checksum file")
contract.check_layout(wheel, spec)
print(manifest.read_text())
h = hashlib.sha256(manifest.read_bytes()).hexdigest()
print("MANIFEST_SHA256", h)
with open(os.environ["GITHUB_OUTPUT"], "a") as out_file:
    print("manifest=" + h, file=out_file)
