"""Build packages against the precise input lock used by a consumer flake."""
import argparse
import hashlib
import json
import logging
import re
import subprocess
import tempfile
import urllib.request

from .api import NoRedirects
from pathlib import Path

LOG = logging.getLogger(__name__)
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
REVISION = re.compile(r"[a-f0-9]{40}")
ATTRIBUTE = re.compile(r"[a-zA-Z0-9_.+-]{1,96}")
STORE_PATH = re.compile(r"/nix/store/[a-z0-9]{32}-[A-Za-z0-9._+?=-]+")
WORKFLOW = "circus-consumer-publish.yml"
SYSTEMS = {"aarch64-linux"}
MAX_ACTIVE = 4


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def revision(repository, ref):
    command = ["git", "ls-remote", "--exit-code", f"https://github.com/{repository}.git", f"refs/heads/{ref}"]
    sha = subprocess.check_output(command, text=True, timeout=30).split("\t", 1)[0]
    if not REVISION.fullmatch(sha):
        raise ValueError(f"Could not resolve {repository} {ref}")
    return sha


def read_consumer_lock(repository, sha):
    url = f"https://raw.githubusercontent.com/{repository}/{sha}/flake.lock"
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.load(response)


def consumer_input(lock, repository, consumer):
    """The consumer's direct flake input that pins repository, or None.

    Only repositories the consumer itself uses, hosted on GitHub under the consumer's
    owner, may be built and published for it; this replaces a separate allow list.
    """
    owner = consumer.split("/", 1)[0].lower()
    if repository.split("/", 1)[0].lower() != owner:
        return None
    for name, edge in sorted(lock["nodes"][lock["root"]].get("inputs", {}).items()):
        locked = lock["nodes"][follow(lock, edge)].get("locked", {})
        if (locked.get("type") == "github"
                and f"{locked.get('owner', '')}/{locked.get('repo', '')}".lower() == repository.lower()):
            return name
    return None


def nix_json(*args):
    return json.loads(subprocess.check_output(["nix", *args], timeout=180))


def follow(lock, edge, seen=()):
    """Resolve lock-file follows, which always start at the original root."""
    if isinstance(edge, str):
        return edge
    path = tuple(edge)
    if path in seen:
        raise ValueError("Cyclic follows in flake lock")
    node = lock["root"]
    for name in path:
        node = follow(lock, lock["nodes"][node]["inputs"][name], (*seen, path))
    return node


def wrapper_lock(producer, consumer, producer_input, overrides):
    producer_lock = producer["locks"]
    nodes = {"root": {"inputs": {"producer": "producer"}}}
    aliases = nodes["root"]["inputs"]
    consumer_sources = consumer["nodes"][consumer["root"]]["inputs"]
    consumer_producer = consumer["nodes"][follow(consumer, consumer_sources[producer_input])]
    consumer_edges = consumer_producer["inputs"]
    consumer_names = {}
    producer_names = {producer_lock["root"]: "producer"}

    def copy_node(lock, old_name, names, prefix):
        if old_name in names:
            return names[old_name]
        new_name = f"{prefix}-{len(names)}"
        names[old_name] = new_name
        old = lock["nodes"][old_name]
        node = {key: value for key, value in old.items() if key != "inputs"}
        nodes[new_name] = node
        if "inputs" in old:
            edges = {}
            for name, edge in sorted(old["inputs"].items()):
                if prefix == "producer" and isinstance(edge, list):
                    # Producer follows must resolve after consumer overrides.
                    edges[name] = ["producer", *edge]
                else:
                    edges[name] = copy_node(lock, follow(lock, edge), names, prefix)
            node["inputs"] = edges
        return new_name

    root = producer_lock["nodes"][producer_lock["root"]]
    producer_edges = {}
    for name, edge in sorted(root["inputs"].items()):
        if name in overrides:
            old_name = follow(consumer, consumer_edges[name])
            alias = f"consumer-{name}"
            aliases[alias] = copy_node(consumer, old_name, consumer_names, "locked")
            producer_edges[name] = [alias]
        elif isinstance(edge, list):
            producer_edges[name] = ["producer", *edge]
        else:
            producer_edges[name] = copy_node(producer_lock, edge, producer_names, "producer")
    if set(overrides) - root["inputs"].keys():
        raise ValueError("An overridden input is missing from the producer")
    nodes["producer"] = {
        "locked": {key: value for key, value in producer["locked"].items() if key != "__final"},
        "original": producer["original"],
        "inputs": producer_edges,
    }
    return {"nodes": nodes, "root": "root", "version": 7}


