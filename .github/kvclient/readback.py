"""Verify each published URL anonymously. Failed retries must not pollute the next payload."""

import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kv_contract as contract  # noqa: E402


def verify(name, url, expected):
    contract.asset_url(url, os.environ["TAG"], name)
    limit = contract.asset_limit(name)
    # curl can truncate its own output file before a retry, but cannot rewind a pipe.
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "download"
        subprocess.check_output(
            [
                "curl",
                "-q",
                "-fsSL",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--max-time",
                "90",
                "--retry",
                "3",
                "--retry-all-errors",
                "--retry-max-time",
                "120",
                "--max-filesize",
                str(limit),
                "--output",
                str(output),
                url,
            ],
            env={"PATH": os.environ["PATH"]},
        )
        if (
            not 0 < output.stat().st_size <= limit
            or hashlib.sha256(output.read_bytes()).hexdigest() != expected
        ):
            raise SystemExit("Anonymous download differs: " + name)
    print("PUBLIC_READBACK_OK", name, expected)


def main():
    assets = contract.checked_json(os.environ["URLS"])
    if not (
        len(assets) == 3
        and {"wheel-result.json", "SHA256SUMS"} < assets.keys()
        and any(n.endswith(".whl") for n in assets)
    ):
        raise SystemExit("Missing public assets")
    for name, (url, expected) in assets.items():
        verify(name, url, expected)


if __name__ == "__main__":
    main()
