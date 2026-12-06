import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ORG = "UHRET"
ORG_ID = 334489527
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
SECRET = re.compile(
    rb"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"
    rb"|(?:gh[pousr]_[A-Za-z0-9]{35,}|github_pat_[A-Za-z0-9_]{50,})"
    rb"|(?:AKIA|ASIA)[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{18,}"
    rb"|sk_live_[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{35}"
)
LFS_POINTER = b"version https://git-lfs.github.com/spec/v1"
REVIEW_FILE = re.compile(r"^(?:copying|licen[cs]e|notice|copyright|attribution|sources)(?:[._-].*)?$", re.I)
MAX_API_ATTEMPTS = 3
MAX_API_RETRY_WAIT = 120
TRANSIENT_HTTP = (408, 500, 502, 503, 504)


class SyncError(Exception):
    pass


def repository_key(name):
    if isinstance(name, str) and REPOSITORY.fullmatch(name):
        return name.lower()
    return None


def report(message):
    print(message)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as output:
            print(f"    {message}", file=output)


def git(directory, *args, authenticated=False, data=None):
    env = os.environ.copy()
    env.pop("SYNC_READ_TOKEN", None)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false", GH_PROMPT_DISABLED="1")
    options = ["-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
               "-c", "http.followRedirects=false"]
    if authenticated:
        options += ["-c", "credential.helper=!gh auth git-credential"]
    else:
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
            env.pop(key, None)
    return subprocess.run(
        ["git", *options, *args], cwd=directory, env=env, input=data,
        capture_output=True, timeout=240, check=False,
    )


def checked(result, description):
    if result.returncode:
        raise SyncError(f"{description} failed (exit {result.returncode}).")
    return result.stdout


def read_git(directory, description, *args, authenticated=False):
    for attempt in range(2):
        try:
            result = git(directory, *args, authenticated=authenticated)
        except subprocess.TimeoutExpired:
            if attempt:
                raise SyncError(f"{description} timed out.") from None
        else:
            if not result.returncode:
                return result.stdout
            transient = re.search(
                rb"timed out|connection reset|resolve host|HTTP (?:429|50[0234])",
                result.stderr, re.I,
            )
            if attempt or not transient:
                return checked(result, description)
        time.sleep(2)


class NoApiRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward the token or substitute another repository.
        return None


