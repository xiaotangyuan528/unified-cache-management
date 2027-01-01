"""Expand one immutable plan for PR/preview or the entire Nightly matrix."""

# Resolved per-architecture image manifests, not multi-arch index digests.
# CANN 9.1.0: 910b, a3, 950. CUDA 13.0 / 13.2: PyTorch manylinux builders.
IMAGES = {
    "A2-amd64": "quay.io/ascend/manylinux@sha256:befb7e3fb067a33464a31e3530b96b1d2506ca86473087dc16cbdf8a625838e3",
    "A2-arm64": "quay.io/ascend/manylinux@sha256:7f4a0c0454393a99b696b7b941ae855a97928a470a659b4c0159c25bc54aa00f",
    "A3-amd64": "quay.io/ascend/manylinux@sha256:5e8a6964f9837623819a3281402e560e97c3cdfedccf2b6a057810594ecf69f0",
    "A3-arm64": "quay.io/ascend/manylinux@sha256:8b4050926485e839c0fef066eed9427c10d1f9f8949ad4e123dae82e87d1eb7e",
    "A5-amd64": "quay.io/ascend/manylinux@sha256:94bb17bbc2fdb0ded2afb7e630b4d52c14fcc37837840dffd6e2c6af6b2aaa1b",
    "A5-arm64": "quay.io/ascend/manylinux@sha256:e4029506e186514386ee7adaf712375f5e50aea5118e2ef069fb7c6df86ba939",
    "CU130-amd64": "docker.io/pytorch/manylinux2_28-builder@sha256:92cb3dc6bbf624de4826c766032a7d27a3d9674e586d82707f50b819a9ac807a",
    "CU130-arm64": "docker.io/pytorch/manylinuxaarch64-builder@sha256:e01580715e19b8ec20306b587ae51adbdf5ba4f40959c33781f22acd395ccdbe",
    "CU132-amd64": "docker.io/pytorch/manylinux2_28-builder@sha256:c18fb77b57791331cd99277e3b27c87612f36be42ae103f9151f164d8060693d",
    "CU132-arm64": "docker.io/pytorch/manylinuxaarch64-builder@sha256:9ebac240b337650878067123933873887d03d6593ce7c3ab286c0135507e6142",
}


def expand(policy, base, selected, selector):
    group = base["build_type"]
    layouts = policy["targets"](base["version"])
    if len(layouts) != 10 or (group == "nightly" and selected != "all"):
        raise ValueError("Nightly requires all ten targets")
    jobs = []
    for key, layout in layouts.items():
        chip, arch = layout["chip"], layout["architecture"]
        if selected != "all" and (chip != selected or arch != "arm64"):
            continue
        image = IMAGES[f"{chip}-{arch}"]
        digest = image.split("@")[1]
        spec = dict(base, **layout, builder_digest=digest, runtime_digest=digest)
        del spec["filename"]
        if selector is not None:
            spec["selector"] = selector
        if layout["runtime"] == "cuda":
            spec["cuda"] = {"CU130": "13.0", "CU132": "13.2"}[chip]
        else:
            spec.update(
                cann="9.1.0", ucm_register_pin=True, kv_client_register_pin=chip == "A3"
            )
        label = "pr-{pr_number}-{pr_mode}".format(**spec) if group == "pr" else group
        name = f"kvclient-{label}-{base['source_sha'][:12]}-{key}-{base['run_id']}"
        jobs.append(
            dict(
                target=key,
                spec=spec,
                name=name,
                image=image,
                runner="ubuntu-24.04-arm" if arch == "arm64" else "ubuntu-24.04",
            )
        )
    if not jobs or len(jobs) != (10 if selected == "all" else 1):
        raise ValueError("Invalid build selection")
    return dict(include=jobs)
