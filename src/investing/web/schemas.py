"""Response models for the JSON API."""
from datetime import date
from typing import Any

from pydantic import BaseModel


class SeriesPoint(BaseModel):
    date: date
    value: float


class Series(BaseModel):
    name: str
    kind: str
    meta: dict[str, Any]
    count: int
    points: list[SeriesPoint]
