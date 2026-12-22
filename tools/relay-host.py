"""Single-run macOS helper sent over SSH by relay.py. Only the guest interprets the bundle."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time

LIMIT = 2 * 1024**3
CHUNK = 256 * 1024


def check(ok):
    if not ok:
        raise ValueError("invalid relay state")


def reply(**data):
    print(json.dumps(data), flush=True)


def bridge():
    output = subprocess.check_output(["/sbin/ifconfig", "bridge0"], text=True)
    addresses = [ip for ip in re.findall(r"\binet ([0-9.]+)", output)
                 if ipaddress.IPv4Address(ip).is_link_local]
    check(len(addresses) == 1 and "status: active" in output)
    return addresses[0]


def check_route(peer):
    check(ipaddress.IPv4Address(peer).is_link_local)
    route = subprocess.check_output(["/sbin/route", "-n", "get", peer], text=True)
    check(re.search(r"interface:\s+bridge0\s", route))


def store(path, read, size=None):
    digest, total = hashlib.sha256(), 0
    with path.open("xb") as f:
        while size is None or total < size:
            data = read(CHUNK if size is None else min(CHUNK, size - total))
            if not data:
                break
            total += len(data)
            check(total <= LIMIT)
            f.write(data)
            digest.update(data)
    check(total > 0 and (size is None or total == size))
    return dict(size=total, sha256=digest.hexdigest())


def listen(path, ip, source, expected):
    check_route(source)
    check(0 < expected["size"] <= LIMIT)
    token = secrets.token_bytes(32)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.minimum_version = ssl.TLSVersion.TLSv1_2
    # One ephemeral server identity per destination. The controller distributes
    # its public certificate and a single-use client token on authenticated SSH.
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        key, cert = Path(tmp) / "key", Path(tmp) / "cert"
        subprocess.run(["/usr/bin/openssl", "req", "-newkey", "rsa:2048", "-x509", "-nodes",
                        "-days", "1", "-subj", "/CN=runski.invalid", "-keyout", key,
                        "-out", cert, "-config", "/dev/stdin"], check=True, stderr=subprocess.DEVNULL,
                       input=b"[req]\ndistinguished_name=dn\nx509_extensions=ext\n[dn]\n"
                             b"[ext]\nsubjectAltName=DNS:runski.invalid\nbasicConstraints=critical,CA:FALSE\n")
        server.load_cert_chain(cert, key)
        pem = cert.read_text()
    with socket.socket() as listener:
        listener.settimeout(30)
        listener.bind((ip, 0))
        listener.listen(1)
        reply(ip=ip, port=listener.getsockname()[1], cert=pem, token=token.hex())
        client, addr = listener.accept()
        with client:
            check(addr[0] == source)
            client.settimeout(30)
            with server.wrap_socket(client, server_side=True) as conn:
                with conn.makefile("rb") as stream:
                    check(hmac.compare_digest(stream.read(len(token)), token))
                    check(store(path, stream.read, expected["size"]) == expected)
                conn.sendall(b"OK")


def push(path, ip, peer):
    check_route(peer["ip"])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_verify_locations(cadata=peer["cert"])
    with socket.create_connection((peer["ip"], peer["port"]), timeout=30,
                                  source_address=(ip, 0)) as client:
        with tls.wrap_socket(client, server_hostname="runski.invalid") as conn:
            conn.sendall(bytes.fromhex(peer["token"]))
            with path.open("rb") as f:
                for block in iter(lambda: f.read(CHUNK), b""):
                    conn.sendall(block)
            with conn.makefile("rb") as stream:
                check(stream.read(2) == b"OK")


def find_lab(name, root=Path("/tmp")):
    check(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,23}\.[0-9a-f]{20}", name))
    matches = []
    for lab in root.glob("runski.????????"):
        try:
            meta = lab.lstat()
            if not (stat.S_ISDIR(meta.st_mode) and meta.st_uid == os.getuid()
                    and stat.S_IMODE(meta.st_mode) == 0o700):
                continue
            if re.fullmatch(re.escape(name) + r" [1-9][0-9]*\n", (lab / "guest").read_text()):
                matches.append(lab)
        except FileNotFoundError:
            continue
    check(len(matches) == 1)
    return matches[0]


def bundle_prefix(run, phase):
    check(re.fullmatch(r"[1-9][0-9]{0,19}", run))
    check(phase in (None, "early", "middle", "remaining"))
    return "/tmp/runski-" + run + "-1" + ("-" + phase if phase else "")


def guest(path, op, name, run, digest=None, phase=None):
    prefix = bundle_prefix(run, phase)
    lab = find_lab(name)
    env = dict(HOME=str(lab / "home"), LIMA_HOME=str(lab / "lima"), TMPDIR=str(lab / "tmp") + "/",
               XDG_CACHE_HOME=str(lab / "cache"), PATH="/usr/bin:/bin:/usr/sbin:/sbin")
    cmd = [lab / "tools/bin/limactl", "shell", "--workdir", "/tmp", "ci", "--",
           "sudo", "-n", "-u", "ciworker", "-H", "sh", "-ec"]
    # No guest logs on the control channel. Never expand a guest-supplied
    # path or extract an archive on the Mac.
    options = dict(env=env, stderr=subprocess.DEVNULL)
    if op == "export":
        cmd += ['until test -f "$1.out"; do sleep 1; done; exec head -c "$2" "$1.out"',
                "_", prefix, str(LIMIT + 1)]
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, **options) as p:
            try:
                first = p.stdout.read(CHUNK)
                started = time.monotonic()
                blocks = [first]
                result = store(path, lambda limit: blocks.pop() if blocks else p.stdout.read(limit))
                result["copy_seconds"] = round(time.monotonic() - started, 3)
                check(p.wait(timeout=10) == 0)
            finally:
                if p.poll() is None:
                    p.kill()
        return result
    options.update(stdout=subprocess.DEVNULL, check=True, timeout=90)
    if op == "ack":
        check(re.fullmatch("[a-f0-9]{64}", digest))
        cmd += ['umask 077; echo "$2" >"$1.tmp"; mv "$1.tmp" "$1.ack"', "_", prefix, digest]
        subprocess.run(cmd, stdin=subprocess.DEVNULL, **options)
    else:
        check(op == "import")
        cmd += ['umask 077; cat >"$1.tmp"; mv "$1.tmp" "$1.in"', "_", prefix]
        with path.open("rb") as f:
            subprocess.run(cmd, stdin=f, **options)
    return {}


def terminate(*_):
    raise TimeoutError("relay terminated")


def main():
    os.umask(0o077)
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGALRM):
        signal.signal(sig, terminate)
    signal.alarm(3600)
    ip = bridge()
    with tempfile.TemporaryDirectory(prefix="runski-relay-") as tmp:
        path = Path(tmp) / "bundle"
        reply(ip=ip)
        for line in sys.stdin:
            req = json.loads(line)
            op = req.pop("op")
            start = time.monotonic()
            result = {}
            if op == "probe":
                count = req["mib"]
                check(1 <= count <= 1024)
                block = os.urandom(1024**2)
                blocks = iter([block] * count)
                result = store(path, lambda _: next(blocks, b""))
            elif op == "listen":
                listen(path, ip, **req)
            elif op == "push":
                with ThreadPoolExecutor(8) as pool:
                    list(pool.map(lambda peer: push(path, ip, peer), req["peers"]))
            else:
                result = guest(path, op, **req)
            reply(seconds=round(time.monotonic() - start, 3), **result)


if __name__ == "__main__":
    main()
