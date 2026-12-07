from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from core.eia import EIAIndexError, fetch_index, load_index


class EIAKeyTest(TestCase):
    def test_project_env_fallback_and_exported_key_precedence(self):
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text('export EIA_API_KEY="test-file-key" # comment\n')
            with (
                patch("core.eia.ENV_FILE", env_file),
                patch("core.eia.INDEX_FILE", Path(directory) / "file-key.csv"),
                patch.dict("os.environ", {"EIA_API_KEY": ""}),
                patch("core.eia.requests.get") as request,
            ):
                request.return_value.json.return_value = {
                    "response": {"data": [{"period": "2026-01", "value": "3.226"}]},
                }
                fetch_index()
                self.assertEqual(request.call_args.kwargs["params"]["api_key"], "test-file-key")
                with (
                    patch("core.eia.INDEX_FILE", Path(directory) / "exported-key.csv"),
                    patch.dict("os.environ", {"EIA_API_KEY": "test-exported-key"}),
                ):
                    fetch_index()
                self.assertEqual(request.call_args.kwargs["params"]["api_key"], "test-exported-key")

    def test_saved_rates_are_reused_without_an_api_request(self):
        with (
            TemporaryDirectory() as directory,
            patch("core.eia._fetch_monthly_prices", return_value={"2026-01": "3.226"}) as fetch,
        ):
            rate_file = Path(directory) / "data" / "diesel_index.csv"
            with patch("core.eia.INDEX_FILE", rate_file):
                self.assertIsNone(load_index())
                self.assertEqual(fetch_index(), {"2026-01": "3.226"})
                self.assertEqual(load_index(), {"2026-01": "3.226"})
                self.assertEqual(fetch_index(), {"2026-01": "3.226"})
                fetch.assert_called_once_with()
                rate_file.write_text("invalid\n")
                with self.assertRaises(EIAIndexError):
                    fetch_index()
                fetch.assert_called_once_with()
