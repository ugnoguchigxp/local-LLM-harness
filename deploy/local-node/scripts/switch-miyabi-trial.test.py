import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

spec=importlib.util.spec_from_file_location('switcher',Path(__file__).with_name('switch-miyabi-trial.py'))
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)

class SwitchTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.root=Path(self.tmp.name)/'runtime';self.drop=Path(self.tmp.name)/'system/unit.d/90-trial.conf'
  stage=self.root/'staged';stage.mkdir(parents=True)
  payload={n:n.encode() for n in ['miyabi_api.py','settings.json','90-miyabi-trial.conf','switch-miyabi-trial.py']}
  for n,b in payload.items():(stage/n).write_bytes(b)
  (stage/'manifest.json').write_text(json.dumps({'sha256':{n:hashlib.sha256(b).hexdigest() for n,b in payload.items()}}))
  self.calls=[]
  self.switch=module.Switcher(self.root,self.drop,lambda args,**kw:self.calls.append(args),lambda:{'status':'healthy','backend':module.MIYABI if self.drop.exists() else module.VOICEVOX})
 def test_activate_then_restore_only_changes_own_drop_in(self):
  original=self.drop.parent.parent/'voicevox.service';original.parent.mkdir(parents=True);original.write_text('original config')
  self.assertEqual(self.switch.activate()['backend'],module.MIYABI)
  self.assertTrue(self.drop.exists());self.assertEqual(original.read_text(),'original config')
  self.assertEqual(self.switch.restore()['backend'],module.VOICEVOX)
  self.assertFalse(self.drop.exists());self.assertEqual(original.read_text(),'original config')
  self.assertTrue(all(command in [['systemctl','daemon-reload'],['systemctl','restart','voicevox-tts.service']] for command in self.calls))
 def test_activation_failure_automatically_restores_voicevox(self):
  calls=[]
  def restart(backend):
   calls.append(backend)
   if backend==module.MIYABI:raise RuntimeError('failed readiness')
   self.assertFalse(self.drop.exists());return {'backend':backend,'status':'healthy'}
  self.switch.restart=restart
  with self.assertRaisesRegex(RuntimeError,'original VOICEVOX restored'):self.switch.activate()
  self.assertEqual(calls,[module.MIYABI,module.VOICEVOX]);self.assertFalse(self.drop.exists())
 def test_foreign_override_is_preserved(self):
  self.drop.parent.mkdir(parents=True);self.drop.write_text('someone else')
  with self.assertRaisesRegex(RuntimeError,'different trial override'):self.switch.activate()
  self.assertEqual(self.drop.read_text(),'someone else');self.assertFalse(self.calls)
 def test_previous_trial_cannot_be_shadowed_after_a_rename(self):
  self.drop.parent.mkdir(parents=True)
  previous=self.drop.with_name('90-previous-trial.conf');previous.write_text('original')
  with self.assertRaisesRegex(RuntimeError,'different trial override'):self.switch.activate()
  self.assertEqual(previous.read_text(),'original');self.assertFalse(self.drop.exists());self.assertFalse(self.calls)
 def test_tampered_stage_is_rejected_before_service_change(self):
  (self.root/'staged/miyabi_api.py').write_text('changed')
  with self.assertRaisesRegex(RuntimeError,'checksum mismatch'):self.switch.activate()
  self.assertFalse(self.calls);self.assertFalse(self.drop.exists())

if __name__=='__main__':unittest.main()
