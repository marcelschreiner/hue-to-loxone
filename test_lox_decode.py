"""Unit tests for lox_decode (run with: python -m unittest -v)"""
# pylint: disable=missing-function-docstring

import unittest

from lox_decode import (OFF, Capabilities, Target, adapt, changed_keys, decode,
                        merge, minimal_payload, mirek_to_xy, rgb_to_xy, to_payload,
                        xy_to_mirek, zigbee_messages)

GAMUT_C = ((0.6915, 0.3083), (0.17, 0.7), (0.1532, 0.0475))
WHITE_AMBIANCE = Capabilities(color=False, mirek_min=153, mirek_max=454)
WHITE_ONLY = Capabilities(color=False, color_temperature=False)
ON_OFF = Capabilities(dimming=False, color=False, color_temperature=False)
COLOR = Capabilities(gamut=GAMUT_C)


class TestOff(unittest.TestCase):
    """Value 0 and 'brightness 0' variants"""

    def test_zero_is_off(self):
        for value_type in (None, "rgb", "tunable", "dim", "onoff"):
            self.assertEqual(decode(0, value_type), OFF)

    def test_tunable_brightness_zero_is_off(self):
        self.assertEqual(decode(200_002_700), OFF)

    def test_negative_rejected(self):
        with self.assertRaises(ValueError):
            decode(-1)


class TestDim(unittest.TestCase):
    """Plain dimming values"""

    def test_dim_range(self):
        self.assertEqual(decode(1), Target(on=True, brightness=1.0))
        self.assertEqual(decode(100), Target(on=True, brightness=100.0))

    def test_dim_type_rejects_above_100(self):
        with self.assertRaises(ValueError):
            decode(101, "dim")

    def test_onoff_type(self):
        self.assertEqual(decode(1, "onoff"), Target(on=True))
        self.assertEqual(decode(100050000, "onoff"), Target(on=True))


class TestTunable(unittest.TestCase):
    """Lumitech values"""

    def test_brightness_and_kelvin(self):
        target = decode(200_502_700)
        self.assertEqual(target, Target(on=True, brightness=50.0, mirek=370))

    def test_full_brightness_cold(self):
        self.assertEqual(decode(201_006_500), Target(on=True, brightness=100.0, mirek=154))

    def test_missing_kelvin_rejected(self):
        # Division by zero in the PicoC script, a clean error here
        with self.assertRaises(ValueError):
            decode(200_500_000)

    def test_brightness_above_100_rejected(self):
        with self.assertRaises(ValueError):
            decode(201_012_700)

    def test_tunable_type_rejects_small_values(self):
        with self.assertRaises(ValueError):
            decode(50, "tunable")

    def test_rgb_type_accepts_tunable(self):
        self.assertEqual(decode(200_502_700, "rgb").mirek, 370)


class TestRgb(unittest.TestCase):
    """BBBGGGRRR values"""

    def test_white_is_near_white_point(self):
        # The Philips wide gamut matrix maps white to ~(0.3227, 0.3290)
        target = decode(100_100_100)
        self.assertEqual(target.brightness, 100.0)
        self.assertAlmostEqual(target.xy[0], 0.3227, delta=0.002)
        self.assertAlmostEqual(target.xy[1], 0.3290, delta=0.002)

    def test_brightness_is_largest_channel(self):
        self.assertEqual(decode(20_080_040).brightness, 80.0)

    def test_pure_colors(self):
        red = rgb_to_xy(100, 0, 0)
        green = rgb_to_xy(0, 100, 0)
        blue = rgb_to_xy(0, 0, 100)
        self.assertGreater(red[0], 0.65)
        self.assertGreater(green[1], 0.65)
        self.assertLess(blue[1], 0.1)

    def test_same_ratio_same_color(self):
        self.assertEqual(decode(50_050_050).xy, decode(100_100_100).xy)

    def test_channel_above_100_rejected(self):
        with self.assertRaises(ValueError):
            decode(101)  # without type: RGB with red=101
        with self.assertRaises(ValueError):
            decode(150_000_000)


