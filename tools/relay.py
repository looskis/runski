#!/usr/bin/env python3
"""Relay one opaque bundle between ephemeral Linux jobs using their Macs' bridge0 network."""
import argparse
from contextlib import ExitStack
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import select
import shlex
import subprocess
import time

TOOLS = Path(__file__).resolve().parent
fleet = runpy.run_path(str(TOOLS / "fleet.py"))
require = fleet["require"]


def log(event, **data):
    print(json.dumps(dict(event=event, **data)), flush=True)


class Host:
    def __init__(self, alias, config, stack):
        self.alias = alias
        program = (TOOLS / "relay-host.py").read_text()
        self.proc = subprocess.Popen(["ssh", "-T", "-F", str(config), "-oBatchMode=yes",
                                     "-oStrictHostKeyChecking=yes", "-oForwardAgent=no",
                                     "-oClearAllForwardings=yes", "-oConnectTimeout=10",
                                     "-oServerAliveInterval=10", "-oServerAliveCountMax=3",
                                     alias, "/usr/bin/python3 -IBu -c " + shlex.quote(program)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        stack.callback(self.close)

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        self.proc.stdout.close()

    def send(self, op, **data):
        self.proc.stdin.write((json.dumps(dict(op=op, **data)) + "\n").encode())

    def read(self, timeout=100):
        require(select.select([self.proc.stdout], [], [], timeout)[0], self.alias + " timed out")
        line = self.proc.stdout.readline(32768)
        require(line.endswith(b"\n"), self.alias + " relay closed unexpectedly")
        return json.loads(line)


def transfer(source, peers, size, sha256, phase=None):
    start = time.monotonic()
    for peer in peers:
        peer.send("listen", source=source.ip, expected=dict(size=size, sha256=sha256))
    targets = [peer.read(15) for peer in peers]
    require([p["ip"] for p in targets] == [p.ip for p in peers], "incorrect target addresses")
    source.send("push", peers=targets)
    elapsed = source.read()["seconds"]
    for peer in peers:
        peer.read()
    log("replicated", phase=phase, destinations=[p.alias for p in peers], bytes_each=size, send_seconds=elapsed,
        total_seconds=round(time.monotonic() - start, 3))


def api(args, repo, suffix=""):
    endpoint = f"repos/{repo}/actions/runs/{args.run_id}{suffix}"
    for attempt in range(3):
        try:
            return json.loads(subprocess.check_output(["gh", "api", endpoint], timeout=15))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 2:
                raise
            time.sleep(2)


def validate_run(info, args, repo):
    require(info["repository"]["full_name"] == repo == info["head_repository"]["full_name"]
            and info["event"] == "workflow_dispatch" and info["head_branch"] == args.branch
            and info["path"] == args.workflow and info["head_sha"] == args.sha
            and str(info["id"]) == args.run_id and info["run_attempt"] == 1
            and info["status"] in ("queued", "in_progress"), "unexpected workflow run")


def assigned(job, pool, repo, hosts, root):
    name = job.get("runner_name") or ""
    require(re.fullmatch(re.escape(pool) + r"\.[0-9a-f]{20}", name)
            and {"self-hosted", "Linux", "ARM64", pool} <= set(job["labels"])
            and job["status"] == "in_progress", "unexpected job or runner")
    path = root / (name + ".active")
    fleet["private_file"](path)
    matches = [h for h in hosts if path.read_text() == f"{repo} {h}\n"]
    require(len(matches) == 1, "wrong fleet lease")
    return matches[0], name


def wait_assignments(args, repo, pool, hosts):
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        rows = api(args, repo, "/attempts/1/jobs?per_page=100")
        require(rows["total_count"] <= 100, "too many jobs")
        jobs = [j for j in rows["jobs"] if pool in j["labels"]]
        require(len(jobs) <= len(hosts) and all(j["status"] != "completed" for j in jobs),
                "unexpected job count or finished job")
        if len(jobs) == len(hosts) and all(j["status"] == "in_progress" and j["runner_name"] for j in jobs):
            mapping = dict(assigned(j, pool, repo, hosts, Path.home() / ".runski-fleet") for j in jobs)
            require(mapping.keys() == hosts.keys(), "expected one live guest per host")
            validate_run(api(args, repo), args, repo)
            return mapping
        if not jobs:
            validate_run(api(args, repo), args, repo)
        time.sleep(3)
    raise TimeoutError("missing job assignments for " + pool)


def relay(args, cfg, hosts, source, others):
    repo = cfg["repository"]
    require(re.fullmatch("[1-9][0-9]{0,19}", args.run_id or "") and args.branch and args.workflow
            and re.fullmatch("[0-9a-f]{40}", args.sha or "")
            and re.fullmatch("[a-z0-9][a-z0-9-]{0,23}", args.producer_pool or "")
            and args.producer_pool != cfg["pool"], "provide a pinned run and separate producer pool")
    validate_run(api(args, repo), args, repo)
    producer = wait_assignments(args, repo, args.producer_pool, {source.alias: source})[source.alias]
    log("producer", phase=args.phase, host=source.alias, runner=producer)
    source.send("export", name=producer, run=args.run_id, phase=args.phase)
    result = source.read(timeout=2700)
    log("exported", phase=args.phase, **result)
    transfer(source, others, result["size"], result["sha256"], args.phase)
    source.send("ack", name=producer, run=args.run_id, phase=args.phase, digest=result["sha256"])
    log("acknowledged", phase=args.phase, **source.read())
    consumers = wait_assignments(args, repo, cfg["pool"], hosts)
    for alias, name in consumers.items():
        hosts[alias].send("import", name=name, run=args.run_id, phase=args.phase)
    for alias in consumers:
        log("imported", phase=args.phase, host=alias, runner=consumers[alias], **hosts[alias].read())


def endpoints(cfg, source, phase):
    """A staged build can send its first archive to a separate test pool."""
    consumers = fleet["discovery_hosts"](cfg)
    require(re.fullmatch(fleet["ALIAS"], source) and source.lower() != "localhost",
            "expected a remote producer alias")
    require(source in consumers or phase in ("early", "middle", "remaining"),
            "include the producer in the consumer fleet for an unstaged relay")
    aliases = list(dict.fromkeys([source, *consumers]))
    require(2 <= len(aliases) <= 9 and len({x.lower() for x in aliases}) == len(aliases)
            and cfg["platform"] == "linux" and all(n == 1 for n in consumers.values())
            and all(x.lower() != "localhost" for x in aliases), "expected one Linux slot per Mac")
    return aliases, list(consumers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("consumers", type=Path, help="consumer fleet JSON")
    parser.add_argument("--source", required=True, help="producer SSH alias")
    parser.add_argument("--ssh-config", required=True, type=Path)
    parser.add_argument("--probe", type=int, metavar="MiB")
    parser.add_argument("--phase", choices=("early", "middle", "remaining"),
                        help="scope the guest files to a stage, allowing a separate producer")
    parser.add_argument("--run-id")
    parser.add_argument("--branch")
    parser.add_argument("--sha")
    parser.add_argument("--workflow")
    parser.add_argument("--producer-pool")
    args = parser.parse_args()
    os.umask(0o077)
    cfg = fleet["config"](json.loads(args.consumers.read_text()))
    aliases, consumers = endpoints(cfg, args.source, args.phase)
    with ExitStack() as stack:
        hosts = {h: Host(h, args.ssh_config, stack) for h in aliases}
        source = hosts[args.source]
        others = [h for h in hosts.values() if h != source]
        for host in hosts.values():
            host.ip = host.read(20)["ip"]
            require(ipaddress.IPv4Address(host.ip).is_link_local, "expected a link-local address")
        require(len(set(h.ip for h in hosts.values())) == len(hosts), "repeated bridge address")
        if args.probe is not None:
            require(not args.run_id and 1 <= args.probe <= 1024, "expected a 1..1024 MiB probe only")
            source.send("probe", mib=args.probe)
            result = source.read()
            transfer(source, others, result["size"], result["sha256"], args.phase)
        else:
            relay(args, cfg, {h: hosts[h] for h in consumers}, source, others)


if __name__ == "__main__":
    main()
