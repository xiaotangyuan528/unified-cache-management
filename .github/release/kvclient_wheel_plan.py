"""Plan the standalone KV Client FAKE build using the shared UCM Wheel task."""

import json
import sys
import tomllib
from pathlib import Path

from packaging.version import Version


def main():
    version, builder, digest, output = sys.argv[1:]
    candidate = Version(version)
    if str(candidate) != version or candidate.pre is None or candidate.pre[0] != "rc":
        raise ValueError("Use a canonical release candidate version such as 0.1.0rc1")

    requirements = [
        line.strip()
        for line in Path("requirements-build.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
    platform = "manylinux_2_28_aarch64"
    task = {
        "id": "kvclient-fake-arm64",
        "backend": "simu",
        "cpu_arch": "arm64",
        "platform": "linux/arm64",
        "python_version": "3.12",
        "python_abi": "cp312",
        "target_platform_tag": platform,
        "wheel_version": version,
        "dist_name": "uc-manager-kvclient-fake",
        "build": {"platform_arg": "simu"},
        "builder": {
            "repository": builder,
            "digest": digest,
            "source_image": f"{builder}:latest",
            "source_image_digest": digest,
        },
        "host_libraries": [],
        "external_runtime_exclude_patterns": [],
        "build_requirements": requirements,
        "runtime_requirements": project["dependencies"],
        "repair": {
            "tool": "auditwheel",
            "version": next(pin.split("==", 1)[1] for pin in requirements if pin.startswith("auditwheel==")),
            "target_platform": platform,
            "excluded_patterns": [],
        },
    }
    Path(output).write_text(json.dumps({"version": version, "wheels": [task]}, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