class TestAmbiguity(unittest.TestCase):
    """1-100 is dim without type, pure red with type rgb"""

    def test_without_type_is_dim(self):
        self.assertEqual(decode(50), Target(on=True, brightness=50.0))

    def test_rgb_type_is_red(self):
        target = decode(50, "rgb")
        self.assertEqual(target.brightness, 50.0)
        self.assertEqual(target.xy, rgb_to_xy(100, 0, 0))

    def test_above_100_without_type_is_rgb(self):
        self.assertIsNotNone(decode(1000).xy)  # green 1

    def test_unknown_type(self):
        with self.assertRaises(ValueError):
            decode(5, "blink")


class TestAdapt(unittest.TestCase):
    """Fitting targets to light capabilities"""

    def test_rgb_on_white_ambiance_becomes_ct(self):
        target = adapt(decode(100_100_100), WHITE_AMBIANCE)
        self.assertIsNone(target.xy)
        self.assertTrue(150 <= target.mirek <= 170)  # ~6500 K
        warm = adapt(decode(10_050_100), WHITE_AMBIANCE)  # orange-ish
        self.assertGreater(warm.mirek, 300)

    def test_rgb_on_dim_only_keeps_brightness(self):
        self.assertEqual(adapt(decode(20_080_040), WHITE_ONLY),
                         Target(on=True, brightness=80.0))

    def test_onoff_light_drops_brightness(self):
        self.assertEqual(adapt(decode(50), ON_OFF), Target(on=True))

    def test_mirek_clamped(self):
        target = adapt(Target(on=True, mirek=500), WHITE_AMBIANCE)
        self.assertEqual(target.mirek, 454)

    def test_min_dim_level(self):
        caps = Capabilities(min_dim_level=2.5)
        self.assertEqual(adapt(decode(1), caps).brightness, 2.5)

    def test_xy_clipped_to_gamut(self):
        inside = (0.3127, 0.329)
        self.assertEqual(adapt(Target(on=True, xy=inside), COLOR).xy, inside)
        clipped = adapt(Target(on=True, xy=(0.75, 0.25)), COLOR).xy
        self.assertNotEqual(clipped, (0.75, 0.25))
        self.assertLess(clipped[0], 0.7)

    def test_ct_on_color_only_becomes_xy(self):
        caps = Capabilities(color_temperature=False)
        target = adapt(decode(201_002_700), caps)
        self.assertIsNone(target.mirek)
        self.assertIsNotNone(target.xy)

    def test_no_convert_only_drops(self):
        self.assertEqual(adapt(decode(100_100_100), WHITE_AMBIANCE, convert=False),
                         Target(on=True, brightness=100.0))

    def test_off_untouched(self):
        self.assertEqual(adapt(OFF, ON_OFF), OFF)


class TestConversions(unittest.TestCase):
    """Color math helpers"""

    def test_mirek_roundtrip(self):
        for mirek in (154, 250, 370, 454):
            self.assertAlmostEqual(xy_to_mirek(*mirek_to_xy(mirek)), mirek, delta=8)


def matches(target, state):
    return not changed_keys(target, state)


class TestMatches(unittest.TestCase):
    """Is a light already in the wanted state?"""

    def test_off(self):
        self.assertTrue(matches(OFF, Target(on=False, brightness=50.0)))
        self.assertFalse(matches(OFF, Target(on=True)))

    def test_brightness_tolerance(self):
        target = Target(on=True, brightness=50.0)
        self.assertTrue(matches(target, Target(on=True, brightness=51.2)))
        self.assertFalse(matches(target, Target(on=True, brightness=55.0)))
        self.assertFalse(matches(target, Target(on=False, brightness=50.0)))

    def test_color(self):
        target = Target(on=True, brightness=80.0, xy=(0.5, 0.4))
        self.assertTrue(matches(target, Target(on=True, brightness=80.0, xy=(0.503, 0.401))))
        self.assertFalse(matches(target, Target(on=True, brightness=80.0, xy=(0.4, 0.4))))

    def test_mirek_missing_in_xy_mode(self):
        target = Target(on=True, mirek=300)
        self.assertFalse(matches(target, Target(on=True, xy=(0.45, 0.41))))
        self.assertTrue(matches(target, Target(on=True, mirek=303)))