def nix_value(value):
    if isinstance(value, dict):
        return "{ " + "".join(f"{nix_value(key)} = {nix_value(item)}; " for key, item in sorted(value.items())) + "}"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("${", "\\${")
    if type(value) in (int, bool):
        return json.dumps(value)
    raise ValueError("Unexpected flake input field")


def wrapper_flake(lock, system, packages):
    nodes = lock["nodes"]
    lines = ["{", '  description = "Circus consumer packages";']
    overrides = {
        name: {"follows": edge[0]}
        for name, edge in nodes["producer"]["inputs"].items()
        if isinstance(edge, list) and len(edge) == 1 and edge[0].startswith("consumer-")
    }
    for name, node in sorted(nodes["root"]["inputs"].items()):
        spec = nodes[node]["original"]
        if not nodes[node].get("flake", True):
            spec = {**spec, "flake": False}
        if name == "producer":
            spec = {**spec, "inputs": overrides}
        lines.append(f"  inputs.{nix_value(name)} = {nix_value(spec)};")
    lines.append("  outputs = { producer, ... }: {")
    for package in packages:
        attr = nix_value(package)
        lines.append(f"    circusJobs.{attr} = producer.packages.{nix_value(system)}.{attr};")
    return "\n".join([*lines, "  };", "}", ""]).encode()


def normalize_lock(flake, lock):
    # Nix assigns distinct nodes when an explicitly declared top-level input
    # and a transitive input share the same lock. Preserve their resolved pins.
    with tempfile.TemporaryDirectory(prefix="circus-consumer-") as directory:
        path = Path(directory)
        (path / "flake.nix").write_bytes(flake)
        (path / "flake.lock").write_bytes(canonical(lock))
        metadata = nix_json("flake", "metadata", "--json", "--no-write-lock-file", f"path:{path}")
    normalized = metadata["locks"]

    todo = [(lock["root"], normalized["root"])]
    checked = set()
    while todo:
        left, right = todo.pop()
        pair = (left, right)
        if pair in checked:
            continue
        checked.add(pair)
        source = lock["nodes"][left]
        result = normalized["nodes"][right]
        source_inputs = source.get("inputs", {})
        result_inputs = result.get("inputs", {})
        same_source = source.get("locked") == result.get("locked")
        same_kind = source.get("flake", True) == result.get("flake", True)
        if not (same_source and same_kind and source_inputs.keys() == result_inputs.keys()):
            raise ValueError("Nix changed a pinned input while normalizing the lock")
        todo.extend(
            (follow(lock, edge), follow(normalized, result_inputs[name]))
            for name, edge in source_inputs.items()
        )
    return normalized


def validate_declaration(declaration, consumer_repository):
    if declaration["repository"] != consumer_repository or declaration["ref"] != "main":
        raise ValueError("Only the configured consumer main branch is allowed")
    names = [declaration["input"], *declaration["follows"]]
    if not all(isinstance(name, str) and ATTRIBUTE.fullmatch(name) for name in names):
        raise ValueError("Invalid input name in declaration")
    if "nixpkgs" not in declaration["follows"]:
        raise ValueError("Consumer build must follow nixpkgs")
    for system, packages in declaration["packages"].items():
        if system not in SYSTEMS or not packages or len(packages) > 16:
            raise ValueError("Unsupported consumer system or package count")
        if not all(isinstance(name, str) and ATTRIBUTE.fullmatch(name) for name in packages):
            raise ValueError("Invalid package name")


