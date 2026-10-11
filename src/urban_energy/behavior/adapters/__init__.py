"""M3-owned data adapters: raw archives -> contract v0.1 BehaviorFrame.

Modules
-------
timegrid      interval-overlap resampling (energy-conserving, no categorical
              interpolation)
safe_json     depth/size-bounded JSON decoding for multi-layer CSV strings
activity_map  deterministic free-text -> activity_code mapper + coverage stats
trace         archived LLM trace CSV -> BehaviorSource (archived_trace)
hvac15min     984-household 15-minute dataset -> BehaviorSource
data_quality  missing/sentinel/zero-area detection with explicit policy
epw           EPW/TMY weather adapter (local standard time, hour 1..24)
crosswalk     one-shot legacy entity crosswalk build + verification
"""
from .timegrid import IntervalValue, resample_intervals
from .safe_json import SafeJsonError, parse_embedded_json
from .activity_map import ActivityMapper, MAPPER_VERSION
from .trace import ArchivedTraceSource, TraceAdapterConfig
from .hvac15min import Hvac15MinSource, Hvac15MinConfig
from .data_quality import DataQualityReport, audit_household_rows
from .epw import EpwFile, EpwWeatherPoint, parse_epw

__all__ = [
    "IntervalValue",
    "resample_intervals",
    "SafeJsonError",
    "parse_embedded_json",
    "ActivityMapper",
    "MAPPER_VERSION",
    "ArchivedTraceSource",
    "TraceAdapterConfig",
    "Hvac15MinSource",
    "Hvac15MinConfig",
    "DataQualityReport",
    "audit_household_rows",
    "EpwFile",
    "EpwWeatherPoint",
    "parse_epw",
]
