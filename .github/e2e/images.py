#!/usr/bin/env python3
"""Reuse the disk images that earlier E2E runs built.

The images need more than the 10 GB that a repository may keep in the Actions
cache, so they are kept as artifacts, which have no such limit. The name of an
artifact ends in a hash of all that its image is built from.

Usage:
  images.py plan <image>... >> "$GITHUB_OUTPUT"   name each image's artifact, and list the
                                                  images that no earlier run built
  images.py fetch <directory> <image>...          download images into <directory>

Environment: GH_TOKEN, GITHUB_REPOSITORY, GITHUB_REPOSITORY_ID, GITHUB_RUN_ID,
DEFAULT_BRANCH, HEAD_REPOSITORY_ID and HEAD_BRANCH (of the commit under test);
for plan: IMAGE_KEY (a key for what all images share), RECIPES (the checkout of
the image recipes) and PUBLISHED (the registry references of the images to pull
instead of build, a JSON object); for fetch: NAMES, the "names" output of plan.
"""

import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote


def usable(artifacts, env, now, margin):
    """The newest artifact that this run may use and that outlives margin, or None.

    A run reads what the default branch, its own branch, or itself built: the same
    rule as for the Actions cache, so that a fork cannot give an image to other runs.
    """
    scopes = {(env["GITHUB_REPOSITORY_ID"], env["DEFAULT_BRANCH"]), (env["HEAD_REPOSITORY_ID"], env["HEAD_BRANCH"])}

    def allowed(a):
        run = a.get("workflow_run") or {}
        return (str(run.get("head_repository_id")), run.get("head_branch")) in scopes \
            or str(run.get("id")) == env["GITHUB_RUN_ID"]

    found = [a for a in artifacts if not a["expired"] and allowed(a)
             and datetime.fromisoformat(a["expires_at"].replace("Z", "+00:00")) > now + margin]
    return max(found, key=lambda a: a["created_at"], default=None)


def find(name, margin):
    """The artifact called name that this run may use, or None."""
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts?per_page=100&name={quote(name)}"
    for attempt in range(4):
        r = subprocess.run(["gh", "api", path], capture_output=True, text=True, check=False)
        if r.returncode == 0:
            return usable(json.loads(r.stdout)["artifacts"], os.environ, datetime.now(timezone.utc), margin)
        print(f"::warning::cannot list the artifacts called {name}: {r.stderr.strip()}", file=sys.stderr)
        time.sleep(5 * attempt)
    return None


def published(ref):
    """The digest of ref (registry/repository:tag) in hex, or None when it cannot be read."""
    registry, _, rest = ref.partition("/")
    repository, _, tag = rest.rpartition(":")
    try:
        with urllib.request.urlopen(f"https://{registry}/token?scope=repository:{repository}:pull", timeout=30) as r:
            token = json.load(r)["token"]
        request = urllib.request.Request(f"https://{registry}/v2/{repository}/manifests/{tag}", method="HEAD", headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.oci.image.manifest.v1+json, application/vnd.oci.image.index.v1+json"})
        with urllib.request.urlopen(request, timeout=30) as r:
            return r.headers["Docker-Content-Digest"].removeprefix("sha256:")
    except (OSError, KeyError, ValueError, AttributeError) as e:
        print(f"::notice::cannot read {ref}: {e}", file=sys.stderr)
        return None


def recipe(image):
    """A hash of what image is built from in the images repository."""
    repo = Path(os.environ["RECIPES"])
    # Its script lists the inputs of one recipe, so that a change to a recipe
    # does not rebuild the images of the others.
    command = [sys.executable, ".github/scripts/changed_recipes.py", "--inputs", image]
    if not (repo / command[1]).exists():
        command = ["git", "rev-parse", "HEAD"]
    r = subprocess.run(command, cwd=repo, stdout=subprocess.PIPE, check=False)
    # No recipe: ot-sim, when its registry cannot be read. Its Image job then fails,
    # and the topologies that do not use it still run.
    return hashlib.sha256(r.stdout).hexdigest()[:16] if r.returncode == 0 else "none"


def plan(images):
    """Print the artifact name of each image, and the images to pull or build."""
    refs = json.loads(os.environ["PUBLISHED"])
    names = {}
    for i in images:
        # The Image job pulls an image whose name ends in a digest, and builds the others.
        digest = published(refs[i]) if i in refs else None
        names[i] = f"topo-image-{i}-{digest or os.environ['IMAGE_KEY'] + '-' + recipe(i)}"
    build = [i for i in images if not find(names[i], timedelta(days=1))]
    print("names=" + json.dumps(names))
    print("build=" + json.dumps(build))
    print(f"images from earlier runs: {' '.join(i for i in images if i not in build) or 'none'}", file=sys.stderr)


def download(image, name, directory):
    """Download one image, and check it against the digest that GitHub recorded."""
    artifact = find(name, timedelta())
    if not artifact:
        # The topology's results then show which image it lacks.
        print(f"::warning::there is no image {image}: its Image job failed")
        return
    start = time.monotonic()
    archive = directory / f"{image}.zip"
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{artifact['id']}/zip"
    # Gives up on a transfer that stalls. The token goes to stdin, not to the
    # command line, and curl does not send it on to the storage host.
    curl = ["curl", "--fail", "--location", "--silent", "--show-error", "--connect-timeout", "20",
            "--speed-limit", "1000000", "--speed-time", "20", "--header", "@-", "--output", archive, url]
    for attempt in range(5):
        time.sleep(5 * attempt)
        r = subprocess.run(curl, input=f"Authorization: Bearer {os.environ['GH_TOKEN']}\n",
                           stderr=subprocess.PIPE, text=True, check=False)
        digest = None
        if r.returncode == 0:
            with archive.open("rb") as f:
                digest = "sha256:" + hashlib.file_digest(f, "sha256").hexdigest()
            if digest == artifact["digest"]:
                break
        print(f"::warning::cannot download {name}: {r.stderr.strip() or f'its digest is {digest}'}", flush=True)
    else:
        raise SystemExit(f"::error::cannot download the image {image}")
    with zipfile.ZipFile(archive) as z:
        z.extractall(directory)
    archive.unlink()
    run = str(artifact["workflow_run"]["id"])
    origin = "this run" if run == os.environ["GITHUB_RUN_ID"] else f"run {run}"
    size = artifact["size_in_bytes"] / 1e9
    print(f"{image}: {size:.1f} GB from {origin} in {time.monotonic() - start:.0f} s", flush=True)


def fetch(directory, images):
    """Download images into directory, four at a time."""
    names = json.loads(os.environ["NAMES"])
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(4) as pool:
        for job in [pool.submit(download, i, names[i], directory) for i in images]:
            job.result()


def main():
    command, *args = sys.argv[1:]
    if command == "plan":
        plan(args)
    elif command == "fetch":
        fetch(args[0], args[1:])
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
