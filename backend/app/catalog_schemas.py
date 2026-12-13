from datetime import date
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, computed_field

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    limit: int
    offset: int


class NamedRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


class CatalogRecord(NamedRecord):
    slug: str


class CountryRead(NamedRecord):
    code: str

    @computed_field
    @property
    def slug(self) -> str:
        return self.code.lower()


class LeagueRead(CatalogRecord):
    sport_id: int
    country_id: int


class SeasonRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    league_id: int
    slug: str
    starts_on: date
    ends_on: date


class TeamRead(CatalogRecord):
    sport_id: int
    country_id: int
    kind: Literal["club", "national"]


class MembershipRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: str
    starts_on: date
    ends_on: date | None
    season_id: int | None


class TeamMemberRead(MembershipRead):
    starts_on: date | None = None
    person: CatalogRecord
    observed_on: date | None = None
    is_observation: bool = False


class CareerMembershipRead(MembershipRead):
    team: TeamRead


class PersonRead(CatalogRecord):
    memberships: Page[CareerMembershipRead]
