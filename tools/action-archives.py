#!/usr/bin/env python3
"""Keep the actions that each repository's workflows use, ready for new guests.

GitHub's runner downloads every action again for each job, unless it finds the
exact commit in its archive folder. This service fills a folder on the Mac, and
a Linux guest copies its own repository's part before it registers. Nothing in
a guest can write here.
"""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tarfile
import threading

FOLDER = Path.home() / "Library/Caches/dev.runski/linux/actions"
# A repository, a folder in it and a version. Local actions have no version and
# container actions no repository.
USES = re.compile(r"^[ \t]*(?:-[ \t]+)?uses:[ \t]*[\"']?([\w.-]+/[\w.-]+)((?:/[\w.-]+)*)@([\w./-]+)", re.M | re.A)
FILES = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    workflows: object(expression: "HEAD:.github/workflows") { ...files }
    actions: object(expression: "HEAD:.github/actions") { ... on Tree { entries { object { ...files } } } }
  }
}
fragment files on Tree { entries { object { ... on Blob { text } } } }"""
TROUBLE = (OSError, ValueError, KeyError, TypeError, EOFError, tarfile.TarError, subprocess.SubprocessError)
LARGEST = 50 << 20
MOST = 200
PAUSE = 1200


def graphql(query, **values):
    """Ask GitHub once. Whatever does not exist is null in the answer."""
    fields = [part for key, value in values.items() for part in ("--raw-field", f"{key}={value}")]
    done = subprocess.run(["gh", "api", "--hostname", "github.com", "graphql", "--raw-field", "query=" + query, *fields],
                          timeout=60, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return json.loads(done.stdout)["data"]


def named(text):
    return {match.groups() for match in USES.finditer(text) if not match[2].startswith("/.github/workflows/")}


def used(repo):
    """What the default branch names in its workflows and its own actions."""
    owner, name = repo.split("/")
    data = graphql(FILES, owner=owner, name=name)["repository"]
    folders = [data["workflows"], *(entry["object"] for entry in (data["actions"] or {}).get("entries", []))]
    files = [entry["object"] for folder in folders if folder for entry in folder.get("entries", [])]
    return set().union(*(named(file.get("text") or "") for file in files if file))


def commits(actions):
    """Find the commit of every version in one request, as GitHub does for a job."""
    versions = sorted({(repo, version) for repo, _, version in actions})
    parts = ['r%d: repository(owner: "%s", name: "%s") { object(expression: "%s^{commit}") { oid } }'
             % (number, *repo.split("/"), version) for number, (repo, version) in enumerate(versions)]
    rows = graphql("{ " + " ".join(parts) + " }") if parts else {}
    return {version: row["object"]["oid"] for number, version in enumerate(versions)
            if (row := rows.get(f"r{number}")) and row["object"]}


def inside(path, place):
    """What a composite action in this archive uses itself."""
    found = set()
    with tarfile.open(path) as archive:
        for member in archive:  # Reading to the end also proves that the file is complete.
            if member.isfile() and re.fullmatch(r"[^/]+" + re.escape(place) + r"/action\.ya?ml", member.name):
                found |= named(archive.extractfile(member).read().decode())
    return found


def fetch(repo, sha, path):
    subprocess.run(["/usr/bin/curl", "--proto", "=https", "--max-time", "120", "--max-filesize", str(LARGEST), "-fsS",
                    f"https://codeload.github.com/{repo}/tar.gz/{sha}", "-o", str(path)],
                   check=True, timeout=150, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def collect(folder, repo):
    """Store everything that one repository uses, and list it for its guests."""
    waiting, seen, kept = used(repo), set(), set()
    while waiting and len(seen) < MOST:
        seen |= waiting
        found, shas = set(), commits(waiting)
        for name, place, version in sorted(waiting):
            if not (sha := shas.get((name, version))):
                continue
            # The runner looks for exactly this name.
            path = folder / name.replace("/", "_") / f"{sha}.tar.gz"
            try:
                if not path.exists():
                    path.parent.mkdir(exist_ok=True)
                    fetch(name, sha, part := path.with_suffix(".part"))
                    inside(part, place)
                    part.rename(path)
                found |= inside(path, place)
                kept.add(str(path.relative_to(folder)))
            except TROUBLE:  # A private or very large one. The job downloads it, as always.
                print(f"{repo}: jobs download {name}@{version} themselves", file=sys.stderr)
        waiting = found - seen
    part = folder / "list.part"
    part.write_text("".join(name + "\n" for name in sorted(kept)))
    part.rename(folder / (repo.replace("/", ".") + ".list"))
    return kept


def update(folder, repos):
    folder.mkdir(parents=True, exist_ok=True)
    kept, complete = {repo.replace("/", ".") + ".list" for repo in repos}, True
    for repo in repos:
        try:
            kept |= collect(folder, repo)
        except TROUBLE:
            complete = False
            print(f"{repo}: its workflows cannot be read now", file=sys.stderr)
    if complete:
        for path in [*folder.glob("*/*"), *folder.glob("*.*")]:
            if str(path.relative_to(folder)) not in kept:
                path.unlink()
    return complete


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repositories", nargs="+", help="Repositories as owner/name")
    parser.add_argument("--serve", action="store_true", help="Repeat this every 20 minutes")
    args = parser.parse_args()
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo) for repo in args.repositories):
        parser.error("name each repository as owner/name")
    os.umask(0o077)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())
    while True:
        complete = update(FOLDER, args.repositories)
        if not args.serve or stop.wait(PAUSE):
            return 0 if complete or args.serve else 1


if __name__ == "__main__":
    sys.exit(main())
