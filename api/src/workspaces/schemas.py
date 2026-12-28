import json
import re
from datetime import datetime
from enum import IntEnum, StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal, Optional, Self
from uuid import UUID

from fastapi import Form
from geoalchemy2 import Geometry
from pydantic import Strict, field_validator, model_validator
from shapely import is_valid_reason
from shapely.geometry import Polygon as ShapelyPolygon
from sqlalchemy import JSON as SAJson
from sqlalchemy import Boolean, Column, SmallInteger, TypeDecorator, Unicode
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from api.core.security import UserInfo


class IntEnumType(TypeDecorator):
    """Stores IntEnum as integer, returns as enum."""

    impl = SmallInteger
    cache_ok = True

    def __init__(self, enum_class):
        super().__init__()
        self.enum_class = enum_class

    def process_bind_param(self, value, dialect):
        if value is not None:
            return value.value if isinstance(value, self.enum_class) else value
        return value

    def process_result_value(self, value, dialect):
        if value is not None:
            return self.enum_class(value)
        return value


class StrEnumType(TypeDecorator):
    """Stores StrEnum as string, returns as enum."""

    impl = Unicode
    cache_ok = True

    def __init__(self, enum_class):
        super().__init__()
        self.enum_class = enum_class

    def process_bind_param(self, value, dialect):
        if value is not None:
            return value.value if isinstance(value, self.enum_class) else value
        return value

    def process_result_value(self, value, dialect):
        if value is not None:
            return self.enum_class(value)
        return value


class ExternalAppsDefinitionType(IntEnum):
    NONE = 0
    PUBLIC = 1
    PROJECT_GROUP = 2


class WorkspaceType(StrEnum):
    OSW = "osw"
    PATHWAYS = "pathways"
    FLEX = "flex"


class QuestDefinitionType(IntEnum):
    NONE = 0
    JSON = 1
    URL = 2


class QuestDefinitionTypeName(StrEnum):
    NONE = "NONE"
    JSON = "JSON"
    URL = "URL"


# @test: Test that this class matches the Alembic-defined database schema
# @test: Test that the foreign key references are correct and that the relationships are correctly defined
# @test: Test that any values from Python and properly serialized to the database and that any values from the database are properly deserialized to Python
# @test: Test that any serialization/deserialization doesn't lose any precision or data
class WorkspaceLongQuest(SQLModel, table=True):
    """Stores mobile app quest definitions for a workspace"""

    __tablename__ = "workspaces_long_quests"  # type: ignore[assignment]

    workspace_id: int = Field(foreign_key="workspaces.id", primary_key=True)
    type: QuestDefinitionType = Field(
        default=QuestDefinitionType.NONE,
        sa_column=Column(
            IntEnumType(QuestDefinitionType),
            nullable=False,
            default=QuestDefinitionType.NONE,
        ),
    )
    definition: Optional[str] = None
    url: Optional[str] = None

    modifiedAt: datetime = Field(
        sa_column=Column(nullable=False, default=datetime.now, onupdate=datetime.now)
    )
    modifiedBy: UUID
    modifiedByName: str


# @test: Test that this class matches the Alembic-defined database schema
# @test: Test that the foreign key references are correct and that the relationships are correctly defined
# @test: Test that any values from Python and properly serialized to the database and that any values from the database are properly deserialized to Python
# @test: Test that any serialization/deserialization doesn't lose any precision or data
class WorkspaceImagery(SQLModel, table=True):
    """Stores imagery list for a workspace"""

    __tablename__ = "workspaces_imagery"  # type: ignore[assignment]

    workspace_id: int = Field(foreign_key="workspaces.id", primary_key=True)
    definition: Optional[list[Any]] = Field(
        default=None, sa_column=Column(SAJson, nullable=False)
    )

    modifiedAt: datetime = Field(
        sa_column=Column(nullable=False, default=datetime.now, onupdate=datetime.now)
    )
    modifiedBy: UUID
    modifiedByName: str


