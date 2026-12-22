#!/usr/bin/env python3
"""Stage local fleet and signed discovery LaunchAgents. Does not start services."""
import argparse
import json
import os
from pathlib import Path
import plistlib
import pwd
import runpy
import sys

HERE = Path(__file__).resolve().parent
fleet = runpy.run_path(str(HERE / "fleet.py"))


def definitions(configs, home, user, retire=False, recover=False, forecast=False, durations=None, prewarm_macos=None,
                shared_turns=None, capacity=True, archives=False):
    """Emit a local agent per pool and a single set of publishers per repository."""
    if durations is not None and (not forecast or not durations.is_absolute()):
        raise ValueError("--durations requires --forecast and an absolute JSON file path")
    config_dir = None
    pools, publishers, linux = set(), {}, set()
    folder = home / ".runski-fleet" / "logs"
    binary = home / ".local/bin"
    env = dict(PATH=f"{binary}:/usr/bin:/bin:/usr/sbin:/sbin", HOME=str(home),
               USER=user, LOGNAME=user, GH_NO_UPDATE_NOTIFIER="1", GH_PROMPT_DISABLED="1")

    def agent(suffix, script, args, extra=None):
        label = "dev.runski.local." + suffix
        return dict(Label=label, RunAtLoad=True, KeepAlive=dict(SuccessfulExit=False),
                    ProcessType="Background", ThrottleInterval=90, ExitTimeOut=60,
                    ProgramArguments=["/usr/bin/python3", "-I", "-B", "-u", str(HERE / script), *args],
                    StandardOutPath=str(folder / (label + ".log")),
                    StandardErrorPath=str(folder / (label + ".err")),
                    EnvironmentVariables={**env, **(extra or {})},
                    WorkingDirectory=str(HERE), Umask=0o077)

    for path in configs:
        if forecast:
            parent = path.resolve(strict=True).parent
            if config_dir is not None and config_dir != parent:
                raise ValueError("--forecast requires all pool configs in one directory")
            config_dir = parent
        cfg = fleet["config"](json.loads(path.read_text()))
        if len(cfg["hosts"]) != 1 or cfg["hosts"][0]["alias"] != "localhost":
            raise ValueError("Each pool must have exactly one host named localhost")
        if cfg["pool"] in pools:
            raise ValueError("Pool names must be unique")
        pools.add(cfg["pool"])
        repo = cfg["repository"]
        if publishers.setdefault(repo.lower(), repo) != repo:
            raise ValueError("Inconsistent repository casing")
        if cfg["platform"] == "linux":
            linux.add(repo)
        args = [str(path.resolve(strict=True)), "--local", "--serve"]
        if recover:
            args.append("--recover-after-reboot")
        if retire:
            args.append("--retire-expired")
        if cfg["pool"] == prewarm_macos:
            if not retire or cfg["platform"] != "macos" or cfg["hosts"][0]["slots"] != 1:
                raise ValueError("Prewarming requires one local macOS slot and --retire-expired")
            args.append("--prewarm-macos")
        yield agent("pool." + cfg["pool"], "fleet.py", args)

    if prewarm_macos is not None and prewarm_macos not in pools:
        raise ValueError("Unknown macOS prewarm pool")
    if archives and linux:
        yield agent("actions", "action-archives.py", [*sorted(linux), "--serve"])
    for key, repo in publishers.items():
        if capacity:
            yield agent("discovery." + key.replace("/", "."), "publish-capacity.py",
                        [repo, "--serve"], {"RUNSKI_BIN": str(binary / "runski")})
        if forecast:
            args = [repo, "--configs", str(config_dir), "--state", str(home / ".runski-fleet"), "--serve"]
            if durations is not None:
                args += ["--durations", str(durations)]
            yield agent("forecast." + key.replace("/", "."), "publish-forecast.py",
                        args, {"RUNSKI_BIN": str(binary / "runski")})

    if shared_turns is not None:
        if not shared_turns.is_absolute():
            raise ValueError("Use an absolute --shared-turns configuration")
        turns = runpy.run_path(str(HERE / "shared-turn.py"))
        turns["private"](shared_turns)
        mapping = turns["config"](json.loads(shared_turns.read_text(),
                                              object_pairs_hook=turns["forecast"]["unique"]))
        if not set(mapping).issubset(publishers.values()):
            raise ValueError("Each shared workflow needs a local pool")
        folders = {path.resolve(strict=True).parent for path in configs}
        if len(folders) != 1:
            raise ValueError("--shared-turns requires all pool configs in one directory")
        state = home / ".runski-fleet" / "shared-turn"
        turn = agent("shared-turn", "shared-turn.py",
                     ["--config", str(shared_turns), "--state", str(state), "--pools", str(folders.pop()), "--serve"],
                     {"RUNSKI_BIN": str(binary / "runski")})
        # Answers expire after 90 seconds. Come back before waiting runs give up.
        yield dict(turn, ThrottleInterval=10)


def stage(directory, agents):
    # A new staging folder keeps partial writes away from live service definitions.
    directory.mkdir(mode=0o700)
    for agent in agents:
        path = directory / (agent["Label"] + ".plist")
        with path.open("xb") as stream:
            plistlib.dump(agent, stream)
        print(path.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("configs", nargs="+", type=Path)
    parser.add_argument("--output", required=True, type=Path, help="New private staging directory")
    parser.add_argument("--retire-expired", action="store_true",
                        help="Allow automatic retirement of verified expired idle registrations")
    parser.add_argument("--recover-after-reboot", action="store_true",
                        help="Recover local pools after a verified host reboot")
    parser.add_argument("--forecast", action="store_true",
                        help="Also publish per-pool availability forecasts for each repository")
    parser.add_argument("--action-archives", action="store_true",
                        help="Also keep the actions of each repository's workflows ready for Linux guests")
    parser.add_argument("--no-capacity", action="store_true",
                        help="Skip the capacity report, which only the pick-runner action reads")
    parser.add_argument("--durations", type=Path, help="Absolute path to forecast job durations JSON")
    parser.add_argument("--prewarm-macos", metavar="POOL",
                        help="Prepare a fresh, unregistered guest for this single-slot Mac pool")
    parser.add_argument("--shared-turns", type=Path,
                        help="Private absolute JSON path for one cross-repository Studio queue")
    args = parser.parse_args()
    os.umask(0o077)
    if os.getuid() == 0:
        parser.error("Use the non-root operator account")
    home = Path.home()
    user = pwd.getpwuid(os.getuid()).pw_name
    agents = list(definitions(args.configs, home, user, args.retire_expired, args.recover_after_reboot,
                              args.forecast, args.durations, args.prewarm_macos, args.shared_turns,
                              not args.no_capacity, args.action_archives))
    logs = home / ".runski-fleet" / "logs"
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in [logs.parent, logs]:
        if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
            parser.error("Use a private operator-owned fleet and logs directory")
    stage(args.output, agents)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, TypeError) as error:
        sys.exit(str(error))