def plans(repository, producer_sha, consumer_repo, consumer_sha):
    source = f"github:{repository}/{producer_sha}"
    declarations = nix_json("eval", "--json", "--no-write-lock-file", f"{source}#circus.consumerBuilds")
    if not isinstance(declarations, dict):
        raise ValueError("Expected a consumer-build attribute set")
    consumer = read_consumer_lock(consumer_repo, consumer_sha)
    producer = nix_json("flake", "metadata", "--json", "--no-write-lock-file", source)
    for name, declaration in sorted(declarations.items()):
        if not ATTRIBUTE.fullmatch(name) or name in {".", ".."}:
            raise ValueError("Invalid consumer build name")
        validate_declaration(declaration, consumer_repo)
        lock = wrapper_lock(producer, consumer, declaration["input"], declaration["follows"])
        for system, packages in sorted(declaration["packages"].items()):
            packages = sorted(set(packages))
            flake = wrapper_flake(lock, system, packages)
            fingerprint = hashlib.sha256(canonical(lock) + b"\0" + flake).hexdigest()
            metadata = {
                "repository": repository,
                "revision": producer_sha,
                "consumer": consumer_repo,
                "consumer_revision": consumer_sha,
                "system": system,
                "packages": packages,
                "fingerprint": fingerprint,
            }
            yield name, system, fingerprint, flake, lock, metadata


def plan_files(flake, lock, metadata):
    return {
        "flake.nix": flake,
        "flake.lock": canonical(normalize_lock(flake, lock)),
        "consumer-build.json": canonical(metadata),
    }


def github(base, token, path, payload=None):
    request = urllib.request.Request(
        f"{base}/{path}",
        data=None if payload is None else canonical(payload),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "circus-consumer-builds",
        },
    )
    with urllib.request.build_opener(NoRedirects()).open(request, timeout=30) as response:
        body = response.read()
        return json.loads(body) if body else None



def save_receipt(path, receipt):
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(canonical(receipt))
    temporary.replace(path)


def dispatch(args):
    consumer_sha = revision(args.consumer, "main")
    token = args.github_token_file.read_text().strip()
    base = f"https://api.github.com/repos/{args.consumer}"
    workflow = f"actions/workflows/{WORKFLOW}"
    runs = None
    active = 0
    failed = False
    for repository in args.repository:
        try:
            producer_sha = revision(repository, "main")
            for name, system, fingerprint, _, _, _ in plans(repository, producer_sha, args.consumer, consumer_sha):
                key = hashlib.sha256(canonical([repository, name, system])).hexdigest()
                path = args.state_dir / f"{key}.json"
                receipt = json.loads(path.read_bytes()) if path.exists() else {}
                if receipt.get("fingerprint") == fingerprint and receipt.get("published"):
                    continue
                if runs is None:
                    result = github(base, token, f"{workflow}/runs?event=workflow_dispatch&branch=main&per_page=100")
                    runs = {}
                    for run in result["workflow_runs"]:
                        runs.setdefault(run["display_title"], run)
                    active = sum(
                        run["status"] != "completed" and title.startswith("Circus consumer direct ")
                        for title, run in runs.items()
                    )
                title = f"Circus consumer direct {key[:24]}-{fingerprint}"
                run = runs.get(title)
                if run is None:
                    if active >= MAX_ACTIVE:
                        continue
                    github(base, token, f"{workflow}/dispatches", {
                        "ref": "main",
                        "inputs": {
                            "evaluation": f"direct {key[:24]}-{fingerprint}",
                            "pin_group": key[:24],
                            "producer": repository,
                            "producer_revision": producer_sha,
                            "consumer_revision": consumer_sha,
                            "plan": name,
                        },
                    })
                    active += 1
                    LOG.info("Dispatched %s %s for %s", repository, name, fingerprint[:12])
                elif run["status"] == "completed":
                    if run["conclusion"] == "success":
                        save_receipt(path, {"fingerprint": fingerprint, "published": run["html_url"]})
                    elif run["run_attempt"] == 1 and active < MAX_ACTIVE:
                        github(base, token, f"actions/runs/{run['id']}/rerun", {})
                        active += 1
                    elif run["run_attempt"] == 1:
                        continue
                    else:
                        raise ValueError(f"Native build failed for {name}: {run['html_url']}")
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
            LOG.error("Consumer build scheduling failed for %s: %s", repository, error)
            failed = True
    return int(failed)


