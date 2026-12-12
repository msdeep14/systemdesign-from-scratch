import importlib
import os
from unittest.mock import patch

from django.test import SimpleTestCase

from bses import settings as bses_settings


class S3ClientConfigTests(SimpleTestCase):
    def test_s3_client_config_sets_max_pool_connections_when_enabled(self):
        with patch.dict(os.environ, {"USE_S3": "True"}, clear=False):
            reloaded = importlib.reload(bses_settings)
            try:
                self.assertEqual(reloaded.AWS_S3_CLIENT_CONFIG.max_pool_connections, 64)
            finally:
                importlib.reload(bses_settings)
