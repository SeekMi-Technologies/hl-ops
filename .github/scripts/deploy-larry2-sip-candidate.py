"""Guarded Larry2-only SIP rollout; manager Python 3.6, no migrations or shared rollout."""
import base64
import copy
import hashlib
import hmac
import json
import os
import re
import select
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SERVICE = "larry2_core"
PROJECT = "proj_KEPpFD4Biei5tZ850B0rwsNb"
ORIGIN = "https://larry2.hl.olatech.ai"
ENTRY_TARGET = "/usr/local/bin/hl-entry.sh"
SECRET_TARGET = "phone_sip_webhook_secret"
IMAGE_RE = r"ghcr\.io/seekmi-technologies/hidden-layer@sha256:[a-f0-9]{64}"
SETTINGS = {
    "HL_PHONE_SIP_ENABLED": "true",
    "HL_PHONE_SIP_URI": "sip:" + PROJECT + "@sip.api.openai.com;transport=tls;secure=true",
    "HL_LIVE_MODEL": "gpt-live-1",
}
WORK_PROBE = """
import json
import psycopg
from hidden_layer.config import load_settings
from hidden_layer.db import pg_conninfo
with psycopg.connect(pg_conninfo(load_settings())) as conn:
    counts = {
        'open_tasks': conn.execute("SELECT count(*) FROM tasks WHERE status IN ('queued', 'in_progress', 'ready_for_review')").fetchone()[0],
        'pending_approvals': conn.execute("SELECT count(*) FROM pending_approvals WHERE status='pending'").fetchone()[0],
        'retryable_outbox': conn.execute("SELECT count(*) FROM outbox WHERE status='pending' OR (status='failed' AND attempts < 5)").fetchone()[0],
        'consent_automations': conn.execute("SELECT count(*) FROM automations WHERE enabled=1 AND COALESCE(consent_scope_id,'')<>''").fetchone()[0],
    }
print(json.dumps(counts, sort_keys=True))
"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(argv, data=None, env=None, timeout=30):
    result = subprocess.run(  # noqa: UP022 - fleet manager runs Python 3.6
        argv, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, timeout=timeout, check=False)
    if result.returncode:
        output = (result.stdout + result.stderr).lower()
        reasons = (
            (b"read-only transaction", "read_only_write_attempt"),
            (b"password authentication failed", "database_authentication"),
            (b"could not translate host name", "database_dns"),
            (b"connection refused", "connection_refused"),
            (b"no space left on device", "disk_space"),
            (b"no such command", "cli_command"),
            (b"modulenotfounderror", "module_missing"),
            (b"validationerror", "configuration_validation"),
            (b"keyerror", "schema_revision_unknown"),
            (b"can't locate revision", "schema_revision_unknown"),
            (b"no such revision", "schema_revision_unknown"),
            (b"resolutionerror", "schema_revision_unknown"),
            (b"commanderror", "migration_command_error"),
            (b"operationalerror", "database_connection"),
        )
        reason = next((label for pattern, label in reasons if pattern in output), "unclassified")
        if result.returncode == 137:
            reason = "process_killed_137"
        if reason == "schema_revision_unknown":
            match = re.search(rb"(?:revision identified by |no such revision )['\"]([a-f0-9]{12})['\"]",
                              output)
            if match:
                reason += "_" + match.group(1).decode("ascii")
        raise RuntimeError("Command failed: " + " ".join(argv[:2]) +
                           " (exit=" + str(result.returncode) + ", reason=" + reason + ")")
    return result.stdout


def docker(*args, **kwargs):
    return run(["docker"] + list(args), **kwargs)


def inspect_service():
    return json.loads(docker("service", "inspect", SERVICE))[0]


def other_versions():
    ids = docker("service", "ls", "-q").decode().split()
    services = json.loads(docker("service", "inspect", *ids))
    return {s["Spec"]["Name"]: s["Version"]["Index"]
            for s in services if s["Spec"]["Name"] != SERVICE}


def env_map(container):
    values = {}
    for item in container.get("Env") or []:
        key, sep, value = item.partition("=")
        require(sep and key not in values, "Malformed or duplicate service environment")
        values[key] = value
    return values


def patch_spec(before, image, secret_id, config_id, config_name):
    spec = copy.deepcopy(before)
    require(spec["Name"] == SERVICE, "Wrong service")
    container = spec["TaskTemplate"]["ContainerSpec"]
    require(container.get("Command") == [ENTRY_TARGET], "Unexpected secret entrypoint")
    values = env_map(container)
    require(values.get("HL_PG_DBNAME") == "hl_larry2" and
            values.get("HL_PG_USER") == "larry2", "Wrong database scope")
    require(values.get("HL_PHONE_LIVE_ENABLED") == "true", "Phone admission is disabled")
    require("HL_PHONE_SIP_WEBHOOK_SECRET" not in values,
            "A plaintext signing secret is present in the service spec")
    container["Env"] = [item for item in container.get("Env") or []
                        if item.partition("=")[0] not in SETTINGS]
    container["Env"] += [key + "=" + SETTINGS[key] for key in sorted(SETTINGS)]
    container["Image"] = image
    configs = container.get("Configs") or []
    entries = [item for item in configs if (item.get("File") or {}).get("Name") == ENTRY_TARGET]
    require(len(entries) == 1, "Expected exactly one secret shim config")
    entry = copy.deepcopy(entries[0])
    entry.update(ConfigID=config_id, ConfigName=config_name)
    container["Configs"] = [item for item in configs if item not in entries] + [entry]
    secrets = container.get("Secrets") or []
    require(not any((item.get("File") or {}).get("Name") == SECRET_TARGET
                    for item in secrets), "SIP secret is already attached; reconcile before rollout")
    container["Secrets"] = secrets + [{
        "SecretID": secret_id, "SecretName": "larry2_" + SECRET_TARGET,
        "File": {"Name": SECRET_TARGET, "UID": "0", "GID": "0", "Mode": 0o444},
    }]
    return spec


def parse_state(raw):
    values = {}
    for line in raw.decode().splitlines():
        key, sep, value = line.partition("=")
        if sep:
            require(key not in values, "Duplicate database state field")
            values[key] = value
    require(values.get("pending") == "0" and values.get("downtime") == "0"
            and values.get("ahead") == "" and values.get("head") not in (None, "", "?", "none")
            and values.get("applied") == values.get("head"),
            "Candidate schema differs: migration or reconciliation requires separate review")
    return {key: values[key] for key in ("applied", "head", "pending", "downtime", "ahead")}


def request(path, data=None, headers=None):
    values = {"User-Agent": "curl/8.0"}
    values.update(headers or {})
    req = urllib.request.Request(ORIGIN + path, data=data, headers=values)
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def healthy(build):
    try:
        ready, _ = request("/readyz")
        status, raw = request("/version")
        return ready == 200 and status == 200 and json.loads(raw).get("build") == build
    except (OSError, ValueError):
        return False


def update(service, spec):
    api = docker("version", "--format", "{{.Server.APIVersion}}").decode().strip()
    require(re.fullmatch(r"[0-9]+\.[0-9]+", api), "Invalid Docker API version")
    endpoint = "http://localhost/v" + api + "/services/" + service["ID"] + "/update?version="
    endpoint += str(service["Version"]["Index"]) + "&registryAuthFrom=spec"
    run(["curl", "--fail", "--silent", "--max-time", "30", "--unix-socket",
         "/var/run/docker.sock", "-X", "POST", "-H", "Content-Type: application/json",
         "--data-binary", "@-", endpoint], data=json.dumps(spec).encode(), timeout=35)


def wait_ready(spec, build, others, version_floor, timeout=360):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        service = inspect_service()
        state = (service.get("UpdateStatus") or {}).get("State", "")
        if state in ("paused", "rollback_started", "rollback_paused", "rollback_completed"):
            return False
        if (state in ("", "completed") and service["Spec"] == spec and
                service["Version"]["Index"] > version_floor and
                tasks_ready(service) and healthy(build)):
            return others is None or other_versions() == others
        time.sleep(5)
    return False


def runtime_container(container):
    value = copy.deepcopy(container)
    # The task projection includes Swarm's 10-second default even when the
    # service omits its pointer. Explicit zero/custom durations stay distinct.
    if value.get("StopGracePeriod") is None:
        value["StopGracePeriod"] = 10_000_000_000
    dns = value.get("DNSConfig")
    if isinstance(dns, dict):
        dns = {key: item for key, item in dns.items() if item not in (None, [])}
    if dns in (None, {}):
        value.pop("DNSConfig", None)
    else:
        value["DNSConfig"] = dns
    return value


def tasks_ready(service):
    replicas = (service["Spec"].get("Mode", {}).get("Replicated") or {}).get("Replicas")
    if not isinstance(replicas, int) or replicas < 1:
        return False
    ids = docker("service", "ps", "--filter", "desired-state=running", "-q", SERVICE).decode().split()
    if len(ids) != replicas:
        print("TASK-CHECK: " + json.dumps({"desired_count": len(ids), "expected_count": replicas}),
              flush=True)
        return False
    tasks = json.loads(docker("inspect", "--type", "task", *ids))
    container = service["Spec"]["TaskTemplate"]["ContainerSpec"]
    matches = all(task.get("ServiceID") == service["ID"] and
               task.get("DesiredState") == "running" and
               task.get("Status", {}).get("State") == "running" and
               runtime_container(task.get("Spec", {}).get("ContainerSpec") or {}) ==
               runtime_container(container) for task in tasks)
    if not matches:
        for task in tasks:
            actual = task.get("Spec", {}).get("ContainerSpec") or {}
            keys = sorted(key for key in set(container) | set(actual)
                          if container.get(key) != actual.get(key))
            image_digests = {}
            if "Image" in keys:
                for name, values in (("service", container), ("task", actual)):
                    match = re.search(r"@?(sha256:[a-f0-9]{64})$", values.get("Image", ""))
                    image_digests[name] = match.group(1) if match else "not_immutable"
            print("TASK-CHECK: " + json.dumps({"different_fields": keys,
                  "state": task.get("Status", {}).get("State"),
                  "desired": task.get("DesiredState"), "image_digests": image_digests},
                  sort_keys=True), flush=True)
    return matches


def node_snapshot():
    ids = docker("node", "ls", "-q").decode().split()
    require(ids, "Fleet node snapshot unavailable")
    rows = json.loads(docker("node", "inspect", *ids))
    return {node["ID"]: (node["Version"]["Index"], node["Status"]["State"]) for node in rows}


def service_tasks(service):
    api = docker("version", "--format", "{{.Server.APIVersion}}").decode().strip()
    require(re.fullmatch(r"[0-9]+\.[0-9]+", api), "Invalid Docker API version")
    endpoint = "http://localhost/v" + api + "/tasks"
    filters = json.dumps({"service": [service["ID"]]})
    rows = json.loads(run(["curl", "--fail", "--silent", "--max-time", "30", "--unix-socket",
                           "/var/run/docker.sock", "--get", "--data-urlencode",
                           "filters=" + filters, endpoint], timeout=35))
    require(isinstance(rows, list) and all(task.get("ServiceID") == service["ID"] for task in rows),
            "Unexpected service task snapshot")
    return rows


def quiescent_spec(before):
    spec = copy.deepcopy(before["Spec"])
    require(spec.get("Mode") == {"Replicated": {"Replicas": 1}},
            "Larry2 must have exactly one replicated task")
    spec["Mode"]["Replicated"]["Replicas"] = 0
    return spec


OBSERVER_LIMITS = ["--network", "none", "--read-only", "--cap-drop", "ALL",
                   "--security-opt", "no-new-privileges", "--user", "0:0",
                   "--memory", "128m", "--cpus", "0.5", "--pids-limit", "64"]


def control_socket(image):
    # The SSH operator may use Docker but cannot stat root-owned Swarm paths.
    # Ask the existing daemon using narrow read-only socket-file mounts only.
    root = docker("info", "--format", "{{.DockerRootDir}}").decode().strip()
    require(root.startswith("/") and "\x00" not in root and "," not in root,
            "Docker root unavailable")
    script = ("import json,os,stat; s=os.stat('/control.sock'); "
              "assert stat.S_ISSOCK(s.st_mode); print(json.dumps([s.st_dev,s.st_ino]))")
    found = {}
    for socket in (root + "/swarm/control.sock", "/var/run/docker/swarm/control.sock",
                   "/run/docker/swarm/control.sock"):
        args = ["run", "--rm"] + OBSERVER_LIMITS + ["--mount",
                "type=bind,source=" + socket + ",target=/control.sock,readonly",
                "--entrypoint", "python", image, "-c", script]
        try:
            identity = json.loads(docker(*args, timeout=30))
        except (RuntimeError, ValueError):
            continue
        require(isinstance(identity, list) and len(identity) == 2 and
                all(type(value) is int and value >= 0 for value in identity),
                "Invalid socket metadata")
        found[tuple(identity)] = socket
    require(len(found) == 1, "Swarm local control socket unavailable or ambiguous")
    return next(iter(found.values()))


class Observer:
    """Read-only local RPC in a temporary restricted container, ACK before any CAS."""
    def __init__(self, binary, service_id, image):
        socket = control_socket(image)
        require(binary.is_absolute() and "," not in str(binary), "Invalid observer path")
        self.name = "larry2-sip-watch-" + uuid.uuid4().hex
        args = ["docker", "run", "--rm", "-i", "--name", self.name] + OBSERVER_LIMITS + [
            "--mount", "type=bind,source=" + socket + ",target=/control.sock,readonly",
            "--mount", "type=bind,source=" + str(binary) + ",target=/observer,readonly",
            "--entrypoint", "/observer", image, "/control.sock", service_id]
        self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)
        try:
            result = self.read(15)
            require(result == {"ok": True, "ready": True}, "Swarm watch not acknowledged")
            self.query("snapshot", 0)
        except Exception:
            self.close()
            raise

    def read(self, timeout):
        ready, _, _ = select.select([self.process.stdout], [], [], timeout)
        require(ready, "Swarm watch timed out")
        raw = self.process.stdout.readline(4096)
        require(raw and len(raw) < 4096, "Swarm watch disconnected")
        try:
            result = json.loads(raw)
        except ValueError:
            raise RuntimeError("Swarm watch response invalid")
        require(isinstance(result, dict) and set(result) <= {"ok", "ready", "stopped", "error"},
                "Swarm watch response invalid")
        failure = result.get("error", "unclassified")
        allowed = {"dial_unavailable", "watch_unavailable", "ack_unavailable", "observer_unavailable",
                   "snapshot_unavailable", "wrong_service", "unexpected_task", "orphaned_task",
                   "unconfirmed_removal", "observer_limit", "invalid_stream_version", "missing_object",
                   "node_change", "service_change", "unexpected_object", "stream_lost", "service_not_stopped"}
        require(result.get("ok") is True,
                "Swarm watch refused: " + (failure if failure in allowed else "unclassified"))
        return result

    def query(self, command, version):
        require(self.process.poll() is None, "Swarm watch disconnected")
        self.process.stdin.write(json.dumps({"command": command, "version": version}).encode() + b"\n")
        self.process.stdin.flush()
        return self.read(12)

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process.stdin.close()
        self.process.stdout.close()
        # Only this invocation's named temporary observer is cleaned up.
        try:
            docker("rm", "-f", self.name, timeout=15)
        except RuntimeError:
            pass  # --rm may have already removed it.


def wait_stopped(spec, observer, others, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = inspect_service()
        require(current["Spec"] == spec, "External change during Larry2 quiescence")
        # Ordered Watch events retain terminal evidence even after task reaping,
        # and reject node liveness transitions throughout the subscribed window.
        tasks = service_tasks(current)
        stopped = all(task.get("Status", {}).get("State") in
                      ("shutdown", "complete", "failed", "rejected", "remove") for task in tasks)
        running = any(task.get("DesiredState") == "running" for task in tasks)
        if stopped and not running:
            # A zero-spec no-op CAS is an ordered store fence after this snapshot.
            # It proves delivery of earlier GC and node transitions even when
            # Swarm batch/follower Watch messages have no commit version.
            observer.query("snapshot", 0)
            update(current, spec)
            fenced = inspect_service()
            require(fenced["Spec"] == spec and
                    fenced["Version"]["Index"] > current["Version"]["Index"],
                    "Shutdown fence was not acknowledged")
            proof = observer.query("stopped", fenced["Version"]["Index"])
            if proof.get("stopped") is True:
                require(other_versions() == others, "Other services changed during quiescence")
                return fenced
        time.sleep(3)
    raise RuntimeError("Larry2 old task did not confirm shutdown")


def require_idle(raw):
    counts = json.loads(raw)
    require(isinstance(counts, dict) and set(counts) ==
            {"open_tasks", "pending_approvals", "retryable_outbox", "consent_automations"},
            "Invalid work counts")
    require(all(type(value) is int and value >= 0 for value in counts.values()),
            "Invalid work count values")
    print("WORK: " + json.dumps(counts, sort_keys=True), flush=True)
    require(not any(counts.values()), "Unfinished Larry2 work requires settling on the original version")


def recover(before, candidate, old_build, others, quiescent=None):
    deadline = time.monotonic() + 360
    while time.monotonic() < deadline:
        current = inspect_service()
        state = (current.get("UpdateStatus") or {}).get("State", "")
        require(current["Spec"] in (before["Spec"], candidate, quiescent),
                "External service change; refusing to overwrite it during recovery")
        if (current["Spec"] == before["Spec"] and
                current["Version"]["Index"] > before["Version"]["Index"] and
                state in ("", "completed", "rollback_completed") and
                tasks_ready(current) and healthy(old_build)):
            print("RECOVERED: original Larry2 image, environment, mounts and health")
            return
        if (state == "rollback_started" or
                (current["Spec"] == before["Spec"] and
                 current["Version"]["Index"] > before["Version"]["Index"] and
                 state in ("", "updating", "completed", "rollback_completed"))):
            # Let an accepted recovery converge instead of resetting its monitor.
            time.sleep(5)
            continue
        try:
            # Also CAS a no-op baseline: it prevents a delayed original write winning later.
            update(current, before["Spec"])
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(5)
    raise RuntimeError("Larry2 recovery could not be verified; operator inspection required")


def materialize(kind, name, value, digest):
    names = docker(kind, "ls", "--filter", "name=" + name, "--format", "{{.Name}}")
    if name in names.decode().splitlines():
        rows = json.loads(docker(kind, "inspect", name))
        require(len(rows) == 1 and rows[0]["Spec"]["Name"] == name,
                "Unexpected named resource")
        labels = rows[0]["Spec"].get("Labels") or {}
        require(labels.get("hl.larry2.sip.sha256") == digest, "Existing resource differs")
        if kind == "config":
            require(base64.b64decode(rows[0]["Spec"]["Data"]) == value, "Shim content differs")
        return rows[0]["ID"]
    return docker(kind, "create", "--label", "hl.org=larry2", "--label",
                  "hl.larry2.sip.sha256=" + digest, name, "-", data=value).decode().strip()


def main(payload_path):
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    for key in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        os.environ.pop(key, None)
    payload = json.loads(Path(payload_path).read_text())
    required = {"candidate", "expected", "build_sha", "sops_age_key", "shim_sha", "observer_sha", "mode"}
    require(isinstance(payload, dict) and set(payload) == required, "Invalid payload keys")
    require(all(isinstance(value, str) for value in payload.values()), "Invalid payload types")
    require(payload["mode"] in ("preflight", "deploy"), "Invalid rollout mode")
    require(all(re.fullmatch(IMAGE_RE, payload[key]) for key in ("candidate", "expected")),
            "Immutable image references required")
    require(re.fullmatch(r"[a-f0-9]{40}", payload["build_sha"]), "Full build SHA required")
    require(payload["sops_age_key"].startswith("AGE-SECRET-KEY-"), "Age identity required")
    directory = Path(payload_path).parent
    shim = (directory / "hl-entry.sh").read_bytes()
    require(hashlib.sha256(shim).hexdigest() == payload["shim_sha"], "Shim fingerprint differs")
    require(b"phone_sip_webhook_secret:HL_PHONE_SIP_WEBHOOK_SECRET" in shim,
            "Shim lacks SIP secret delivery")
    binary = directory / "larry2-watch"
    require(hashlib.sha256(binary.read_bytes()).hexdigest() == payload["observer_sha"],
            "Observer fingerprint differs")
    before = inspect_service()
    container = before["Spec"]["TaskTemplate"]["ContainerSpec"]
    require(container["Image"] == payload["expected"], "Larry2 image changed")
    others = other_versions()
    for image in (payload["expected"], payload["candidate"]):
        docker("pull", image, timeout=180)
    def image_build(image):
        rows = json.loads(docker("image", "inspect", image))
        values = env_map(rows[0]["Config"])
        return values.get("HL_BUILD_SHA", "")
    old_build = image_build(payload["expected"])
    require(re.fullmatch(r"[a-f0-9]{40}", old_build), "Baseline provenance unavailable")
    require(image_build(payload["candidate"]) == payload["build_sha"], "Candidate provenance differs")
    require(healthy(old_build), "Baseline is not healthy")
    require(tasks_ready(before), "Baseline task is not converged")
    secret_env = dict(os.environ, SOPS_AGE_KEY=payload["sops_age_key"])
    plain = run(["sops", "--decrypt", "--input-type", "dotenv", "--output-type", "dotenv",
                 str(directory / "secrets.enc")], env=secret_env)
    secrets = {}
    for line in plain.decode().splitlines():
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(sep and key not in secrets, "Invalid encrypted secret document")
        secrets[key] = value
    pw, signing = secrets.get("pg_password", ""), secrets.get(SECRET_TARGET, "")
    require(pw and re.fullmatch(r"whsec_[A-Za-z0-9+/=_-]+", signing), "Required secret unavailable")
    values = env_map(container)
    require(values.get("HL_PG_DBNAME") == "hl_larry2" and values.get("HL_PG_USER") == "larry2",
            "Database scope differs")
    pgkeys = ("HL_PG_HOST", "HL_PG_PORT", "HL_PG_DBNAME", "HL_PG_USER")
    require(all(values.get(key) for key in pgkeys), "Incomplete live database coordinates")
    db_env = dict(os.environ, HL_PG_PASSWORD=pw,
                  PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=10000")
    argv = ["run", "--rm", "--memory", "768m", "--cpus", "1", "--network", "hl-data",
            "-e", "HL_PG_PASSWORD", "-e", "PGOPTIONS"]
    for key in pgkeys:
        argv += ["-e", key + "=" + values[key]]
    print("PHASE: read-only candidate db-state", flush=True)
    state = parse_state(docker(*(argv + [payload["candidate"], "db-state"]),
                               env=db_env, timeout=180))
    print("PHASE: read-only candidate db-check", flush=True)
    docker(*(argv + [payload["candidate"], "db-check"]), env=db_env, timeout=180)
    print("PREFLIGHT: " + json.dumps(state, sort_keys=True))
    probe = argv + ["--entrypoint", "python", payload["candidate"], "-c", WORK_PROBE]
    require_idle(docker(*probe, env=db_env, timeout=180))
    require(inspect_service() == before and other_versions() == others,
            "Service state changed during preflight")
    observer = Observer(binary, before["ID"], payload["expected"])
    if payload["mode"] == "preflight":
        observer.close()
        print("PASS: Larry2 schema compatible; no service update")
        return
    try:
        deploy(before, payload, others, old_build, signing, shim, probe, db_env, observer)
    finally:
        observer.close()


def deploy(before, payload, others, old_build, signing, shim, probe, db_env, observer):
    secret_digest = hashlib.sha256(signing.encode()).hexdigest()
    secret_id = materialize("secret", "larry2_" + SECRET_TARGET, signing.encode(), secret_digest)
    config_name = "larry2_sip_entry_" + payload["shim_sha"][:12]
    config_id = materialize("config", config_name, shim, payload["shim_sha"])
    candidate = patch_spec(before["Spec"], payload["candidate"], secret_id, config_id, config_name)
    quiescent = quiescent_spec(before)
    nodes = node_snapshot()
    running = [task for task in service_tasks(before) if task.get("DesiredState") == "running"]
    require(len(running) == 1 and tasks_ready(before), "Baseline task is not converged")
    require(all(nodes.get(task.get("NodeID"), (None, None))[1] == "ready" for task in running),
            "Baseline task node is not ready")
    require(inspect_service() == before and other_versions() == others, "State changed before update")
    try:
        update(before, quiescent)
        stopped = wait_stopped(quiescent, observer, others)
        print("PHASE: Larry2 stopped; repeat read-only unfinished-work check", flush=True)
        require_idle(docker(*probe, env=db_env, timeout=180))
        stopped = wait_stopped(quiescent, observer, others)
        require(inspect_service() == stopped and other_versions() == others,
                "Service state changed before candidate start")
        update(stopped, candidate)
        require(wait_ready(candidate, payload["build_sha"], others, stopped["Version"]["Index"]),
                "Candidate convergence failed")
        require(request("/webhook/live_sip", data=b"{}")[0] == 401, "Unsigned callback was not refused")
        event_id, stamp = "whmsg_" + uuid.uuid4().hex, str(int(time.time()))
        key = base64.b64decode(signing[len("whsec_"):], validate=True)
        signature = base64.b64encode(hmac.new(key, (event_id + "." + stamp + ".{}").encode(),
                                              hashlib.sha256).digest()).decode()
        status, _ = request("/webhook/live_sip", data=b"{}", headers={
            "Content-Type": "application/json", "webhook-id": event_id,
            "webhook-timestamp": stamp, "webhook-signature": "v1," + signature,
        })
        require(status == 422, "Signed callback did not reach schema validation")
        require(inspect_service()["Spec"] == candidate and other_versions() == others,
                "Final service scope differs")
        print("PASS: Larry2 build " + payload["build_sha"] +
              "; SIP enabled, signature gate verified, other service versions unchanged")
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        recover(before, candidate, old_build, others, quiescent)
        raise


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:  # noqa: BLE001 - sanitized process boundary, never prints private values
        # No command output, payload, service env, signatures or secret values in logs.
        print("FAILED: " + (str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__),
              file=sys.stderr)
        sys.exit(1)
