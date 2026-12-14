"""Tests for lightweight flet stub enabling unmodified upstream optional_features."""

from __future__ import annotations

import sys
import unittest

from ndlocr_gpui_bridge.flet_stub import ensure_flet_stub


class TestFletStub(unittest.TestCase):
    def test_upstream_optional_features_load_without_flet(self) -> None:
        ensure_flet_stub()
        self.assertIn("flet", sys.modules)

        from optional_features import load_optional_features

        features = load_optional_features()
        self.assertIsNotNone(features.table_structure)
        feature = features.table_structure.create_feature()
        self.assertIn("table_structure", feature.default_config())


if __name__ == "__main__":
    unittest.main()
