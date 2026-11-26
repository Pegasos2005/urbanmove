from pydantic import BaseModel, Field


class Location(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class ZoneBase(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    center: Location
    radius_m: int = Field(gt=0, le=10_000, description="Radio aproximado de la zona en metros")
    capacity: int = Field(ge=0, description="Número máximo de recursos aparcados")
    parking_allowed: bool = True
    active: bool = True


class ZoneCreate(ZoneBase):
    zone_id: str = Field(pattern=r"^[a-z0-9-]{2,50}$")


class ZoneUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    capacity: int | None = Field(default=None, ge=0)
    parking_allowed: bool | None = None
    active: bool | None = None


class Zone(ZoneCreate):
    pass
