#!/usr/bin/env python3
"""Produce a deterministic matrix of pinned nightly build targets."""
import argparse
from datetime import datetime, timezone
import json
import re
import subprocess
import sys
from urllib.parse import urlencode

BRANCH = re.compile(r"dev/([0-9]+\.[0-9]+\.[0-9]+)\Z")
BASE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
CHECKPOINT_BRANCH = "feat/0.5.3-integration"
CHECKPOINT_BRANCHES = frozenset({CHECKPOINT_BRANCH})
CHECKPOINT_REF = f"refs/heads/{CHECKPOINT_BRANCH}"
CHECKPOINT_STAMP = re.compile(r"20270101(?:[01][0-9]|2[0-3])[0-5][0-9]\Z")
CHECKPOINT_PREFIX = "bootstrap-053"


def stamp_value(stamp):
    if not re.fullmatch(r"[0-9]{8}(?:[0-9]{4})?", stamp):
        raise ValueError("nightly date_stamp must use YYYYMMDDHHMM or YYYYMMDD")
    if not 1900 <= int(stamp[:4]) <= 2099:
        raise ValueError("nightly date_stamp year must be between 1900 and 2099")
    try:
        datetime.strptime(stamp, "%Y%m%d%H%M" if len(stamp) == 12 else "%Y%m%d")
    except ValueError as error:
        raise ValueError("nightly date_stamp is not a valid UTC calendar date and time") from error
    return stamp


def _validate_checkpoint(target, include, expected_sha, source_sha,
                         event_name="workflow_dispatch", event_branch="", event_ref=""):
    if event_name != "workflow_dispatch":
        raise ValueError("bootstrap_checkpoint requires workflow_dispatch")
    if include:
        raise ValueError("bootstrap_checkpoint requires include_dev_branches=false")
    if target not in CHECKPOINT_BRANCHES:
        raise ValueError(f"bootstrap_checkpoint target_branch must be {CHECKPOINT_BRANCH}")
    if event_branch and event_branch != CHECKPOINT_BRANCH:
        raise ValueError(
            f"bootstrap_checkpoint branch mismatch: ref={event_branch!r} target={CHECKPOINT_BRANCH!r}")
    if event_ref and event_ref != CHECKPOINT_REF:
        raise ValueError(
            f"bootstrap_checkpoint full ref must be {CHECKPOINT_REF!r}, got {event_ref!r}")
    if not SHA.fullmatch(expected_sha or ""):
        raise ValueError("bootstrap_checkpoint expected_sha must be a 40-char lowercase hex SHA")
    if source_sha != expected_sha:
        raise ValueError(
            f"bootstrap_checkpoint expected_sha mismatch: expected={expected_sha} actual={source_sha}")


def matrix(branches, main_sha, main_epoch, base, stamp, now, hours, include=True, target="",
           *, bootstrap_checkpoint=False, expected_sha="", event_name="workflow_dispatch",
           event_branch="", event_ref=""):
    if bootstrap_checkpoint:
        if not CHECKPOINT_STAMP.fullmatch(stamp or ""):
            raise ValueError(
                "bootstrap_checkpoint date_stamp must match 20270101[0-2][0-9][0-5][0-9] (valid UTC HHMM)")
        stamp_value(stamp)
        if not BASE.fullmatch(base) or not SHA.fullmatch(main_sha) or main_epoch < 0:
            raise ValueError("invalid main version, commit, or epoch")
        if hours <= 0:
            raise ValueError("lookback_hours must be positive")
        _validate_checkpoint(target, include, expected_sha, main_sha,
                             event_name=event_name, event_branch=event_branch, event_ref=event_ref)
        version = f"{base}-nightly.{stamp}"
        return [dict(
            branch=CHECKPOINT_BRANCH,
            source_commit=main_sha,
            source_date_epoch=str(main_epoch),
            base_version=base,
            date_stamp=stamp,
            version=version,
            semver_tag=version,
            dated_tag="",
            rolling_tag="",
            artifact_prefix=CHECKPOINT_PREFIX,
            bootstrap_checkpoint=True,
        )]
    stamp_value(stamp)
    if not BASE.fullmatch(base) or not SHA.fullmatch(main_sha) or main_epoch < 0:
        raise ValueError("invalid main version, commit, or epoch")
    if hours <= 0:
        raise ValueError("lookback_hours must be positive")
    if target and target != "main" and not BRANCH.fullmatch(target):
        raise ValueError("target_branch must be main or dev/X.Y.Z")
    if target == "dev/0.0.0":
        raise ValueError("dev/0.0.0 is reserved for main")
    def make(branch, sha, epoch, version_base, prefix):
        version = f"{version_base}-nightly.{stamp}"
        rolling = "nightly" if branch == "main" else f"nightly-{prefix}"
        return dict(branch=branch, source_commit=sha, source_date_epoch=str(epoch),
                    base_version=version_base, date_stamp=stamp, version=version,
                    semver_tag=version, dated_tag=f"{rolling}-{stamp}",
                    rolling_tag=rolling, artifact_prefix=prefix)
    result = []
    if not target or target == "main":
        result.append(make("main", main_sha, main_epoch, base, "main"))
    seen = set()
    for item in sorted(branches, key=lambda b: b["name"]):
        name = item["name"]
        match = BRANCH.fullmatch(name)
        if not match or (target not in ("", "main") and target != name):
            continue
        if target in ("", "main") and not include:
            continue
        if name == "dev/0.0.0":
            raise ValueError("dev/0.0.0 is reserved for main")
        if name in seen:
            raise ValueError(f"duplicate branch: {name}")
        seen.add(name)
        sha = item["sha"]
        epoch = int(datetime.fromisoformat(item["committer_date"].replace("Z", "+00:00")).timestamp())
        if not SHA.fullmatch(sha):
            raise ValueError(f"invalid commit for {name}")
        recent = item.get("recent_committer_date")
        recent_epoch = (datetime.fromisoformat(recent.replace("Z", "+00:00")).timestamp()
                        if recent else None)
        if target == name or (recent_epoch is not None and now - hours * 3600 <= recent_epoch <= now):
            result.append(make(name, sha, epoch, "v" + match[1], "dev-" + match[1]))
    if target and not result:
        raise ValueError(f"target branch is missing: {target}")
    tags = {}
    for item in result:
        for field in ("semver_tag", "dated_tag", "rolling_tag"):
            tag = item[field]
            if tag in tags:
                raise ValueError(f"duplicate nightly tag {tag}: {tags[tag]} and {item['branch']}")
            tags[tag] = item["branch"]
    return result


