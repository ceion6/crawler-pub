from dataclasses import dataclass
from typing import Dict


@dataclass(frozen=True)
class JsonObservation:
    payload: Dict
    observed_at: str
