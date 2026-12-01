"""대시보드 쿼리가 네임스페이스 하나에 고정되지 않았는지 본다(EKS는 dev·prod 둘 다 쓴다)."""
import json
from pathlib import Path
import re
import unittest

FILES = Path(__file__).resolve().parents[2] / 'charts/ureka-observability/files'


class DashboardNamespaces(unittest.TestCase):
    def test_no_query_pins_one_namespace(self):
        for path in sorted(FILES.glob('*.json')):
            board = json.loads(path.read_text())
            for panel in board['panels']:
                for target in panel.get('targets', []):
                    self.assertIsNone(re.search(r'namespace=~?"[^"$]', target['expr']),
                                      f"{path.name} / {panel['title']}")

    def test_service_health_defaults_to_dev_and_prod(self):
        board = json.loads((FILES / 'service-health.json').read_text())
        variable = next(v for v in board['templating']['list'] if v['name'] == 'namespace')
        self.assertEqual(variable['allValue'], 'dev|prod')
        self.assertEqual(variable['current']['value'], '$__all')


if __name__ == '__main__':
    unittest.main()
