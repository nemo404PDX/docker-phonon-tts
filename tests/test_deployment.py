import json
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which('docker'), 'Docker Compose is required')
class DeploymentTests(unittest.TestCase):
    def test_proxy_owns_only_public_local_port(self):
        config = json.loads(subprocess.check_output(
            ['docker', 'compose', 'config', '--format', 'json'], cwd=ROOT, text=True,
        ))
        services = config['services']
        self.assertIn('agent-tts', services)
        self.assertFalse(services['phonon'].get('ports'))
        self.assertEqual(services['agent-tts']['ports'][0]['host_ip'], '127.0.0.1')
        self.assertEqual(services['agent-tts']['ports'][0]['published'], '49114')
