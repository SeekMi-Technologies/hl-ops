"""Deployment invariants and failed/uncertain write recovery, without a live daemon."""
import copy
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

_PATH = Path(__file__).resolve().parents[1] / ".github/scripts/deploy-larry2-sip-candidate.py"
_SPEC = importlib.util.spec_from_file_location("larry2_sip_candidate", _PATH)
rollout = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rollout)


def baseline():
    return {
        "ID": "service-id", "Version": {"Index": 10},
        "UpdateStatus": {"State": "completed"},
        "Spec": {
            "Name": "larry2_core", "Labels": {"routing": "preserve"},
            "Mode": {"Replicated": {"Replicas": 1}},
            "UpdateConfig": {"Order": "stop-first", "FailureAction": "rollback"},
            "TaskTemplate": {
                "Placement": {"Constraints": ["node.labels.landlock==true"]},
                "Resources": {"Limits": {"MemoryBytes": 1280 * 1024 * 1024}},
                "ContainerSpec": {
                    "Image": "old-image", "Command": [rollout.ENTRY_TARGET], "Args": ["hl", "run"],
                    "User": "1000", "Env": ["HL_PG_DBNAME=hl_larry2", "HL_PG_USER=larry2",
                                              "HL_PHONE_LIVE_ENABLED=true", "KEEP=value"],
                    "Configs": [{"ConfigID": "old-entry", "ConfigName": "old-entry",
                                 "File": {"Name": rollout.ENTRY_TARGET, "Mode": 0o555}},
                                {"ConfigID": "other", "File": {"Name": "/other"}}],
                    "Secrets": [{"SecretID": "old-pg", "File": {"Name": "pg_password"}}],
                    "Mounts": [{"Type": "bind", "Source": "/preserve", "Target": "/preserve"}],
                },
            },
        },
    }