class WorkspaceCreate(SQLModel):
    """Fields the client may supply when creating a workspace"""

    type: WorkspaceType
    title: str
    description: Optional[str] = None
    tdeiProjectGroupId: UUID
    tdeiRecordId: Optional[UUID] = None
    tdeiServiceId: Optional[UUID] = None
    tdeiMetadata: Optional[Any] = None

    def isTDEIDataset(self) -> bool:
        return self.tdeiRecordId is not None and self.tdeiProjectGroupId is not None

    def isTDEIOSWDataset(self) -> bool:
        return self.type == WorkspaceType.OSW and self.isTDEIDataset()

    def isTDEIPathwaysDataset(self) -> bool:
        return self.type == WorkspaceType.PATHWAYS and self.isTDEIDataset()


class WorkspaceNameCheck(SQLModel):
    """Fields used to check workspace-name availability within a project group."""

    title: str
    tdeiProjectGroupId: UUID


class WorkspaceNameCheckResponse(SQLModel):
    """Availability result for a workspace name within a project group."""

    available: bool


class WorkspaceCreateCheck(SQLModel):
    """Fields used to ask whether the user may create a workspace, before
    submitting the create form. Omit tdeiRecordId for a blank workspace."""

    type: WorkspaceType
    tdeiProjectGroupId: UUID
    tdeiRecordId: Optional[UUID] = None


class WorkspaceCreateCheckResponse(SQLModel):
    """Whether creating that workspace would be allowed, and why not."""

    canCreate: bool
    reason: Optional[str] = None


class WorkspaceCreateWithForm(WorkspaceCreate):
    """Fields the client may supply when creating a workspace via form"""

    def isTDEIDataset(self) -> bool:
        return self.tdeiProjectGroupId is not None

    def isTDEIOSWDataset(self) -> bool:
        return self.type == WorkspaceType.OSW and self.isTDEIDataset()

    def isTDEIPathwaysDataset(self) -> bool:
        return self.type == WorkspaceType.PATHWAYS and self.isTDEIDataset()

    @classmethod
    def as_form(
        cls,
        type: WorkspaceType = Form(...),
        title: str = Form(...),
        tdeiProjectGroupId: UUID = Form(...),
        description: Optional[str] = Form(None),
    ) -> "WorkspaceCreateWithForm":
        return cls(
            type=type,
            title=title,
            description=description,
            tdeiProjectGroupId=tdeiProjectGroupId,
        )


# GEOS validity reasons end with the location, e.g. "Self-intersection[0.5 0.5]".
_INVALID_REASON = re.compile(r"^(?P<reason>.*)\[(?P<x>\S+) (?P<y>\S+)\]$")


def _describe_invalid_polygon(reason: str) -> str:
    """A user-facing message for a GEOS validity reason."""
    match = _INVALID_REASON.match(reason)
    if match is None:
        return f"polygon is not valid: {reason}"
    where = f"({float(match['x']):.7f}, {float(match['y']):.7f})"
    if "self-intersection" in match["reason"].lower():
        return (
            f"polygon intersects itself at {where}; its edges must not cross "
            "or touch"
        )
    return f"polygon is not valid: {match['reason']} at {where}"


# A coordinate: a JSON number. Strict, so "1.5" and true are refused rather than
# silently coerced; ints are still accepted.
_Coordinate = Annotated[float, Strict()]


