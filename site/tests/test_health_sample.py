import json
import unittest

from health_sample import sample


SYSTEM = '/redfish/v1/Systems/1'
POWER = '/redfish/v1/Chassis/1/Power'
THERMAL = '/redfish/v1/Chassis/1/Thermal'


class Fixture:
    def __init__(self, resources):
        self.resources = resources
        self.calls = []

    def get(self, path):
        self.calls.append(path)
        value = self.resources[path]
        if isinstance(value, Exception):
            raise value
        return value


def sensor(health=None, state='Enabled', **fields):
    return {'Status': {'Health': health, 'State': state}, **fields}


class HealthSampleTests(unittest.TestCase):
    def test_reads_known_resources_and_normalizes_health_and_power(self):
        get = Fixture({
            SYSTEM: {
                'Status': {'Health': 'Critical'},
                'ProcessorSummary': {'Status': {'HealthRollup': 'OK'}},
                'MemorySummary': {'Status': {'Health': 'ok'}},
                'Chassis': [{'@odata.id': 'https://redfish.invalid/foreign'}],
            },
            POWER: {
                'PowerSupplies': [
                    sensor('OK', Name='Power Supply 2', MemberId='1', LineInputVoltage=227.5,
                           LastPowerOutputWatts=0, PowerOutputWatts=77, PowerCapacityWatts=750),
                    sensor(None, 'Absent', Name='Power Supply 1', MemberId='0'),
                ],
                'Redundancy': [sensor('OK', Mode='N+m', MinNumNeeded=1, MaxNumSupported=3)],
            },
            THERMAL: {
                'Fans': [sensor('OK') for _ in range(24)],
                'Temperatures': [sensor('OK', ReadingCelsius=34)] * 39 + [sensor('OK', ReadingCelsius=47)],
            },
        })

        result = sample(get.get)

        self.assertEqual(get.calls, [SYSTEM, POWER, THERMAL])
        self.assertEqual(result, {
            'system': 'Critical', 'rollup': 'Unknown', 'cpu': 'OK', 'memory': 'OK',
            'psus': [
                {'slot': 1, 'state': 'Absent', 'health': 'Unknown',
                 'volts': None, 'watts': None, 'capacity': None},
                {'slot': 2, 'state': 'Enabled', 'health': 'OK',
                 'volts': 227.5, 'watts': 0, 'capacity': 750},
            ],
            'redundancy': 'OK', 'redundancy_mode': 'N+m',
            'min_needed': 1, 'max_supported': 3,
            'fans': {'ok': 24, 'total': 24, 'bad': 0},
            'temperatures': {'ok': 40, 'total': 40, 'bad': 0},
            'max_temp': 47,
            'failed': [],
        })

    def test_power_failure_does_not_hide_system_or_temperature(self):
        get = Fixture({
            SYSTEM: {'Status': {'Health': 'OK', 'HealthRollup': 'Warning'}},
            POWER: RuntimeError('private management response'),
            THERMAL: {'Temperatures': [sensor('OK', ReadingCelsius=52.5)]},
        })

        result = sample(get.get)

        self.assertEqual(get.calls, [SYSTEM, POWER, THERMAL])
        self.assertEqual(result['failed'], ['power'])
        self.assertEqual((result['system'], result['rollup']), ('OK', 'Warning'))
        self.assertEqual(result['psus'], [])
        self.assertEqual(result['redundancy'], 'Unknown')
        self.assertEqual(result['max_temp'], 52.5)
        self.assertNotIn('private management response', json.dumps(result))

    def test_non_object_and_redfish_error_responses_are_failed_regions(self):
        get = Fixture({
            SYSTEM: None,
            POWER: {'error': {'message': 'sensitive controller failure'}},
            THERMAL: ['unexpected list'],
        })

        result = sample(get.get)

        self.assertEqual(result['failed'], ['system', 'power', 'thermal'])
        self.assertEqual(result['system'], 'Unknown')
        self.assertEqual(result['temperatures'], {'ok': 0, 'total': 0, 'bad': 0})

    def test_does_not_count_absent_or_guess_the_health_of_unknown_sensors(self):
        get = Fixture({
            SYSTEM: {},
            POWER: {},
            THERMAL: {
                'Fans': [sensor('OK'), sensor('Warning'), sensor(), sensor('OK', 'Absent')],
                'Temperatures': [
                    sensor('OK', ReadingCelsius=29.5),
                    sensor('Critical', ReadingCelsius=51),
                    sensor(None, ReadingCelsius=53),
                    sensor('OK', 'Absent', ReadingCelsius=100),
                    sensor('OK', 'Disabled', ReadingCelsius=99),
                ],
            },
        })

        result = sample(get.get)

        self.assertEqual(result['fans'], {'ok': 1, 'total': 3, 'bad': 1})
        self.assertEqual(result['temperatures'], {'ok': 1, 'total': 3, 'bad': 1})
        self.assertEqual(result['max_temp'], 53)

    def test_rejects_untrusted_text_and_invalid_numbers(self):
        text = 'fixture raw response that would expose management data'
        get = Fixture({
            SYSTEM: {'Status': {'Health': text, 'HealthRollup': text},
                     'ProcessorSummary': {'Status': text}},
            POWER: {
                'PowerSupplies': [
                    sensor(text, text, Name='Power Supply 9', MemberId='9', LineInputVoltage=True,
                           LastPowerOutputWatts=float('inf'), PowerOutputWatts=120, PowerCapacityWatts=text),
                    sensor('OK', MemberId=text, Name=text),
                ],
                'Redundancy': [sensor(text, Mode=text)],
            },
            THERMAL: {'Temperatures': [sensor(text, ReadingCelsius=float('nan'))]},
        })

        result = sample(get.get)

        self.assertNotIn(text, json.dumps(result, allow_nan=False))
        self.assertEqual(result['psus'], [{
            'slot': 9, 'state': 'Unknown', 'health': 'Unknown',
            'volts': None, 'watts': 120, 'capacity': None,
        }])
        self.assertEqual(result['redundancy_mode'], 'Unknown')
        self.assertIsNone(result['max_temp'])

    def test_uses_physical_slot_and_reports_multiple_redundancy_modes(self):
        get = Fixture({
            SYSTEM: {},
            POWER: {
                'PowerSupplies': [sensor('OK', MemberId='PSU1',
                                         Location={'PartLocation': {'LocationOrdinalValue': 5}})],
                'Redundancy': [sensor('OK', Mode='Sharing'), sensor('Warning', Mode='Failover')],
            },
            THERMAL: {},
        })

        result = sample(get.get)

        self.assertEqual(result['psus'][0]['slot'], 5)
        self.assertEqual(result['redundancy'], 'Warning')
        self.assertEqual(result['redundancy_mode'], 'Mixed')

    def test_prefers_displayed_supply_number_and_does_not_guess_from_member_id(self):
        get = Fixture({
            SYSTEM: {},
            POWER: {
                'PowerSupplies': [
                    sensor('OK', Name='Power Supply 3', MemberId='2'),
                    sensor('OK', Name='Unrecognized supply', MemberId='3'),
                    sensor('OK', MemberId='4', Location={'PartLocation': {'ServiceLabel': 'PSU5'}}),
                ],
            },
            THERMAL: {},
        })

        result = sample(get.get)

        self.assertEqual([supply['slot'] for supply in result['psus']], [3, 5])

    def test_redundancy_limits_only_use_positive_integers_from_first_group(self):
        for first in (None, {}, {'MinNumNeeded': 0, 'MaxNumSupported': -1},
                      {'MinNumNeeded': True, 'MaxNumSupported': 2.0}):
            with self.subTest(first=first):
                get = Fixture({
                    SYSTEM: {},
                    POWER: {'Redundancy': [first, {'MinNumNeeded': 1, 'MaxNumSupported': 3}]},
                    THERMAL: {},
                })

                result = sample(get.get)

                self.assertIsNone(result['min_needed'])
                self.assertIsNone(result['max_supported'])


if __name__ == '__main__':
    unittest.main()
