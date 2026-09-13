"""Source-level checks; Windows executable/install and Qt tests remain required."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class DeliveryBrandingTest(unittest.TestCase):
    def test_binary_and_package_names_match(self) -> None:
        overrides = (ROOT / "custom/cmake/CustomOverrides.cmake").read_text(encoding="utf-8")
        workflow = (ROOT / ".github/workflows/flycam-windows.yml").read_text(encoding="utf-8")
        script = (ROOT / "custom/tools/build_windows.ps1").read_text(encoding="utf-8")
        self.assertIn('QGC_APP_NAME "FlyCam-Delivery"', overrides)
        self.assertIn('QGC_PACKAGE_NAME "kz.flycam.delivery"', overrides)
        self.assertIn("FlyCam-Delivery.exe", script)
        self.assertIn("FlyCam-Delivery-Installer-x64.exe", workflow)
        self.assertIn("name: FlyCam-Delivery-Windows-x64", workflow)

    def test_user_facing_branding_has_no_old_product_name(self) -> None:
        for path in (
            "custom/src/FlyCamSplashScreen.cc",
            "custom/src/FlyCamPlugin.cc",
            "custom/src/FlyViewCustomLayer.qml",
            "custom/src/DispatcherClient.cc",
            "custom/cmake/CustomOverrides.cmake",
            "custom/tools/build_windows.ps1",
            ".github/workflows/flycam-windows.yml",
            "dispatcher/web/index.html",
        ):
            with self.subTest(path=path):
                content = (ROOT / path).read_text(encoding="utf-8")
                self.assertIn("Delivery", content)
                self.assertNotIn("aeroscope", content.lower())
                self.assertNotIn("agroscope", content.lower())

    def test_splash_and_display_title_match(self) -> None:
        title = "FlyCam Delivery — Drone Delivery Platform"
        for path in ("custom/src/FlyCamSplashScreen.cc", "custom/src/FlyCamPlugin.cc"):
            self.assertIn(title, (ROOT / path).read_text(encoding="utf-8"))

    def test_installer_uses_original_flycam_icon(self) -> None:
        overrides = (ROOT / "custom/cmake/CustomOverrides.cmake").read_text(encoding="utf-8")
        installer = (ROOT / "cmake/install/CPack/CreateCPackNSIS.cmake").read_text(encoding="utf-8")
        self.assertIn("QGC_NSIS_USE_APP_ICON ON", overrides)
        self.assertIn('set(CPACK_NSIS_MUI_ICON "${QGC_WINDOWS_ICON_PATH}")', installer)
        self.assertIn("QGC_NSIS_HIDE_UPSTREAM_HEADER ON", overrides)


if __name__ == "__main__":
    unittest.main()