class TestChangedKeys(unittest.TestCase):
    """Which attributes (Zigbee messages) are needed"""

    def test_keys(self):
        state = Target(on=False, brightness=20.0, mirek=370)
        self.assertEqual(changed_keys(Target(on=True, brightness=50.0, mirek=370), state),
                         {"on", "dimming"})
        self.assertEqual(changed_keys(Target(on=True, xy=(0.6, 0.3)), state), {"on", "color"})


class TestPayload(unittest.TestCase):
    """Hue API v2 request bodies"""

    def test_off(self):
        self.assertEqual(to_payload(OFF, 1000),
                         {"on": {"on": False}, "dynamics": {"duration": 1000}})

    def test_color(self):
        payload = to_payload(Target(on=True, brightness=50.0, xy=(0.3, 0.3)), 0)
        self.assertEqual(payload, {"on": {"on": True}, "dimming": {"brightness": 50.0},
                                   "color": {"xy": {"x": 0.3, "y": 0.3}}})

    def test_ct(self):
        payload = to_payload(Target(on=True, mirek=370), 400)
        self.assertEqual(payload["color_temperature"], {"mirek": 370})

    def test_only_keys(self):
        payload = to_payload(Target(on=True, brightness=50.0, mirek=370), 400, {"dimming"})
        self.assertEqual(payload, {"dimming": {"brightness": 50.0}, "dynamics": {"duration": 400}})


ON_50_WARM = Target(on=True, brightness=50.0, mirek=370)


class TestMinimalPayload(unittest.TestCase):
    """Only send the attributes (Zigbee messages) that are needed"""

    def test_nothing_if_state_matches(self):
        self.assertIsNone(minimal_payload(ON_50_WARM, ON_50_WARM, 1000))
        self.assertIsNone(minimal_payload(OFF, Target(on=False, brightness=80.0), 1000))

    def test_no_on_for_light_that_is_on(self):
        state = Target(on=True, brightness=20.0, mirek=370)
        self.assertEqual(minimal_payload(ON_50_WARM, state, 1000),
                         {"dimming": {"brightness": 50.0}, "dynamics": {"duration": 1000}})

    def test_only_on_if_light_remembers_the_rest(self):
        state = Target(on=False, brightness=50.0, mirek=370)
        self.assertEqual(minimal_payload(ON_50_WARM, state, 0), {"on": {"on": True}})

    def test_off_is_one_message(self):
        payload = minimal_payload(OFF, ON_50_WARM, 1000)
        self.assertEqual(payload, {"on": {"on": False}, "dynamics": {"duration": 1000}})
        self.assertEqual(zigbee_messages(payload), 1)

    def test_color_change_only(self):
        target = Target(on=True, brightness=50.0, xy=(0.6, 0.3))
        state = Target(on=True, brightness=50.0, xy=(0.3, 0.3))
        self.assertEqual(minimal_payload(target, state, 0), {"color": {"xy": {"x": 0.6, "y": 0.3}}})

    def test_full_sends_everything(self):
        payload = minimal_payload(ON_50_WARM, ON_50_WARM, 1000, full=True)
        self.assertEqual(payload, to_payload(ON_50_WARM, 1000))
        self.assertEqual(zigbee_messages(payload), 3)

    def test_exact_sends_small_changes(self):
        state = Target(on=True, brightness=98.0)
        target = Target(on=True, brightness=99.0)
        self.assertIsNone(minimal_payload(target, state, 0))
        self.assertEqual(minimal_payload(target, state, 0, exact=True),
                         {"dimming": {"brightness": 99.0}})

    def test_merge_keeps_what_was_not_sent(self):
        self.assertEqual(merge(OFF, ON_50_WARM), Target(on=False, brightness=50.0, mirek=370))
        color = merge(Target(on=True, xy=(0.6, 0.3)), ON_50_WARM)
        self.assertEqual(color, Target(on=True, brightness=50.0, xy=(0.6, 0.3)))


if __name__ == "__main__":
    unittest.main()
