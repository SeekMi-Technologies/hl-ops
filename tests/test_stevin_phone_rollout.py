"""Scope guards for the production config and number-routing transition."""
import copy
import importlib.util
import json
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / ".github/scripts/stevin-phone-rollout.py"
spec = importlib.util.spec_from_file_location("transition", path)
transition = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transition)


def service_spec():
    return {"Name": "larry2_core", "UpdateConfig": {"Order": "stop-first"},
            "TaskTemplate": {"ContainerSpec": {
                "Image": "immutable-current-image", "Command": ["/entry"],
                "Env": ["HL_PHONE_SIP_ENABLED=true", "HL_PHONE_ASSISTANT_NAME=Larry",
                        "HL_REALTIME_VOICE=cedar", "HL_PHONE_SIP_URI=keep", "KEEP=unchanged"],
                "Secrets": [{"SecretID": "existing-sip-secret"}],
                "Configs": [{"ConfigID": "versioned-sip-shim"}],
                "Mounts": [{"Target": "/preserve"}],
            }}, "Labels": {"routing": "keep"}, "Mode": {"Replicated": {"Replicas": 1}}}


class TransitionContracts(unittest.TestCase):
    def test_acme_placement_repair_preserves_capability_constraints_and_other_fields(self):
        spec=service_spec()
        spec['Name']='acme_core'
        spec['TaskTemplate']['Placement']={'Constraints':['node.role==worker','node.labels.landlock==true']}
        spec['UpdateConfig']['Order']='start-first'
        spec['RollbackConfig']={'Order':'start-first','FailureAction':'pause'}
        before=copy.deepcopy(spec)
        candidate=transition.pin_acme_for_repair(spec,'healthy-node')
        self.assertEqual(spec,before)
        self.assertEqual(candidate['TaskTemplate']['Placement']['Constraints'],[
            'node.role==worker','node.hostname==healthy-node','node.labels.landlock==true'])
        self.assertEqual(candidate['UpdateConfig']['Order'],'stop-first')
        self.assertEqual(candidate['RollbackConfig']['Order'],'stop-first')
        self.assertEqual(transition.pin_acme_for_repair(candidate,'healthy-node'),candidate)
        candidate['TaskTemplate']['Placement']=before['TaskTemplate']['Placement']
        candidate['UpdateConfig']=before['UpdateConfig']
        candidate['RollbackConfig']=before['RollbackConfig']
        self.assertEqual(candidate,before)
        with self.assertRaises(RuntimeError):
            transition.pin_acme_for_repair(transition.pin_acme_for_repair(spec,'healthy-node'),'other-node')

    def test_acme_task_guard_queries_the_acme_service_instead_of_larry2(self):
        spec=service_spec()
        spec['Name']='acme_core'
        service={'ID':'acme-id','Spec':spec}
        task={'ServiceID':'acme-id','DesiredState':'running','Status':{'State':'running'},
              'Spec':{'ContainerSpec':copy.deepcopy(spec['TaskTemplate']['ContainerSpec'])}}
        queried=[]
        def read(current):
            queried.append(current['ID'])
            return [task]
        control=SimpleNamespace(service_tasks=read,runtime_container=lambda x:x)
        self.assertTrue(transition.acme_tasks_ready(control,service))
        self.assertEqual(queried,['acme-id'])
        task['ServiceID']='larry2-id'
        self.assertFalse(transition.acme_tasks_ready(control,service))

    def test_acme_signing_repair_preserves_every_other_service_field(self):
        before=service_spec()
        before['Name']='acme_core'
        before['TaskTemplate']['ContainerSpec']['Secrets'].append({
            'SecretID':'old-signing-id','SecretName':'acme_phone_sip_webhook_secret',
            'File':{'Name':'phone_sip_webhook_secret','UID':'0','GID':'0','Mode':292}})
        original=copy.deepcopy(before)
        updated=transition.replace_acme_signing_mount(before,'new-id','acme_phone_sip_webhook_secret_repair')
        self.assertEqual(before,original)
        restored=transition.replace_acme_signing_mount(updated,'old-signing-id','acme_phone_sip_webhook_secret')
        self.assertEqual(restored,before)
        with self.assertRaises(RuntimeError):
            transition.replace_acme_signing_mount(service_spec(),'new-id','acme_phone_sip_webhook_secret')
        with self.assertRaises(RuntimeError):
            transition.replace_acme_signing_mount(before,'new-id','larry1_phone_sip_webhook_secret')

    def test_voice_patch_keeps_image_sip_mounts_secrets_and_all_other_settings(self):
        old = service_spec()
        before = copy.deepcopy(old)
        candidate = transition.patch_voice(old)
        self.assertEqual(old, before)
        restored = copy.deepcopy(candidate)
        restored["TaskTemplate"]["ContainerSpec"]["Env"] = old["TaskTemplate"]["ContainerSpec"]["Env"]
        self.assertEqual(restored, old)
        env = dict(item.split("=", 1) for item in candidate["TaskTemplate"]["ContainerSpec"]["Env"])
        self.assertEqual(env["HL_PHONE_ASSISTANT_NAME"], "Stevin")
        self.assertEqual(env["HL_REALTIME_VOICE"], "cedar")
        self.assertEqual(env["HL_PHONE_SIP_URI"], "keep")
        self.assertEqual(transition.patch_voice(candidate), candidate)

    def test_wrong_service_start_first_missing_sip_and_duplicate_env_refused(self):
        for kind in ("service", "order", "sip", "duplicate"):
            old = service_spec()
            if kind == "service":
                old["Name"] = "acme_core"
            elif kind == "order":
                old["UpdateConfig"]["Order"] = "start-first"
            elif kind == "sip":
                old["TaskTemplate"]["ContainerSpec"]["Env"][0] = "HL_PHONE_SIP_ENABLED=false"
            else:
                old["TaskTemplate"]["ContainerSpec"]["Env"].append("KEEP=duplicate")
            with self.assertRaises(RuntimeError):
                transition.patch_voice(old)

    def test_twilio_can_only_change_reviewed_us_number_voice_route(self):
        with patch.object(transition.urllib.request, "urlopen") as request:
            for changes in ({"VoiceUrl": "https://unrelated.example"}, {"SmsUrl": "change"},
                            {"VoiceUrl": transition.NEW_URL, "VoiceMethod": "GET"}):
                with self.assertRaises(RuntimeError):
                    transition.twilio("private-token", changes)
            request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
