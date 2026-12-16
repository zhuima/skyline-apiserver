"""Read current power-related SDR values from the three approved BMCs."""

import subprocess


APPROVED_BMCS = frozenset(('198.51.100.12', '198.51.100.13', '198.51.100.14'))
IPMITOOL = '/usr/bin/ipmitool'
TIMEOUT = 80
MAX_OUTPUT = 512 * 1024

# These are the observed sensor IDs for the approved NF5468M6 hosts.
REDUNDANCY_SENSOR = ('psu_redundant', '8ch')
SYSTEM_SENSOR = ('sys_health', 'c8h')
MISMATCH_SENSOR = ('psu_mismatch', '8bh')

REDUNDANCY_STATES = {
    'redundancy lost': 'lost',
    'fully redundant': 'restored',
    'redundancy restored': 'restored',
    'redundancy degraded': 'degraded',
    'redundancy degraded from fully redundant': 'degraded',
    'redundancy degraded from non-redundant': 'degraded',
}
SYSTEM_STATES = {
    'transition to critical from less severe': 'critical',
    'transition to critical from non-recoverable': 'critical',
    'transition to non-recoverable from less severe': 'critical',
    'transition to ok': 'ok',
    'ok': 'ok',
}
MISMATCH_STATES = {
    'power supply configuration error occured': 'asserted',
    'power supply configuration error occurred': 'asserted',
}


class IPMIHealthError(RuntimeError):
    """A fixed diagnostic suitable for reporting without credentials."""


def _readings(output):
    readings = {}
    for line in output.splitlines():
        fields = [part.strip().casefold() for part in line.split('|')]
        if len(fields) >= 5:
            name, number, state = fields[:3]
            values = tuple(value.strip() for value in '|'.join(fields[4:]).replace('|', ',').split(','))
            key = name, number
            reading = state, values
            if key not in readings:
                readings[key] = reading
            elif readings[key] != reading:
                readings[key] = None
    return readings


def _state(reading, states, empty='unknown'):
    if reading is None or reading[0] != 'ok':
        return 'unknown'
    values = tuple(value for value in reading[1] if value)
    if not values:
        return empty
    matches = {states.get(value, 'unknown') for value in values}
    return next(iter(matches)) if len(matches) == 1 else 'unknown'


def _disabled(reading):
    return reading in (('ns', ('disabled',)), ('ok', ('disabled',)))


def parse_sdr(output):
    """Interpret discrete values, never the SDR status column alone."""
    readings = _readings(output)
    present, disabled = [], []
    for slot in range(4):
        state = readings.get((f'psu{slot}_status', f'{0x87 + slot:02x}h'))
        if state is not None and state[0] == 'ok' and 'presence detected' in state[1]:
            present.append(slot)
            continue
        voltage = readings.get((f'psu{slot}_vin', f'{0x2a + slot:02x}h'))
        output_power = readings.get((f'psu{slot}_pout', f'{0x40 + slot:02x}h'))
        if _disabled(state) or (_disabled(voltage) and _disabled(output_power)):
            disabled.append(slot)
    return {
        'redundancy': _state(readings.get(REDUNDANCY_SENSOR), REDUNDANCY_STATES),
        'system': _state(readings.get(SYSTEM_SENSOR), SYSTEM_STATES),
        'mismatch': _state(readings.get(MISMATCH_SENSOR), MISMATCH_STATES, empty='not_asserted'),
        'present_slots': present,
        'disabled_slots': disabled,
    }


def fetch(ip, credentials):
    """Read SDRs with the approved command and normalize the health fields."""
    if not isinstance(ip, str) or ip not in APPROVED_BMCS:
        raise IPMIHealthError('BMC is outside the approved health targets')
    if not isinstance(credentials, dict):
        raise IPMIHealthError('IPMI credentials are invalid')
    username = credentials.get('username')
    password = credentials.get('password')
    if (not isinstance(username, str) or not 1 <= len(username) <= 64
            or username.startswith('-') or not username.isprintable()
            or not isinstance(password, str) or not password or '\x00' in password):
        raise IPMIHealthError('IPMI credentials are invalid')

    command = [IPMITOOL, '-I', 'lanplus', '-H', ip, '-U', username, '-E',
               '-N', '2', '-R', '1', 'sdr', 'elist', 'all']
    environment = {'LC_ALL': 'C', 'IPMI_PASSWORD': password}
    failure = None
    try:
        response = subprocess.run(command, env=environment, timeout=TIMEOUT,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, check=False)
    except subprocess.TimeoutExpired:
        failure = 'IPMI health query timed out'
    except (OSError, ValueError):
        failure = 'IPMI health query could not start'
    if failure:
        raise IPMIHealthError(failure)
    if response.returncode:
        raise IPMIHealthError('IPMI health query failed')
    if len(response.stdout) > MAX_OUTPUT or not response.stdout.strip():
        raise IPMIHealthError('IPMI health response is invalid')
    return parse_sdr(response.stdout.decode('utf-8', 'replace'))
