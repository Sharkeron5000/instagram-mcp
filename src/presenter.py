from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, computed_field

Username = Annotated[str, StringConstraints(
    pattern=r"^@?[A-Za-z0-9_][A-Za-z0-9._]{0,29}$", max_length=31
)]
MEDIA_PATH = r"/(?:[a-zA-Z0-9_.]{1,30}/)?(?P<path>reels?|p|tv|video)/(?P<code>[a-zA-Z0-9_-]{1,32})/?"
Code = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,32}$")]


def normalize_username(value: str) -> str:
    name = value.removeprefix("@").lower()
    if ".." in name or name.endswith("."):
        raise ValueError("Проверьте точки в имени пользователя Instagram.")
    return name


def count(value: object) -> int | None:
    # Instagram can use a negative sentinel when a count is hidden.
    return value if type(value) is int and value >= 0 else None


class Video(BaseModel):
    code: Code
    media_id: str | None = None
    kind: Literal["video", "reel"] = "video"
    is_longform: bool = Field(default=False, exclude=True)
    author: str | None = None
    caption: str | None = None
    published_at: datetime | None = None
    duration_seconds: float | None = None
    views: int | None = None
    plays: int | None = None
    likes: int | None = None
    comments: int | None = None

    @computed_field
    @property
    def url(self) -> str:
        path = "reel" if self.kind == "reel" else ("video" if self.is_longform else "p")
        return f"https://www.instagram.com/{path}/{self.code}/"


class Metric(BaseModel):
    known: int
    total: int | None
    average: float | None


class Stats(BaseModel):
    views: Metric
    plays: Metric
    likes: Metric
    comments: Metric


def summarize(items: list[Video]) -> Stats:
    def metric(field: str) -> Metric:
        values = [v for item in items if (v := getattr(item, field)) is not None]
        if not values:
            return Metric(known=0, total=None, average=None)
        total = sum(values)
        return Metric(known=len(values), total=total, average=round(total / len(values), 2))

    return Stats(**{field: metric(field) for field in Stats.model_fields})


class VideoList(BaseModel):
    profile: str
    videos: list[Video]
    warnings: list[str] = Field(default_factory=list)

    @computed_field
    @property
    def statistics(self) -> Stats:
        return summarize(self.videos)


MediaId = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,32}$")]
Cursor = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_+/=-]{1,2048}$")]


class HistoryPage(VideoList):
    source: Literal["instagram", "facebook", "business_discovery", "instaloader"]
    posts_scanned: int
    next_cursor: Cursor | None = None


class Insights(BaseModel):
    profile: str
    video: Video
    metrics: dict[str, int | float | None]
    warnings: list[str] = Field(default_factory=list)
