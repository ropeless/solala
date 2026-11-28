"""
SunSpec model definitions and register access layouts used by the Modbus controller.

MODELS maps each SunSpec model ID to it's named register definitions. Register
addresses are relative to the start of each model (counting from one). Each definition
specifies the register's data type, optional scaling, write permissions, and constraints.
"""

from collections.abc import Iterator, Mapping

from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import NEXT_SF as _NEXT_SF, \
    uint32, \
    MODBUS_MODEL, str2, uint64, scaled_uint32
from solala.delegates.power_controller.modbus_power_controller.modbus_register_access import RegisterAccess, str16, \
    str8, uint16, scaled_uint16, \
    scaled_int16
from solala.registers.register_constraint import (
    NON_NEGATIVE_INTEGER, NON_NEGATIVE_NUMBER, PERCENTAGE, SIGNED_PERCENTAGE, enum_ints_coded,
)

MPPT_MODEL: MODBUS_MODEL = 160  # special model with variable number of registers

_TMP_SF = 36  # Model 101

_WMax_SF = 23  # Model 121

_WMaxLimPct_SF = 24  # Model 123

_WChaMax_SF = 19  # Model 124
_WChaDisChaGra_SF = 20  # Model 124
_MinRsvPct_SF = 22  # Model 124
_ChaState_SF = 23  # Model 124
_InOutWRte_SF = 26  # Model 124

_DCW_SF = 5  # Model 160
_DCWH_SF = 6  # Model 160

_W_SF = 23  # Model 201
_TotWh_SF = 55  # Model 201

_CONN_CHOICES = {'disconnect': 0, 'connect': 1}
_WMAX_LIM_ENA_CHOICES = {'limit disabled': 0, 'limit enabled': 1}
_STOR_CTL_MOD_CHOICES = {'no limits': 0, 'charge limit': 1, 'discharge limit': 2, 'both limits': 3}
_CHA_GRI_SET_CHOICES = {'PV charging': 0, 'grid charging allowed': 1}


MODELS: Mapping[MODBUS_MODEL, dict[str, RegisterAccess]] = {

    # The special zero model, where registers addresses are in Modicon (40xxx) format.
    0: {
        'SID': str2(40001),  # expect 'SunS'
    },

    # Common
    1: {
        'manufacturer': str16(3),
        'name': str16(19),
        'software_version': str8(43),
        'serial_number': str16(51),
        'device_id': uint16(67),
    },

    # Inverter
    101: {
        'W': scaled_int16(15, _NEXT_SF),
        'HZ': scaled_uint16(17, _NEXT_SF),
        'DCW': scaled_int16(32, _NEXT_SF),
        'TmpCab': scaled_int16(34, _TMP_SF),  # Temperature in Celsius
    },

    # Inverter Nameplate
    120: {
        'WRtg': scaled_uint16(4, _NEXT_SF),  # Inverter maximum output power
    },

    # Inverter Settings
    121: {
        'WMax': scaled_uint16(3, _WMax_SF),  # Inverter maximum output power
    },

    # Inverter Status
    122: {
        'PVConn': uint16(3),
        'StorConn': uint16(4),
        'ECPConn': uint16(5),
        'ActWh': uint64(6),
        'StActCtl': uint32(36),
        'Tms': uint32(42),
    },

    # Inverter Control
    123: {
        'Conn_WinTms': uint16(3, writable=(NON_NEGATIVE_INTEGER,)),
        'Conn_RvrtTms': uint16(4, writable=(NON_NEGATIVE_INTEGER,)),
        'Conn': uint16(5, writable=(enum_ints_coded(_CONN_CHOICES),)),
        'WMaxLimPct': scaled_uint16(6, _WMaxLimPct_SF, writable=(PERCENTAGE,)),
        'WMaxLimPct_WinTms': uint16(7, writable=(NON_NEGATIVE_INTEGER,)),
        'WMaxLimPct_RvrtTms': uint16(8, writable=(NON_NEGATIVE_INTEGER,)),
        'WMaxLimPct_RmpTms': uint16(9, writable=(NON_NEGATIVE_INTEGER,)),
        'WMaxLim_Ena': uint16(10, writable=(enum_ints_coded(_WMAX_LIM_ENA_CHOICES),)),
    },

    # Storage Control
    124: {
        'WchaMax': scaled_uint16(3, _WChaMax_SF, writable=(NON_NEGATIVE_NUMBER,)),
        'WchaGra': scaled_uint16(4, _WChaDisChaGra_SF, writable=(NON_NEGATIVE_NUMBER,)),
        'WdisChaGra': scaled_uint16(5, _WChaDisChaGra_SF, writable=(NON_NEGATIVE_NUMBER,)),
        'StorCtl_Mod': uint16(6, writable=(enum_ints_coded(_STOR_CTL_MOD_CHOICES),)),
        'MinRsvPct': scaled_uint16(8, _MinRsvPct_SF, writable=(PERCENTAGE,)),
        'ChaState': scaled_uint16(9, _ChaState_SF),
        'OutWRte': scaled_int16(13, _InOutWRte_SF, writable=(SIGNED_PERCENTAGE,)),
        'InWRte': scaled_int16(14, _InOutWRte_SF, writable=(SIGNED_PERCENTAGE,)),
        'ChaGriSet': uint16(18, writable=(enum_ints_coded(_CHA_GRI_SET_CHOICES),)),
    },

    # Smart Meter
    201: {
        'W': scaled_int16(19, _W_SF),
        'Hz': scaled_int16(17, _NEXT_SF),
        'TotWhExp': scaled_uint32(39, _TotWh_SF),
        'TotWhImp': scaled_uint32(47, _TotWh_SF),
    },

    # MPPT common
    MPPT_MODEL: {
        'N': uint16(9),
    },
}


def mppt_modules(number_of_modules: int) -> Iterator[tuple[str, RegisterAccess]]:
    """
    Generate register definitions for the MPPT modules in a device.

    Each module occupies a 20-register block in the MPPT model.

    Args:
        number_of_modules: Number of MPPT modules (as reported by the device).

    Yields:
        Pairs (register_name, access) definitions for each module.
    """
    for i in range(number_of_modules):
        module_id = i + 1
        module_offset = i * 20
        yield f'module/{module_id}/ID', uint16(11 + module_offset)
        yield f'module/{module_id}/IDStr', str8(12 + module_offset),
        yield f'module/{module_id}/DCW', scaled_uint16(22 + module_offset, _DCW_SF)
        yield f'module/{module_id}/DCWH', scaled_uint32(23 + module_offset, _DCWH_SF)
        yield f'module/{module_id}/Tms', uint32(25 + module_offset)
