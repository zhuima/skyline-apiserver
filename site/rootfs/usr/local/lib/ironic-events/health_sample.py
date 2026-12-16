"""Summarize live Redfish health from fixed, read-only resources."""

import math
import re


RESOURCES = (
    ('system', '/redfish/v1/Systems/1'),
    ('power', '/redfish/v1/Chassis/1/Power'),
    ('thermal', '/redfish/v1/Chassis/1/Thermal'),
)
HEALTH = {'ok': 'OK', 'warning': 'Warning', 'critical': 'Critical'}
HEALTH_RANK = {'Unknown': 0, 'OK': 1, 'Warning': 2, 'Critical': 3}
STATES = {value.casefold(): value for value in (
    'Enabled', 'Disabled', 'StandbyOffline', 'StandbySpare', 'InTest', 'Starting',
    'Absent', 'UnavailableOffline', 'Deferring', 'Quiesced', 'Updating',
)}
MODES = {value.casefold(): value for value in (
    'Failover', 'N+m', 'NotRedundant', 'Sharing', 'Sparing',
)}
OFFLINE = {'Disabled', 'StandbyOffline', 'UnavailableOffline'}
SLOT_LABEL = re.compile(r'(?:psu[-_ ]?|power supply[-_ ]?)([0-9]{1,4})', re.IGNORECASE)


def obj(value):
    return value if isinstance(value, dict) else {}


def entries(value):
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def choice(value, options):
    return options.get(value.strip().casefold(), 'Unknown') if isinstance(value, str) else 'Unknown'


def number(value):
    if type(value) is int and abs(value) <= 2**53 - 1:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def status(resource):
    return obj(resource.get('Status'))


def reported_health(flags):
    return max(
        (choice(flags.get(key), HEALTH) for key in ('Health', 'HealthRollup')),
        key=HEALTH_RANK.__getitem__,
    )


def slot(supply):
    location = obj(obj(supply.get('Location')).get('PartLocation'))
    for label in (supply.get('Name'), location.get('ServiceLabel')):
        if isinstance(label, str):
            match = SLOT_LABEL.fullmatch(label.strip())
            if match and int(match.group(1)) > 0:
                return int(match.group(1))
    ordinal = location.get('LocationOrdinalValue')
    if type(ordinal) is int and 0 < ordinal < 10000:
        return ordinal
    # MemberId is an array identifier and can be zero-based on the BMC.
    return None


def power_supplies(power):
    result = []
    for supply in entries(power.get('PowerSupplies')):
        supply_slot = slot(supply)
        if supply_slot is None:
            continue
        flags = status(supply)
        watts = number(supply.get('LastPowerOutputWatts'))
        if watts is None:
            watts = number(supply.get('PowerOutputWatts'))
        result.append({
            'slot': supply_slot,
            'state': choice(flags.get('State'), STATES),
            'health': reported_health(flags),
            'volts': number(supply.get('LineInputVoltage')),
            'watts': watts,
            'capacity': number(supply.get('PowerCapacityWatts')),
        })
    return sorted(result, key=lambda supply: supply['slot'])


def power_redundancy(power):
    groups = entries(power.get('Redundancy')) or entries(power.get('PowerSupplyRedundancy'))
    reported = [reported_health(status(group)) for group in groups]
    health = max(reported, key=HEALTH_RANK.__getitem__, default='Unknown')
    if health == 'OK' and 'Unknown' in reported:
        health = 'Unknown'
    modes = {choice(group.get('Mode'), MODES) for group in groups} - {'Unknown'}
    mode = next(iter(modes)) if len(modes) == 1 else 'Mixed' if modes else 'Unknown'
    return health, mode


def redundancy_limits(power):
    groups = power.get('Redundancy')
    first = obj(groups[0]) if isinstance(groups, list) and groups else {}
    limits = []
    for key in ('MinNumNeeded', 'MaxNumSupported'):
        value = first.get(key)
        limits.append(value if type(value) is int and value > 0 else None)
    return limits


def sensors(resources, reading_key=None):
    counts = {'ok': 0, 'total': 0, 'bad': 0}
    readings = []
    for sensor in entries(resources):
        flags = status(sensor)
        state = choice(flags.get('State'), STATES)
        if state == 'Absent':
            continue
        health = reported_health(flags)
        if state in OFFLINE and health not in ('Critical', 'Warning'):
            continue
        counts['total'] += 1
        if health in ('Critical', 'Warning'):
            counts['bad'] += 1
        if state in OFFLINE:
            continue
        if health == 'OK':
            counts['ok'] += 1
        if reading_key:
            reading = number(sensor.get(reading_key))
            if reading is not None:
                readings.append(reading)
    return counts, max(readings, default=None)


def sample(get):
    """Return canonical health data, retaining the other regions when a read fails."""
    data = {}
    failed = []
    for area, path in RESOURCES:
        try:
            response = get(path)
        except Exception:
            response = None
        if not isinstance(response, dict) or 'error' in response:
            failed.append(area)
            response = {}
        data[area] = response
    system = data['system']
    power = data['power']
    thermal = data['thermal']
    system_status = status(system)
    redundancy, mode = power_redundancy(power)
    min_needed, max_supported = redundancy_limits(power)
    fans, _ = sensors(thermal.get('Fans'))
    temperatures, max_temp = sensors(thermal.get('Temperatures'), 'ReadingCelsius')
    return {
        'system': choice(system_status.get('Health'), HEALTH),
        'rollup': choice(system_status.get('HealthRollup'), HEALTH),
        'cpu': reported_health(status(obj(system.get('ProcessorSummary')))),
        'memory': reported_health(status(obj(system.get('MemorySummary')))),
        'psus': power_supplies(power),
        'redundancy': redundancy,
        'redundancy_mode': mode,
        'min_needed': min_needed,
        'max_supported': max_supported,
        'fans': fans,
        'temperatures': temperatures,
        'max_temp': max_temp,
        'failed': failed,
    }