def discover_remote(repo, event_sha, event_branch, event_epoch, target, include, now, hours,
                    *, bootstrap_checkpoint=False, expected_sha="", event_ref=""):
    """Pin branch tips and query activity reachable from each pinned tip."""
    if bootstrap_checkpoint:
        _validate_checkpoint(target, include, expected_sha, event_sha,
                             event_name="workflow_dispatch", event_branch=event_branch,
                             event_ref=event_ref)
        return [], event_sha, event_epoch

    def api(path, paginate=False):
        command = ["gh", "api"]
        if paginate:
            command += ["--paginate", "--slurp"]
        return json.loads(subprocess.check_output(command + [f"repos/{repo}/{path}"], text=True))

    branches = []
    main_sha, main_epoch = event_sha, event_epoch
    scan = include or (target and target != event_branch)
    remote = {}
    if scan:
        remote = {item["name"]: item["commit"]["sha"]
                  for page in api("branches?per_page=100", paginate=True) for item in page}
    if (not target or target == "main") and event_branch != "main":
        main_sha = remote["main"]
        commit = api(f"commits/{main_sha}")
        main_epoch = int(datetime.fromisoformat(
            commit["commit"]["committer"]["date"].replace("Z", "+00:00")).timestamp())
    candidates = dict(remote) if include else {}
    if target.startswith("dev/"):
        candidates = {target: event_sha if target == event_branch else remote.get(target)}
    for name, sha in sorted(candidates.items()):
        if not BRANCH.fullmatch(name) or not sha:
            continue
        commit = api(f"commits/{sha}") if sha != event_sha else None
        date = (commit["commit"]["committer"]["date"] if commit else
                datetime.fromtimestamp(event_epoch, timezone.utc).isoformat())
        recent = None
        if target != name:
            query = urlencode({"since": datetime.fromtimestamp(now - hours * 3600, timezone.utc).isoformat(),
                               "until": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                               "sha": sha, "per_page": 1})
            matches = api(f"commits?{query}")
            if matches:
                recent = matches[0]["commit"]["committer"]["date"]
        branches.append(dict(name=name, sha=sha, committer_date=date, recent_committer_date=recent))
    return branches, main_sha, main_epoch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branches-json", required=True)
    parser.add_argument("--main-sha", required=True)
    parser.add_argument("--main-epoch", required=True, type=int)
    parser.add_argument("--base-version", default="v0.0.0")
    parser.add_argument("--date-stamp", default=datetime.now(timezone.utc).strftime("%Y%m%d%H%M"))
    parser.add_argument("--now-epoch", type=int, default=int(datetime.now(timezone.utc).timestamp()))
    parser.add_argument("--lookback-hours", type=int, default=24)
    parser.add_argument("--include-dev-branches", choices=("true", "false"), default="true")
    parser.add_argument("--target-branch", default="")
    parser.add_argument("--bootstrap-checkpoint", action="store_true")
    parser.add_argument("--expected-sha", default="")
    parser.add_argument("--event-name", default="workflow_dispatch")
    parser.add_argument("--event-branch", default="")
    parser.add_argument("--event-ref", default="")
    args = parser.parse_args()
    try:
        with open(args.branches_json, encoding="utf-8") as stream:
            branches = json.load(stream)
        print(json.dumps(matrix(branches, args.main_sha, args.main_epoch, args.base_version,
                                args.date_stamp, args.now_epoch, args.lookback_hours,
                                args.include_dev_branches == "true", args.target_branch,
                                bootstrap_checkpoint=args.bootstrap_checkpoint,
                                expected_sha=args.expected_sha,
                                event_name=args.event_name,
                                event_branch=args.event_branch,
                                event_ref=args.event_ref),
                         separators=(",", ":")))
    except (ValueError, KeyError, TypeError, OSError) as error:
        parser.exit(2, f"error: {error}\n")


if __name__ == "__main__":
    main()