def retry_after_delay(value):
    if value.isascii() and value.isdecimal():
        return max(1, int(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(1, math.ceil(date.timestamp() - time.time()))
    except (ValueError, OverflowError, TypeError):
        pass
    return None


def api_retry(error, attempt):
    retry_after = error.headers.get("Retry-After", "").strip()
    delay = retry_after_delay(retry_after)
    if error.code in (403, 429):
        if error.headers.get("X-RateLimit-Remaining") == "0":
            reset = error.headers.get("X-RateLimit-Reset", "").strip()
            if reset.isascii() and reset.isdecimal():
                delay = max(delay or 1, math.ceil(int(reset) - time.time()) + 1)
            reason = "primary rate limit" if delay is not None else "primary rate limit; the retry window is unknown"
            return reason, delay
        if error.code == 429 or retry_after or b"rate limit" in error.read(4096).lower():
            return "secondary or unspecified rate limit", delay or 60 * 2 ** attempt
    if error.code in TRANSIENT_HTTP:
        return "transient failure", delay or 2 ** (attempt + 1)
    return "check visibility and access", None


def github_api(path, token_env):
    token = os.environ.get(token_env)
    if not token:
        raise SyncError(f"Missing GitHub API credential: {token_env}.")
    request = Request(f"https://api.github.com/{path}", headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
    })
    opener = build_opener(NoApiRedirect())
    remaining_wait = MAX_API_RETRY_WAIT
    for attempt in range(MAX_API_ATTEMPTS):
        try:
            with opener.open(request, timeout=20) as response:
                return json.load(response)
        except HTTPError as error:
            with error:
                reason, delay = api_retry(error, attempt)
            message = f"GitHub API {path} returned HTTP {error.code} ({reason})"
            if delay is None:
                raise SyncError(f"{message}.") from None
        except (URLError, TimeoutError, ConnectionError, IncompleteRead):
            message = f"GitHub API {path} was unreachable"
            delay = 2 ** (attempt + 1)

        if attempt == MAX_API_ATTEMPTS - 1:
            raise SyncError(f"{message} after {attempt} retries.") from None
        if delay > remaining_wait:
            raise SyncError(f"{message}; retry delay exceeds the {remaining_wait}s remaining wait budget.") from None
        report(f"{message}; retrying after {delay}s.")
        time.sleep(delay)
        remaining_wait -= delay


def verify_settings(entry):
    source = github_api(f"repos/{entry['source']}", "SYNC_READ_TOKEN")
    destination = github_api(f"repos/{entry['destination']}", "GH_TOKEN")
    for repo, role in ((source, "source"), (destination, "destination")):
        if (repository_key(repo.get("full_name")) != repository_key(entry[role])
                or repo.get("id") != entry[f"{role}_id"]):
            raise SyncError(f"Unexpected {role} repository identity.")
        if repo.get("visibility") != "public" or repo.get("archived") or repo.get("disabled"):
            raise SyncError(f"The {role} must be an active public repository.")
    owner = destination.get("owner") or {}
    if owner.get("id") != ORG_ID or str(owner.get("login", "")).lower() != ORG.lower():
        raise SyncError("Unexpected destination organization identity.")
    expected_parent = (repository_key(entry["source"]), entry["source_id"])
    parent = destination.get("parent") or {}
    if (destination.get("fork") is not True
            or (repository_key(parent.get("full_name")), parent.get("id")) != expected_parent):
        raise SyncError("Destination is no longer a native fork of the configured upstream.")
    if destination.get("has_pages") is not False:
        raise SyncError("Destination Pages is enabled or undetermined.")
    if github_api(f"repos/{entry['destination']}/deployments?per_page=1", "SYNC_READ_TOKEN") != []:
        raise SyncError("Destination has a deployment record. Check hosting integrations.")
    actions = github_api(f"repos/{entry['destination']}/actions/permissions", "GH_TOKEN")
    if actions.get("enabled") is not False:
        raise SyncError("Destination Actions is enabled or undetermined.")
    if not source.get("default_branch") or source["default_branch"] != destination.get("default_branch"):
        raise SyncError("Default branch settings differ.")
    return "refs/heads/" + source["default_branch"]


def git_url(name):
    return f"https://github.com/{name}.git"


def refs(raw):
    result = {}
    for line in raw.splitlines():
        oid, ref = line.split(b"\t")
        if SECRET.search(ref):
            raise SyncError("Possible credential in a Git reference name; name omitted.")
        result[ref.decode()] = oid.decode()
    return result


def remote_refs(directory, url, authenticated=False):
    raw = read_git(directory, "Listing remote branches and tags", "ls-remote", "--refs",
                   url, "refs/heads/*", "refs/tags/*", authenticated=authenticated)
    return refs(raw)


def local_refs(directory):
    result = git(directory, "for-each-ref", "--format=%(objectname)%09%(refname)",
                 "refs/heads", "refs/tags")
    return refs(checked(result, "Listing fetched refs"))


def get_updates(directory, source, destination):
    changes = {}
    for ref, new in sorted(source.items()):
        old = destination.get(ref)
        if old == new:
            continue
        if old and ref.startswith("refs/tags/"):
            raise SyncError(f"Upstream replaced {ref}. Review the tag; its destination value was retained.")
        if old and git(directory, "merge-base", "--is-ancestor", old, new).returncode:
            raise SyncError(f"Divergence or upstream rewrite at {ref}. Its destination value was retained.")
        changes[ref] = (old, new)
    return changes


def inspect_notices(directory, baseline, changes):
    for ref, (old, new) in changes.items():
        if not ref.startswith("refs/heads/"):
            continue
        if not old and baseline:
            common = git(directory, "merge-base", baseline, new)
            old = common.stdout.decode().strip() if not common.returncode else None
        if not old:
            continue
        result = git(directory, "diff", "--no-ext-diff", "--name-only", "--no-renames",
                     "--diff-filter=DMT", "-z", old, new)
        paths = checked(result, "Checking existing notice files").decode(errors="replace").split("\0")
        if any(REVIEW_FILE.fullmatch(PurePosixPath(path).name) or
               PurePosixPath(path).name in (".gitmodules", ".lfsconfig") for path in paths):
            raise SyncError(f"A license, attribution, source notice or Git integration changed on {ref}. Review before publishing.")


def inspect_incoming(directory, changes, already_synced):
    tips = list(dict.fromkeys(new for _, new in changes.values()))
    baseline = list(dict.fromkeys(already_synced))
    revisions = "\n".join([*tips, *(f"^{oid}" for oid in baseline)]).encode() + b"\n"
    series = git(directory, "rev-list", "--objects", "--no-object-names", "--stdin", data=revisions)
    objects = git(directory, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
                  data=checked(series, "Listing incoming Git objects"))
    for line in checked(objects, "Reading incoming Git object metadata").decode().splitlines():
        oid, kind, size = line.split()
        if kind == "tree":
            tree = checked(git(directory, "ls-tree", "-z", oid), "Checking incoming trees")
            if any(item.startswith(b"160000 ") for item in tree.split(b"\0")):
                raise SyncError("New submodule entries require a separate dependency review.")
            continue
        if kind not in ("blob", "commit", "tag"):
            continue
        if int(size) > 100 * 1024 * 1024:
            raise SyncError("An incoming Git blob exceeds 100 MiB.")
        payload = checked(git(directory, "cat-file", kind, oid), "Scanning incoming Git objects")
        if kind == "blob" and payload.startswith(LFS_POINTER):
            raise SyncError("New Git LFS content needs an object availability and quota review.")
        if SECRET.search(payload):
            raise SyncError("Possible credential in incoming Git objects; evidence intentionally omitted.")


def sync(entry, dry_run=False):
    source, destination = entry["source"], entry["destination"]
    source_key, destination_key = repository_key(source), repository_key(destination)
    owner_prefix = f"{ORG.lower()}/"
    if (not source_key or not destination_key
            or source_key.startswith(owner_prefix) or not destination_key.startswith(owner_prefix)
            or not entry["source_id"] or not entry["destination_id"]):
        raise SyncError("Invalid source or destination coordinates.")
    default = verify_settings(entry)
    source_url, destination_url = git_url(source), git_url(destination)
    with tempfile.TemporaryDirectory(prefix="uhret-fork-sync-") as directory:
        checked(git(directory, "init", "--bare"), "Creating a temporary bare Git repository")
        upstream = remote_refs(directory, source_url)
        before = remote_refs(directory, destination_url, authenticated=True)
        if default not in upstream or default not in before:
            raise SyncError("The configured default branch is missing.")
        if entry["mode"] == "snapshot" and upstream != entry.get("approved_refs"):
            raise SyncError("Upstream no longer matches the optional reviewed snapshot.")
        if entry["mode"] not in ("automatic", "snapshot"):
            raise SyncError("Unsupported synchronization mode.")
        report(f"Default before: {before[default]}; upstream: {upstream[default]}")
        retained = sorted(before.keys() - upstream.keys())
        unchanged = sorted(ref for ref, oid in upstream.items() if before.get(ref) == oid)
        for ref in retained:
            report(f"Retained destination-only ref {ref} at {before[ref]}.")
        for ref in unchanged:
            report(f"Unchanged {ref} at {before[ref]}.")
        if len(unchanged) == len(upstream):
            return f"Verified {len(upstream)} upstream branches/tags; default {before[default]}."
        specs = [f"{ref}:{ref}" for ref in sorted(upstream)]
        read_git(directory, "Fetching the upstream snapshot", "fetch", "--no-tags", "--", source_url, *specs)
        if local_refs(directory) != upstream:
            raise SyncError("Upstream moved during fetch; retry on the next run.")
        updates = get_updates(directory, upstream, before)
        inspect_notices(directory, before[default], updates)
        synced = (oid for ref, oid in before.items() if ref in upstream)
        inspect_incoming(directory, updates, synced)
        for ref, (old, new) in updates.items():
            report(f"Planned {ref}: {old or 'new'} → {new}")
        if dry_run:
            return f"Dry run verified {len(updates)} proposed updates; default would be {upstream[default]}."
        if verify_settings(entry) != default:
            raise SyncError("Default branch changed after preflight.")
        if (remote_refs(directory, source_url) != upstream
                or remote_refs(directory, destination_url, authenticated=True) != before):
            raise SyncError("References changed after preflight; retry on the next run.")
        refspecs = [f"{ref}:{ref}" for ref in updates]
        try:
            pushed = git(directory, "push", "--porcelain", "--", destination_url, *refspecs,
                         authenticated=True).returncode == 0
        except subprocess.TimeoutExpired:
            pushed = False
        after = remote_refs(directory, destination_url, authenticated=True)
        mismatched = [ref for ref, oid in upstream.items() if after.get(ref) != oid]
        for ref, (old, new) in updates.items():
            if ref not in mismatched:
                report(f"Synchronized {ref}: {old or 'new'} → {new}")
        if mismatched:
            raise SyncError(f"{len(mismatched)} expected ref updates were not verified. Check GitHub permissions, rules and connection.")
        if not pushed:
            report("Git push did not report success, but all expected destination refs were verified.")
        return f"Verified {len(upstream)} upstream branches/tags after push; default {after[default]}."


def load_entries():
    entries = json.loads(Path("config/mirrors.json").read_text(encoding="utf-8"))
    by_destination = {}
    for entry in entries:
        key = repository_key(entry["destination"])
        if not key or not key.startswith(f"{ORG.lower()}/"):
            raise SyncError("Invalid destination coordinates in mirror configuration.")
        if key in by_destination:
            raise SyncError("Duplicate destination in mirror configuration.")
        by_destination[key] = entry
    return by_destination


def main(argv):
    entries = load_entries()
    if argv[1] == "--validate-config":
        if argv[2].lower() != ORG.lower() or argv[3] != str(ORG_ID):
            raise SyncError("Unexpected workflow organization identity.")
        return "Verified mirror configuration and workflow organization."
    entry = entries.get(repository_key(f"{ORG}/{argv[1]}"))
    if entry is None or entry["mode"] == "disabled":
        raise SyncError("Destination is missing or disabled.")
    report(f"{entry['source']} → {entry['destination']}")
    return sync(entry, os.environ.get("SYNC_DRY_RUN") == "true")


if __name__ == "__main__":
    status = 0
    try:
        message = main(sys.argv)
    except (SyncError, KeyError, IndexError, ValueError, OSError, subprocess.SubprocessError) as error:
        explanation = str(error) if isinstance(error, SyncError) else type(error).__name__
        message, status = f"Synchronization stopped: {explanation}", 1
    report(message)
    sys.exit(status)
