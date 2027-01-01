from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, computed_field, model_validator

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
    if type(value) is float and value.is_integer():
        value = int(value)
    return value if type(value) is int and value >= 0 else None


class Video(BaseModel):
    code: Code
    media_id: str | None = None
    kind: Literal["video", "reel"] = "video"
    is_longform: bool = Field(default=False, exclude=True)
    author: str | None = None
    caption: str | None = None
    published_at: datetime | None = None
    duration_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False, strict=True)
    duration_source: Literal["embed.video_duration"] | None = None
    views_source: Literal["embed.video_view_count", "graph.view_count"] | None = None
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


Percent = Annotated[float, Field(strict=True, ge=0, le=100)]
Counter = Annotated[int, Field(strict=True, ge=0)]
Distribution = Annotated[dict[Annotated[str, Field(min_length=1, max_length=80)], Percent],
                         Field(min_length=1, max_length=100)]


class AppData(BaseModel, extra="forbid"):
    """Только указанные пользователем показатели этого ролика из приложения. Доли в процентах."""

    retention_by_second: list[Percent | None] | None = Field(
        default=None, min_length=1, max_length=3601, description="С нулевой секунды, null для неизвестных точек.")
    completion_rate: Percent | None = None
    follower_views_percent: Percent | None = None
    non_follower_views_percent: Percent | None = None
    view_sources_percent: Distribution | None = None
    follows: Counter | None = None
    profile_visits: Counter | None = None
    replays: Counter | None = None
    sends: Counter | None = None
    demographics_percent: dict[Literal["age", "gender", "country", "city"], Distribution] | None = None

    @model_validator(mode="after")
    def check_percentages(self):
        totals = [(self.follower_views_percent or 0) + (self.non_follower_views_percent or 0),
                  sum((self.view_sources_percent or {}).values())]
        totals.extend(sum(group.values()) for group in (self.demographics_percent or {}).values())
        # A partial breakdown is valid. Allow one percentage point for rounding.
        if round(max(totals), 9) > 101:
            raise ValueError("Проверьте сумму процентов внутри каждой разбивки аудитории и источников.")
        return self


class Drop(BaseModel):
    from_second: int
    to_second: int
    percentage_points: float


class ViewPoint(BaseModel):
    observed_at: datetime
    views: int
    delta: int | None


class ViewTrend(BaseModel):
    points: list[ViewPoint]
    unchanged_since: datetime | None = None


def view_trend(rows: list[tuple[int, int]]) -> ViewTrend:
    trend = ViewTrend(points=[])
    for timestamp, views in rows:
        previous = trend.points[-1] if trend.points else None
        delta = views - previous.views if previous else None
        if delta == 0:
            trend.unchanged_since = trend.unchanged_since or previous.observed_at
        else:
            trend.unchanged_since = None
        trend.points.append(ViewPoint(observed_at=datetime.fromtimestamp(timestamp, UTC), views=views, delta=delta))
    return trend


class InteractionCheck(BaseModel):
    sum_without_reposts: int | None
    sum_with_reposts: int | None
    difference_without_reposts: int | None
    difference_with_reposts: int | None


class Insights(BaseModel):
    model_config = ConfigDict(json_schema_mode_override="serialization")

    profile: str
    video: Video
    metrics: dict[str, int | float | None]
    warnings: list[str] = Field(default_factory=list)
    views_source: Literal["insights.views"] = "insights.views"
    public_views: int | None = Field(default=None, description="Счётчик video_view_count из публичного виджета.")
    view_trend: ViewTrend | None = None
    app_data: AppData | None = None

    @computed_field
    @property
    def views_difference(self) -> int | None:
        """Просмотры Insights минус публичный счётчик. Причина разницы неизвестна."""
        views = count(self.metrics.get("views"))
        return views - self.public_views if views is not None and self.public_views is not None else None

    @computed_field
    @property
    def interaction_check(self) -> InteractionCheck:
        """Сравнение с итогом Meta. Включение репостов в формулу Meta не подтверждено."""
        components = [count(self.metrics.get(key)) for key in ("likes", "comments", "saved", "shares")]
        base = sum(components) if None not in components else None
        reposts = count(self.metrics.get("reposts"))
        extended = base + reposts if base is not None and reposts is not None else None
        total = count(self.metrics.get("total_interactions"))
        return InteractionCheck(
            sum_without_reposts=base, sum_with_reposts=extended,
            difference_without_reposts=total - base if total is not None and base is not None else None,
            difference_with_reposts=total - extended if total is not None and extended is not None else None,
        )

    def add_public_details(self, public: Video) -> None:
        self.public_views = public.views
        self.video.duration_seconds = public.duration_seconds
        self.video.duration_source = public.duration_source
        if public.duration_seconds is None:
            self.warnings.append("Публичный виджет не указал длительность ролика.")
        if self.views_difference:
            self.warnings.append("Счётчики виджета и Insights расходятся. Для анализа используйте metrics.views. "
                                 "Причина расхождения неизвестна.")

    @computed_field
    @property
    def app_data_source(self) -> Literal["user_chat"] | None:
        return "user_chat" if self.app_data is not None else None

    @computed_field
    @property
    def retention_chart(self) -> str | None:
        """Один символ на секунду, от 0 до 100%, знак ? означает пробел в данных."""
        if not self.app_data or not self.app_data.retention_by_second:
            return None
        return "".join("?" if v is None else "▁▂▃▄▅▆▇█"[round(v * 7 / 100)]
                       for v in self.app_data.retention_by_second)

    @computed_field
    @property
    def largest_drop(self) -> Drop | None:
        if not self.app_data or not self.app_data.retention_by_second:
            return None
        points = self.app_data.retention_by_second
        drops = ((Decimal(str(a)) - Decimal(str(b)), i)
                 for i, (a, b) in enumerate(zip(points, points[1:]))
                 if a is not None and b is not None and a > b)
        largest = max(drops, key=lambda pair: pair[0], default=None)
        if largest is None:
            return None
        change, i = largest
        return Drop(from_second=i, to_second=i + 1, percentage_points=float(change))


class Comment(BaseModel):
    id: MediaId
    text: str | None = None
    timestamp: datetime | None = None


class CommentPage(BaseModel):
    profile: str
    media_id: MediaId
    comments: list[Comment]
    next_cursor: Cursor | None = None


Breakdown = Literal["follow_type", "media_product_type", "age", "gender", "city", "country"]


class Audience(BaseModel):
    scope: Literal["account"] = "account"
    profile: str
    metric: Literal["views", "reached_audience_demographics"]
    breakdown: Breakdown
    timeframe: Literal["last_30_days", "this_month"]
    values: dict[str, int] | None = None
    warnings: list[str] = Field(default_factory=list)
