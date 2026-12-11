"""Input boundary for companion computers and simulators."""

from typing import Any, Protocol

from ..telemetry import VehicleKey


class SensorSummarySink(Protocol):
    def ingest(self, vehicle: VehicleKey, sensor_id: str, data: dict) -> dict:
        """Submit a normalized summary through the existing sensor registry."""
        ...


class SensorAdapter(Protocol):
    def normalize(self, sample: Any) -> dict:
        """Produce a sensor ingest frame in the receiver's clock domain."""
        ...
