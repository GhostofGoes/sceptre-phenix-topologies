#!/usr/bin/env python3
"""Pick the topologies, the images and the cluster job of an E2E run, as job outputs.

Usage: plan.py [<changed-files>] >> "$GITHUB_OUTPUT"

<changed-files> lists the files a pull request changes, one path a line. The
run then has only what they can affect:

  - a topology when a file it uses changes: one in the directory of a config
    that topologies.json names for it, one it injects, or an app it installs
  - every topology when the topology harness changes
  - the cluster job when its harness changes

Without it, the run has every topology, or those that WANT names, and the
cluster job when CLUSTER is true.
"""

import json
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = ".github/workflows/e2e.yml"
CLUSTER_HARNESS = (WORKFLOW, ".github/e2e/plan.py", ".github/e2e/run_cluster.py", ".github/e2e/cluster")
TOPOLOGY_HARNESS = (WORKFLOW, ".github/e2e/plan.py", ".github/e2e/run_topology.py", ".github/e2e/topologies.json",
                    ".github/e2e/patches")
JOB_KEYS = ("images", "apps", "lfs", "stage", "extra_apps")


def under(path, roots):
    """Whether path is one of roots or in one of them."""
    return any(path == r or path.startswith(f"{r}/") for r in roots)


def sources(cfg, repo=REPO):
    """The files and directories of this repository that the topology cfg uses."""
    configs = [cfg["topology"], *([cfg["scenario"]] if cfg.get("scenario") else []), *(cfg.get("extra") or [])]
    roots = {str(Path(c).parent) for c in configs}
    # The runner sees this repository as /phenix/topologies.
    for c in configs:
        roots |= {m.rstrip("/.") for m in re.findall(r"/phenix/topologies/([\w./-]+)", (repo / c).read_text())}
    roots |= {src for src, _ in cfg.get("stage") or []}
    roots |= set(cfg.get("extra_apps") or [])
    if cfg.get("lfs"):
        roots.add(re.sub(r"/?\*.*", "", cfg["lfs"]))
    return roots


def plan(cfgs, want=(), cluster=True, changed=None, repo=REPO):
    """Return the names of the topologies to run, and whether the cluster job runs."""
    unknown = [n for n in want if n not in cfgs]
    if unknown:
        raise SystemExit(f"unknown topologies: {unknown}")
    if changed is None:
        return list(want or cfgs), cluster
    changed = [f for f in changed if not f.endswith(".md")]
    every = any(under(f, TOPOLOGY_HARNESS) for f in changed)
    names = [n for n, cfg in cfgs.items() if every or any(under(f, sources(cfg, repo)) for f in changed)]
    return names, any(under(f, CLUSTER_HARNESS) for f in changed)


def main():
    cfgs = json.loads((REPO / ".github/e2e/topologies.json").read_text())
    changed = Path(sys.argv[1]).read_text().splitlines() if len(sys.argv) > 1 else None
    names, cluster = plan(cfgs, os.environ.get("WANT", "").split(), os.environ.get("CLUSTER") == "true", changed)
    # The cluster job's guests boot the e2e image.
    images = {i for n in names for i in cfgs[n].get("images") or []} | ({"e2e"} if cluster else set())
    print("topologies=" + json.dumps([{"name": n, **{k: cfgs[n].get(k) for k in JOB_KEYS}} for n in names]))
    print("images=" + json.dumps(sorted(images)))
    print("cluster=" + json.dumps(cluster))
    print(f"topologies: {' '.join(names) or 'none'}; cluster: {cluster}", file=sys.stderr)


if __name__ == "__main__":
    main()