class OSMImportPolygon(SQLModel):
    """A GeoJSON Polygon geometry with a single ring, in WGS84 (lon, lat).

    Overpass's ``poly:`` filter takes one ring, so MultiPolygons and polygons
    with holes are refused. Positions may carry an altitude, which is dropped.

    There is deliberately no limit on the area yet: one will be set once
    regression testing shows how large an area Overpass handles.
    """

    type: Literal["Polygon"]
    coordinates: list[list[list[_Coordinate]]]

    @model_validator(mode="before")
    @classmethod
    def _check_type(cls, data: Any) -> Any:
        # Before the shape check, so a MultiPolygon gets a clear message rather
        # than a complaint about nesting depth.
        if isinstance(data, dict):
            kind = data.get("type")
            if kind == "MultiPolygon":
                raise ValueError("MultiPolygon is not supported; send one Polygon")
            if kind != "Polygon":
                raise ValueError(f"polygon type must be 'Polygon', got {kind!r}")
        return data

    @field_validator("coordinates")
    @classmethod
    def _check_coordinates(
        cls, coordinates: list[list[list[float]]]
    ) -> list[list[list[float]]]:
        if len(coordinates) != 1:
            raise ValueError(
                "polygon must have exactly one ring; holes are not supported"
            )
        (ring,) = coordinates
        if any(len(position) not in (2, 3) for position in ring):
            raise ValueError("polygon positions must be [longitude, latitude]")
        ring = [position[:2] for position in ring]
        if len(ring) < 4:
            raise ValueError("polygon ring needs at least 4 positions")
        if ring[0] != ring[-1]:
            raise ValueError(
                "polygon ring must be closed (first and last position equal)"
            )
        lons = [lon for lon, _ in ring]
        lats = [lat for _, lat in ring]
        if not all(-180 <= lon <= 180 for lon in lons):
            raise ValueError("polygon longitudes must be between -180 and 180")
        if not all(-90 <= lat <= 90 for lat in lats):
            raise ValueError("polygon latitudes must be between -90 and 90")
        # A ring this wide is almost always one that crosses the antimeridian
        # (e.g. 179.9 to -179.9), which Overpass would read as going the long
        # way round the globe.
        if max(lons) - min(lons) >= 180:
            raise ValueError(
                "polygons spanning 180 degrees of longitude or more, or crossing "
                "the antimeridian, are not supported"
            )
        shape = ShapelyPolygon(ring)
        # Every point on one line. Checked before validity, which reports this as
        # a self-intersection. The hull, not the polygon: a symmetric figure-eight's
        # two halves cancel out to an area of 0 too.
        if shape.convex_hull.area == 0:
            raise ValueError("polygon has no area")
        # A self-intersecting ring (a figure-eight, or a spike that doubles back)
        # would make Overpass select something other than what the user drew.
        if not shape.is_valid:
            raise ValueError(_describe_invalid_polygon(is_valid_reason(shape)))
        return [ring]


class WorkspaceCreateFromOSM(SQLModel):
    """Fields the client supplies to create an OSW workspace from the OSM data
    (sidewalks, crossings and kerbs) inside a polygon."""

    title: str
    description: Optional[str] = None
    tdeiProjectGroupId: UUID
    polygon: OSMImportPolygon
    """A GeoJSON Polygon (one ring, no holes) in WGS84."""

    def toWorkspaceCreate(self) -> "WorkspaceCreateForOSMImport":
        """The workspace to create, without the polygon, which goes to the importer."""
        return WorkspaceCreateForOSMImport(
            type=WorkspaceType.OSW,
            title=self.title,
            description=self.description,
            tdeiProjectGroupId=self.tdeiProjectGroupId,
        )


class WorkspaceCreateForOSMImport(WorkspaceCreate):
    """An OSW workspace that workspaces-importer fills from OSM. It has no TDEI
    dataset, but an import follows, so it starts with importStatus in-progress
    like the other imports (WorkspaceRepository.create)."""

    def isTDEIDataset(self) -> bool:
        return True


class WorkspacePatch(SQLModel):
    """Fields the client may supply when updating a workspace"""

    title: Optional[str] = None
    description: Optional[str] = None
    externalAppAccess: Optional[ExternalAppsDefinitionType] = None
    autoFlagReview: Optional[bool] = None
    overrideConflicts: Optional[bool] = None


