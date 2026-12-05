"""
Agent 推荐接口的稳定结果模型。
"""

from typing import Optional

from pydantic import BaseModel, Field


class AgentRecommendationItem(BaseModel):
    """
    影视与动画推荐共用的有界字段投影。
    """

    title: Optional[str] = Field(default=None, description="标题")
    en_title: Optional[str] = Field(default=None, description="英文标题")
    year: Optional[int | str] = Field(default=None, description="年份")
    type: Optional[str] = Field(default=None, description="媒体类型")
    season: Optional[int | str] = Field(default=None, description="季号")
    tmdb_id: Optional[int | str] = Field(default=None, description="tmdb_id 条目标识")
    imdb_id: Optional[str] = Field(default=None, description="IMDb 条目标识")
    douban_id: Optional[int | str] = Field(default=None, description="豆瓣 ID")
    bangumi_id: Optional[int | str] = Field(default=None, description="Bangumi 条目标识")
    anilist_id: Optional[int | str] = Field(default=None, description="AniList 条目标识")
    media_source: Optional[str] = Field(default=None, description="媒体来源")
    media_id: Optional[str] = Field(default=None, description="来源内媒体 ID")
    vote_average: Optional[float] = Field(default=None, description="评分")
    poster_path: Optional[str] = Field(default=None, description="海报地址")
    detail_link: Optional[str] = Field(default=None, description="详情地址")
