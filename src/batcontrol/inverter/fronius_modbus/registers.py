"""Register offsets within the SunSpec storage control model (124).

Offsets count from the first data register, two registers after the model
header. Its address is read from the model chain, see sunspec.py.
"""

OFFSET_WCHAMAX = 0
OFFSET_STORCTL_MOD = 3
OFFSET_MIN_RSV_PCT = 5
OFFSET_CHASTATE = 6
OFFSET_CHAST = 9
OFFSET_OUTWRTE = 10
OFFSET_INWRTE = 11
OFFSET_RVRT_TMS = 13
OFFSET_CHAGRISET = 15
OFFSET_WCHAMAX_SF = 16
# Own scale factor of MinRsvPct; not ChaState_SF (issue #545)
OFFSET_MIN_RSV_PCT_SF = 19
OFFSET_CHASTATE_SF = 20
OFFSET_INOUTWRTE_SF = 23