class RolloutContracts(unittest.TestCase):
    def candidate(self, spec):
        return rollout.patch_spec(spec, "candidate-image", "new-secret", "new-shim", "new-shim")

    def test_failure_classification_never_prints_command_output_or_secret(self):
        result = subprocess.CompletedProcess([], 1, stdout=b"private-secret error=OperationalError",
                                             stderr=b"password authentication failed for private-user")
        with patch.object(rollout.subprocess, "run", return_value=result), \
                self.assertRaisesRegex(RuntimeError, r"exit=1, reason=database_authentication") as error:
            rollout.run(["docker", "run", "private-argument"])
        self.assertNotIn("private", str(error.exception))

    def test_only_approved_container_fields_change(self):
        old = baseline()["Spec"]
        original = copy.deepcopy(old)
        new = self.candidate(old)
        self.assertEqual(old, original)
        restored = copy.deepcopy(new)
        container = restored["TaskTemplate"]["ContainerSpec"]
        for key in ("Image", "Env", "Configs", "Secrets"):
            container[key] = old["TaskTemplate"]["ContainerSpec"][key]
        self.assertEqual(restored, old)
        self.assertEqual(new["TaskTemplate"]["ContainerSpec"]["Secrets"][0],
                         old["TaskTemplate"]["ContainerSpec"]["Secrets"][0])
        self.assertIn("KEEP=value", new["TaskTemplate"]["ContainerSpec"]["Env"])
        self.assertNotIn("HL_PHONE_SIP_WEBHOOK_SECRET", rollout.env_map(container))

    def test_wrong_service_database_or_entrypoint_refused(self):
        for field, value in (("Name", "larry1_core"), ("db", "HL_PG_DBNAME=hl_larry1"),
                             ("command", ["unexpected-entrypoint"])):
            old = baseline()["Spec"]
            container = old["TaskTemplate"]["ContainerSpec"]
            if field == "Name":
                old[field] = value
            elif field == "db":
                container["Env"][0] = value
            else:
                container["Command"] = value
            with self.assertRaises(RuntimeError):
                self.candidate(old)

    def test_plaintext_secret_and_duplicate_environment_refused(self):
        for value in ("HL_PHONE_SIP_WEBHOOK_SECRET=dummy", "KEEP=duplicate"):
            old = baseline()["Spec"]
            old["TaskTemplate"]["ContainerSpec"]["Env"].append(value)
            with self.assertRaises(RuntimeError):
                self.candidate(old)

    def test_existing_sip_mount_refused(self):
        old = baseline()["Spec"]
        old["TaskTemplate"]["ContainerSpec"]["Secrets"].append({
            "SecretID": "foreign", "File": {"Name": rollout.SECRET_TARGET}})
        with self.assertRaises(RuntimeError):
            self.candidate(old)

    def test_schema_requires_exact_zero_pending_head(self):
        good = b"applied=head1\nhead=head1\npending=0\ndowntime=0\nahead=\n"
        self.assertEqual(rollout.parse_state(good)["pending"], "0")
        for bad in (good.replace(b"pending=0", b"pending=1"),
                    good.replace(b"downtime=0", b"downtime=1"),
                    good.replace(b"applied=head1", b"applied=old"),
                    good.replace(b"ahead=", b"ahead=unexpected"), good + b"pending=0\n"):
            with self.assertRaises(RuntimeError):
                rollout.parse_state(bad)

    def test_unfinished_work_refuses_new_runtime_without_exposing_rows(self):
        good = {"open_tasks": 0, "pending_approvals": 0, "retryable_outbox": 0,
                "consent_automations": 0}
        rollout.require_idle(json.dumps(good).encode())
        for key in good:
            bad = dict(good, **{key: 1})
            with self.assertRaises(RuntimeError):
                rollout.require_idle(json.dumps(bad).encode())
        with self.assertRaises(RuntimeError):
            rollout.require_idle(b'{"open_tasks": 0}')

    def test_quiescence_changes_only_replica_count(self):
        before = baseline()
        stopped = rollout.quiescent_spec(before)
        self.assertEqual(stopped["Mode"], {"Replicated": {"Replicas": 0}})
        stopped["Mode"] = before["Spec"]["Mode"]
        self.assertEqual(stopped, before["Spec"])

    def test_quiescence_waits_for_old_task_acknowledged_shutdown(self):
        before = baseline()
        stopped = copy.deepcopy(before)
        stopped["Spec"] = rollout.quiescent_spec(before)
        rows = [[{"Status": {"State": "failed"}, "DesiredState": "remove"},
                 {"Status": {"State": "running"}, "DesiredState": "remove"}],
                [{"Status": {"State": "failed"}, "DesiredState": "remove"},
                 {"Status": {"State": "shutdown"}, "DesiredState": "remove"}]]
        def advance(service, spec):
            stopped["Version"]["Index"] += 1
        with patch.object(rollout, "inspect_service", side_effect=lambda:copy.deepcopy(stopped)), \
                patch.object(rollout, "update", side_effect=advance), \
                patch.object(rollout, "service_tasks", side_effect=rows), \
                patch.object(rollout, "other_versions", return_value={}), \
                patch.object(rollout.time, "sleep"):
            self.assertEqual(rollout.wait_stopped(stopped["Spec"], Mock(query=Mock(return_value={"ok":True,"stopped":True})), {}), stopped)

    def test_reaped_tasks_require_positive_continuous_watch_proof(self):
        stopped = baseline()
        stopped["Spec"] = rollout.quiescent_spec(stopped)
        observer = Mock(query=Mock(side_effect=[{"ok":True}, {"ok":True}, {"ok":True}, {"ok":True,"stopped":True}]))
        def advance(service, spec):
            stopped["Version"]["Index"] += 1
        with patch.object(rollout, "inspect_service", side_effect=lambda:copy.deepcopy(stopped)), \
                patch.object(rollout, "update", side_effect=advance), \
                patch.object(rollout, "service_tasks", return_value=[]), \
                patch.object(rollout, "other_versions", return_value={}), \
                patch.object(rollout.time, "sleep") as sleep:
            self.assertEqual(rollout.wait_stopped(stopped["Spec"], observer, {}), stopped)
            sleep.assert_called_once()
        observer.query.side_effect = RuntimeError("Swarm watch disconnected")
        with patch.object(rollout, "inspect_service", side_effect=lambda:copy.deepcopy(stopped)), \
                patch.object(rollout, "update", side_effect=advance), \
                patch.object(rollout, "service_tasks", return_value=[]), \
                self.assertRaisesRegex(RuntimeError,"disconnected"):
            rollout.wait_stopped(stopped["Spec"], observer, {})

    def test_control_socket_is_a_narrow_readonly_mount_with_root_access(self):
        identity = json.dumps([1,2]).encode()
        with patch.object(rollout,"docker",side_effect=[b"/docker-root\n",identity,identity,identity]) as call:
            socket = rollout.control_socket("pinned-baseline-image")
        self.assertEqual(socket,"/run/docker/swarm/control.sock")
        for args in call.call_args_list[1:]:
            values=args.args
            self.assertIn("none",values)
            self.assertIn("--read-only",values)
            self.assertIn("ALL",values)
            self.assertIn("no-new-privileges",values)
            self.assertIn("0:0",values)
            self.assertIn("pinned-baseline-image",values)
            mount=values[values.index("--mount")+1]
            self.assertTrue(mount.endswith("/control.sock,target=/control.sock,readonly"))

    def test_missing_or_ambiguous_control_sockets_refuse(self):
        for result in ([RuntimeError("not available")]*3,
                       [b"[1,2]",b"[2,3]",b"[1,2]"]):
            with patch.object(rollout,"docker",side_effect=[b"/docker-root\n"]+result), \
                    self.assertRaisesRegex(RuntimeError,"unavailable or ambiguous"):
                rollout.control_socket("pinned-baseline-image")

    def test_candidate_scaled_from_zero_accepts_nil_status_only_after_real_convergence(self):
        before = baseline()
        current = copy.deepcopy(before)
        current["Version"]["Index"] += 1
        current["Spec"] = self.candidate(before["Spec"])
        current.pop("UpdateStatus")
        with patch.object(rollout, "inspect_service", return_value=current), \
                patch.object(rollout, "tasks_ready", side_effect=[False, True]), \
                patch.object(rollout, "healthy", return_value=True), \
                patch.object(rollout, "other_versions", return_value={}), \
                patch.object(rollout.time, "sleep"):
            self.assertTrue(rollout.wait_ready(current["Spec"], "new-build", {}, 10))

    def test_uncertain_uncommitted_write_is_neutralized_with_baseline_cas(self):
        before = baseline()
        recovered = copy.deepcopy(before)
        recovered["Version"]["Index"] += 1
        recovered.pop("UpdateStatus")
        candidate = self.candidate(before["Spec"])
        with patch.object(rollout, "inspect_service", side_effect=[before, recovered]), \
                patch.object(rollout, "update") as update, \
                patch.object(rollout, "tasks_ready", return_value=True), \
                patch.object(rollout, "healthy", return_value=True), \
                patch.object(rollout.time, "sleep"):
            rollout.recover(before, candidate, "old-build", {})
        update.assert_called_once_with(before, before["Spec"])

    def test_recovery_waits_for_running_baseline_tasks(self):
        before = baseline()
        recovered = copy.deepcopy(before)
        recovered["Version"]["Index"] += 1
        recovered.pop("UpdateStatus")
        with patch.object(rollout, "inspect_service", return_value=recovered), \
                patch.object(rollout, "update") as update, \
                patch.object(rollout, "tasks_ready", side_effect=[False, True]), \
                patch.object(rollout, "healthy", return_value=True), \
                patch.object(rollout.time, "sleep"):
            rollout.recover(before, self.candidate(before["Spec"]), "old-build", {})
        update.assert_not_called()

    def test_task_convergence_requires_all_running_tasks_use_expected_spec(self):
        before = baseline()
        task = {"ServiceID": before["ID"], "DesiredState": "running",
                "Status": {"State": "running"}, "Spec": before["Spec"]["TaskTemplate"]}
        with patch.object(rollout, "docker", side_effect=[b"task-id\n", json.dumps([task]).encode()]):
            self.assertTrue(rollout.tasks_ready(before))
        task["Status"]["State"] = "starting"
        with patch.object(rollout, "docker", side_effect=[b"task-id\n", json.dumps([task]).encode()]):
            self.assertFalse(rollout.tasks_ready(before))

    def test_daemon_defaults_are_equivalent_without_ignoring_runtime_changes(self):
        before = baseline()["Spec"]["TaskTemplate"]["ContainerSpec"]
        actual = copy.deepcopy(before)
        actual.update(StopGracePeriod=10_000_000_000, DNSConfig={"Nameservers": [], "Search": []})
        self.assertEqual(rollout.runtime_container(before), rollout.runtime_container(actual))
        for grace in (0, 20_000_000_000):
            actual["StopGracePeriod"] = grace
            self.assertNotEqual(rollout.runtime_container(before), rollout.runtime_container(actual))
        actual["StopGracePeriod"] = 10_000_000_000
        actual["DNSConfig"] = {"Nameservers": ["192.0.2.1"]}
        self.assertNotEqual(rollout.runtime_container(before), rollout.runtime_container(actual))

    def test_recovery_never_clobbers_external_writer(self):
        before = baseline()
        external = copy.deepcopy(before)
        external["Spec"]["Labels"]["external"] = "writer"
        with patch.object(rollout, "inspect_service", return_value=external), \
                patch.object(rollout, "update") as update, self.assertRaises(RuntimeError):
            rollout.recover(before, self.candidate(before["Spec"]), "old-build", {})
        update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