class QuestSettingsPatch(SQLModel):
    """Fields the client may supply when saving long-form quest settings"""

    type: QuestDefinitionTypeName
    definition: Optional[str] = None
    url: Optional[str] = None

    @model_validator(mode="after")
    def validate_quest_settings(self) -> "QuestSettingsPatch":
        if self.type == QuestDefinitionTypeName.NONE:
            if self.definition:
                raise ValueError("'definition' field not allowed when type is NONE.")
            if self.url:
                raise ValueError("'url' field not allowed when type is NONE.")
        elif self.type == QuestDefinitionTypeName.JSON:
            if not self.definition:
                raise ValueError("'definition' is required when type is JSON.")
            if self.url:
                raise ValueError("'url' field not allowed when type is JSON.")
            # Inexpensive early check. Full JSON parse and schema validation
            # must call validate_quest_definition_schema():
            if not self.definition.strip().startswith("{"):
                raise ValueError("'definition' must be a JSON object.")
        elif self.type == QuestDefinitionTypeName.URL:
            if not self.url:
                raise ValueError("'url' is required when type is URL.")
            if self.definition:
                raise ValueError("'definition' field not allowed when type is URL.")

        return self


class QuestSettingsResponse(SQLModel):
    """Quest settings serialized for API responses"""

    workspace_id: int
    type: QuestDefinitionTypeName
    definition: Optional[str] = None
    url: Optional[str] = None
    modified_at: datetime
    modified_by: UUID
    modified_by_name: str


class ImagerySettingsPatch(SQLModel):
    """Fields the client may supply when saving imagery settings"""

    definition: Optional[list[Any]] = None


class WorkspaceSummaryResponse(SQLModel):
    """
    A workspace as listed by ``GET /workspaces/mine``. Includes the effective
    role for the user making the request. Leaves out what only the
    single-workspace GET needs (see `WorkspaceResponse`), above all
    ``tdeiMetadata``, which for a workspace created from a TDEI dataset holds
    the whole dataset record and made the list large.
    """

    id: int
    type: WorkspaceType
    title: str
    description: Optional[str] = None
    tdeiProjectGroupId: UUID
    tdeiRecordId: Optional[UUID] = None
    tdeiServiceId: Optional[UUID] = None
    createdAt: datetime
    createdBy: UUID
    createdByName: str
    updatedAt: datetime
    externalAppAccess: ExternalAppsDefinitionType
    autoFlagReview: bool = False
    overrideConflicts: bool = False
    role: str
    projectsCount: int = 0
    membersCount: int = 0
    importStatus: Optional[str] = None

    # @test: Test that this class serializes the listed fields, including the effective role for the user making the request, and has no tdeiMetadata, kartaViewToken, longFormQuestDef or imageryListDef

    @classmethod
    def _summary_fields(
        cls,
        workspace: "Workspace",
        user: "UserInfo",
        projects_count: int,
        members_count: int,
    ) -> dict[str, Any]:
        assert workspace.id is not None  # persisted workspace always has an id
        return dict(
            id=workspace.id,
            type=workspace.type,
            title=workspace.title,
            description=workspace.description,
            tdeiProjectGroupId=workspace.tdeiProjectGroupId,
            tdeiRecordId=workspace.tdeiRecordId,
            tdeiServiceId=workspace.tdeiServiceId,
            createdAt=workspace.createdAt,
            createdBy=workspace.createdBy,
            createdByName=workspace.createdByName,
            updatedAt=workspace.updatedAt or workspace.createdAt,
            externalAppAccess=workspace.externalAppAccess,
            autoFlagReview=workspace.autoFlagReview,
            overrideConflicts=workspace.overrideConflicts,
            role=user.effective_role(workspace.id),
            projectsCount=projects_count,
            membersCount=members_count,
            importStatus=workspace.importStatus,
        )

    @classmethod
    def from_workspace(
        cls,
        workspace: "Workspace",
        user: "UserInfo",
        *,
        projects_count: int = 0,
        members_count: int = 0,
    ) -> Self:
        return cls(
            **cls._summary_fields(workspace, user, projects_count, members_count)
        )


