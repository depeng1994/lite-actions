"""Build the image of a plan on its nodes and start the containers that its cases run in.

A plan may name a Dockerfile of the tested source. Before the first case runs, every node of
the case builds that image, or pulls it from the image registry when a node has built it
before, and starts a container of it. The container is registered under the name that the
cases of the plan use as their docker environment, so the rest of the execution treats it as
any container that a node holds. It is removed once the cases have finished.
"""

import re
import shlex

from ci_core.transport import run as ssh_run

BUILD_TIMEOUT = 5400
# The host devices and files that a container of a case needs, the ones that the containers
# registered on the nodes hold. A path that a node does not have is left out. The tree under
# /mnt/share is mounted with its sub-mounts, which carry their own read-only flags.
DEVICES = (
    "/dev/davinci_manager",
    "/dev/hisi_hdc",
    "/dev/uburma",
    "/dev/ummu",
    "/dev/ubcore/ubcore",
)
READ_ONLY_MOUNTS = (
    "/usr/local/Ascend/driver",
    "/usr/local/dcmi",
    "/usr/local/bin/npu-smi",
    "/etc/ascend_install.info",
    "/etc/hccn.conf",
)
SHARED_TREE = "/mnt/share"
HOST_PATH = re.compile(r"/[A-Za-z0-9_./-]{0,200}\Z")
CONTAINER_ID = re.compile(r"[a-f0-9]{64}\Z")
MARKER = re.compile(r"IMAGE (PULLED|BUILT) (sha256:[a-f0-9]{64}) ([a-f0-9]{64})\Z")


def q(value: object) -> str:
    return shlex.quote(str(value))


def image_reference(image: dict, sha: str) -> str:
    """Name the image by the source that it is built from: one source, one image."""
    repository = image.get("reference") or "lite-actions-plan"
    return f"{repository}:{sha[:12]}"


def start(
    node: dict,
    image: dict,
    source: str,
    reference: str,
    *,
    devices: list,
    mounts: dict[str, str],
    extra_mounts: tuple = (),
    evidence=None,
) -> dict:
    """Build or pull the image on a node, start its container and return the binding.

    The container gets the cards of ``devices`` and the devices and files of DEVICES and
    READ_ONLY_MOUNTS that the node has, the directories of ``mounts`` with their modes, and
    the host paths of ``extra_mounts`` read-only.
    """
    host = node["ssh"]
    if not HOST_PATH.fullmatch(source) or any(
        type(card) is not int or not 0 <= card <= 1023 for card in devices
    ):
        raise ValueError("IMAGE_INPUT_INVALID")
    for path in extra_mounts:
        if not HOST_PATH.fullmatch(path):
            raise ValueError("IMAGE_INPUT_INVALID")
    volumes = []
    for path, mode in sorted(mounts.items()):
        if not HOST_PATH.fullmatch(path) or mode not in {"ro", "rw"}:
            raise ValueError("IMAGE_INPUT_INVALID")
        suffix = ",readonly" if mode == "ro" else ""
        volumes.append(f"--mount type=bind,src={q(path)},target={q(path)}{suffix}")
    dockerfile = f"{source}/{image['dockerfile']}"
    context = f"{source}/{image.get('context', '.')}"
    build_args = " ".join(
        f"--build-arg {q(key)}={q(value)}"
        for key, value in sorted((image.get("build_args") or {}).items())
    )
    push = (
        f"docker push -q {q(reference)} >/dev/null 2>&1 || echo IMAGE_PUSH_FAILED >&2"
        if image.get("reference")
        else "true"
    )
    optional = (*DEVICES, *READ_ONLY_MOUNTS, SHARED_TREE, *extra_mounts)
    script = f"""
set -euo pipefail
state=PULLED
if ! docker pull -q {q(reference)} >/dev/null 2>&1; then
    docker build --network=host {build_args} -f {q(dockerfile)} -t {q(reference)} {q(context)}
    state=BUILT
    {push}
fi
image_id=$(docker image inspect --format '{{{{.Id}}}}' {q(reference)})
options=""
for card in {" ".join(str(card) for card in devices)}; do
    if [ -e "/dev/davinci$card" ]; then options="$options --device /dev/davinci$card"; fi
done
for path in {" ".join(q(path) for path in optional)}; do
    if [ -c "$path" ]; then
        options="$options --device $path"
    elif [ -e "$path" ]; then
        if [ "$path" = {q(SHARED_TREE)} ]; then
            options="$options --mount type=bind,src=$path,target=$path,bind-propagation=rslave"
        else
            options="$options --mount type=bind,src=$path,target=$path,readonly"
        fi
    fi
done
container_id=$(docker create --network host --shm-size 512g \
    --security-opt no-new-privileges:true --label {q("lite-actions.plan_image=" + reference)} \
    --entrypoint sleep $options {" ".join(volumes)} {q(reference)} infinity)
docker start "$container_id" >/dev/null
printf 'IMAGE %s %s %s\\n' "$state" "$image_id" "$container_id"
"""
    result = ssh_run(host, script, timeout=BUILD_TIMEOUT, check=False)
    lines = result.stdout.strip().splitlines()
    found = MARKER.search(lines[-1]) if lines else None
    if result.returncode or not found:
        detail = [
            line[:160] for line in (result.stderr or result.stdout).splitlines()[-3:]
        ]
        raise RuntimeError(
            f"IMAGE_BUILD_FAILED host={node.get('host_id', host)} ref={reference} "
            f"exit={result.returncode} " + " | ".join(detail)
        )
    state, image_id, container_id = found[1], found[2], found[3]
    if evidence is not None:
        evidence.write(
            f"IMAGE_{state} host={node.get('host_id', host)} ref={reference} "
            f"image={image_id[:19]} container={container_id[:12]}\n"
        )
        evidence.flush()
    return {"container_id": container_id, "image_id": image_id, "image_ref": reference}


def stop(node: dict, binding: dict) -> None:
    """Remove the container of a plan image; the image stays for the next plan of its source."""
    container = binding["container_id"]
    if not CONTAINER_ID.fullmatch(container):
        raise ValueError("IMAGE_INPUT_INVALID")
    ssh_run(node["ssh"], "docker rm -f " + q(container) + " >/dev/null", timeout=120)
