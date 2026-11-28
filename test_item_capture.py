import base64
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from PIL import Image
from services import take_item_screenshot


class ItemCaptureTests(unittest.TestCase):
    def test_incomplete_image_preserves_previous_file_and_cleans_up(self):
        driver = Mock()
        stage = object()
        driver.execute_script.side_effect = [
            stage,
            {"clip": {"x": 0, "y": 0, "width": 480, "height": 400, "scale": 1}, "dpr": 1.25},
            None,
        ]
        png = io.BytesIO()
        Image.new("RGB", (600, 53)).save(png, format="PNG")
        driver.execute_cdp_cmd.return_value = {"data": base64.b64encode(png.getvalue()).decode()}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "item.png")
            path.write_bytes(b"previous capture")
            log = Mock()
            self.assertFalse(take_item_screenshot(driver, 0, str(path), log, expected_title="Sudadera"))
            self.assertEqual(path.read_bytes(), b"previous capture")

        self.assertIn("Captura incompleta", log.call_args.args[0])
        driver.execute_script.assert_called_with("arguments[0].remove();", stage)


if __name__ == "__main__":
    unittest.main()
