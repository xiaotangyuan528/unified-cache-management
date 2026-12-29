"""One reviewed runtime selector change, only inside the disposable build copy."""

import difflib
import hashlib
import json
import os
from pathlib import Path

SELECTOR = "kv_semantics/src/common/runtime/CMakeLists.txt"
ORIGINAL = "a409e287e659cda2a2f140e9cacdc24177e63d834ce0773f4f987b765062a47b"
UPDATED = "3e3f4c0be058d71df3c66c686c67beba731a6fabb20256284e1db2f63abb4dae"
BEFORE = 'elseif(RUNTIME_ENVIRONMENT STREQUAL "ascend")'
AFTER = """elseif(RUNTIME_ENVIRONMENT STREQUAL "ascend"
    OR RUNTIME_ENVIRONMENT STREQUAL "ascend-a3"
    OR RUNTIME_ENVIRONMENT STREQUAL "ascend-a5")"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def resolve(source):
    """Accept only reviewed file states. An upstream rewrite needs review."""
    before = digest(source)
    if before == ORIGINAL:
        updated = source.replace(BEFORE.encode(), AFTER.encode(), 1)
    elif before == UPDATED:
        updated = source
    else:
        raise ValueError(
            f"Review upstream {SELECTOR} before building (SHA256 {before})"
        )
    if digest(updated) != UPDATED:
        raise ValueError("Unexpected KV Client selector after patching")
    patch = "".join(
        difflib.unified_diff(
            source.decode().splitlines(True),
            updated.decode().splitlines(True),
            "a/" + SELECTOR,
            "b/" + SELECTOR,
        )
    ).encode()
    record = dict(
        file=SELECTOR,
        original_sha256=before,
        patched_sha256=UPDATED,
        patch_sha256=digest(patch) if patch else None,
    )
    return record, updated, patch


def prepare(root, audit, planned):
    path = root / SELECTOR
    if path.resolve() != path.absolute() or not path.is_file():
        raise ValueError("Expected one regular KV Client runtime selector")
    record, updated, patch = resolve(path.read_bytes())
    if record != planned:
        raise ValueError("Checkout differs from the planned KV Client selector")
    if patch:
        path.write_bytes(updated)
        (audit / "kv-runtime.patch").write_bytes(patch)
    (audit / "kv-runtime.json").write_text(json.dumps(record, indent=2) + "\n")
    print("KV_RUNTIME_SELECTOR", json.dumps(record))


if __name__ == "__main__":
    # /src is mounted read-only. Never apply a patch to the host's checkout.
    if Path.cwd() != Path("/tmp/kv-build") or not Path("/src").is_dir():
        raise SystemExit("Requires a disposable build container")
    prepare(Path.cwd(), Path("/audit"), json.loads(os.environ["SPEC"])["selector"])