def verify_main_ancestor(repository, sha):
    with tempfile.TemporaryDirectory(prefix="circus-consumer-ref-") as directory:
        subprocess.run(["git", "init", "-q", directory], check=True, timeout=30)
        subprocess.run(
            ["git", "-C", directory, "fetch", "-q", "--no-tags", "--filter=tree:0",
             f"https://github.com/{repository}.git", "refs/heads/main"],
            check=True, timeout=120,
        )
        subprocess.run(
            ["git", "-C", directory, "merge-base", "--is-ancestor", sha, "FETCH_HEAD"],
            check=True, timeout=30,
        )


def build(args):
    repository, = args.repository
    verify_main_ancestor(args.consumer, args.consumer_revision)
    # Before any producer code is evaluated: the consumer must pin the producer.
    if consumer_input(read_consumer_lock(args.consumer, args.consumer_revision), repository, args.consumer) is None:
        raise ValueError(f"{repository} is not a GitHub flake input of {args.consumer}")
    verify_main_ancestor(repository, args.producer_revision)
    for name, system, fingerprint, flake, lock, metadata in plans(
        repository, args.producer_revision, args.consumer, args.consumer_revision,
    ):
        if name != args.plan or system != "aarch64-linux":
            continue
        key = hashlib.sha256(canonical([repository, name, system])).hexdigest()
        if args.pin_group != key[:24] or args.fingerprint != fingerprint:
            raise ValueError("Dispatch does not match the recomputed package plan")
        with tempfile.TemporaryDirectory(prefix="circus-consumer-build-") as directory:
            path = Path(directory)
            for filename, content in plan_files(flake, lock, metadata).items():
                (path / filename).write_bytes(content)
            outputs = []
            for package in metadata["packages"]:
                target = f'path:{path}#circusJobs.{json.dumps(package)}^*'
                command = ["nix", "build", "--no-link", "--no-write-lock-file", "--json", target]
                result, = json.loads(subprocess.check_output(command, timeout=6600))
                if not result["outputs"]:
                    raise ValueError(f"No build outputs for {package}")
                for name, store_path in sorted(result["outputs"].items()):
                    if not STORE_PATH.fullmatch(store_path):
                        raise ValueError(f"Invalid store output for {package}.{name}")
                    outputs.append(store_path)
            args.output.write_text("\n".join(outputs) + "\n")
        return 0
    raise ValueError("Consumer package declaration is missing")


def main():
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", action="append", required=True)
    parser.add_argument("--consumer", required=True)
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--github-token-file", type=Path)
    parser.add_argument("--producer-revision")
    parser.add_argument("--consumer-revision")
    parser.add_argument("--plan")
    parser.add_argument("--fingerprint")
    parser.add_argument("--pin-group")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not all(REPOSITORY.fullmatch(repo) for repo in [args.consumer, *args.repository]):
        parser.error("Invalid repository")
    if args.output is not None:
        if (
            len(args.repository) != 1 or not args.plan
            or not all(REVISION.fullmatch(sha or "") for sha in (args.producer_revision, args.consumer_revision))
        ):
            parser.error("A direct build requires one repository, a named plan and two exact revisions")
        return build(args)
    if not args.state_dir or not args.github_token_file:
        parser.error("Dispatch requires --state-dir and --github-token-file")
    return dispatch(args)


if __name__ == "__main__":
    raise SystemExit(main())