class WorkspaceResponse(WorkspaceSummaryResponse):
    """
    Workspace serialized for the single-workspace GET: everything in the list,
    plus the TDEI metadata, the KartaView token and the mobile apps'
    definitions.
    """

    tdeiMetadata: Optional[Any] = None
    kartaViewToken: Optional[str] = None
    # Included in single-workspace GET for mobile app consumption. TODO: remove
    # this when the app fetches these from dedicated endpoints:
    longFormQuestDef: Optional[Any] = None
    imageryListDef: Optional[Any] = None

    # @test: Test that this class properly serializes the workspace data for API responses, including the effective role for the user making the request
    # @test: Test that the values are populated in this class match the expected values from the database and that the relationships are correctly serialized

    @classmethod
    def from_workspace(
        cls,
        workspace: "Workspace",
        user: "UserInfo",
        *,
        imagery_list_def: Any = None,
        long_form_quest_def: Any = None,
        projects_count: int = 0,
        members_count: int = 0,
    ) -> Self:
        return cls(
            **cls._summary_fields(workspace, user, projects_count, members_count),
            tdeiMetadata=workspace.tdeiMetadata,
            kartaViewToken=workspace.kartaViewToken,
            imageryListDef=imagery_list_def,
            longFormQuestDef=long_form_quest_def,
        )


# @test: Test that this class matches the Alembic-defined database schema
# @test: Test that the foreign key references are correct and that the relationships are correctly defined
# @test: Test that any values from Python and properly serialized to the database and that any values from the database are properly deserialized to Python
# @test: Test that any serialization/deserialization doesn't lose any precision or data
class Workspace(SQLModel, table=True):
    """Workspaces"""

    __tablename__ = "workspaces"  # type: ignore[assignment]

    id: Optional[int] = Field(default=None, primary_key=True)
    type: WorkspaceType = Field(
        sa_column=Column(StrEnumType(WorkspaceType), nullable=False)
    )

    title: str
    description: Optional[str] = None

    tdeiProjectGroupId: UUID
    tdeiRecordId: Optional[UUID] = None
    tdeiServiceId: Optional[UUID] = None

    tdeiMetadata: Optional[Any] = Field(default=None, sa_column=Column(SAJson))

    createdAt: datetime = Field(sa_column=Column(nullable=False, default=datetime.now))
    createdBy: UUID
    createdByName: str

    # Nullable so that adding this column never requires a data backfill: rows
    # written before this column existed simply read back as None, and
    # WorkspaceResponse.from_workspace falls back to createdAt for those.
    updatedAt: Optional[datetime] = Field(
        default=None,
        sa_column=Column(nullable=True, default=datetime.now, onupdate=datetime.now),
    )

    geometry: Optional[Any] = Field(
        default=None, sa_column=Column(Geometry("MULTIPOLYGON", srid=4326))
    )

    externalAppAccess: ExternalAppsDefinitionType = Field(
        default=ExternalAppsDefinitionType.NONE,
        sa_column=Column(
            IntEnumType(ExternalAppsDefinitionType),
            nullable=False,
            default=ExternalAppsDefinitionType.NONE,
        ),
    )

    kartaViewToken: Optional[str] = None

    autoFlagReview: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default="false"),
    )

    longFormQuestDef: Optional[WorkspaceLongQuest] = Relationship(
        sa_relationship_kwargs={
            "uselist": False,
            "lazy": "joined",
            "cascade": "all, delete",
        }
    )
    imageryListDef: Optional[WorkspaceImagery] = Relationship(
        sa_relationship_kwargs={
            "uselist": False,
            "lazy": "joined",
            "cascade": "all, delete-orphan",
        }
    )

    importStatus: Optional[str] = Field(
        default=None,
        sa_column=Column(Unicode, nullable=True),
    )

    overrideConflicts: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=True, server_default="false"),
    )
