"""
豆瓣媒体详情、搜索与推荐能力的模块调度入口。
"""

from typing import List, Optional, cast

from app.chain.base import ChainBase
from app.domain.context import MediaInfo
from app.schemas.comment import (
    MediaCommentPage as _SchemaMediaCommentPage,
)
from app.schemas.comment import (
    MediaReviewPage as _SchemaMediaReviewPage,
)
from app.schemas.context import MediaPerson as _SchemaMediaPerson
from app.schemas.types import MediaType


class DoubanChain(ChainBase):
    """
    豆瓣处理链
    """

    def person_detail(self, person_id: int) -> Optional[_SchemaMediaPerson]:
        """
        根据人物ID查询豆瓣人物详情

        :param person_id:  人物ID
        """
        return cast(Optional[_SchemaMediaPerson], self.run_module("douban_person_detail", person_id=person_id))

    def person_credits(self, person_id: int, page: Optional[int] = 1) -> List[MediaInfo]:
        """
        根据人物ID查询人物参演作品

        :param person_id:  人物ID
        :param page:  页码
        """
        return cast(List[MediaInfo], (self.run_module("douban_person_credits", person_id=person_id, page=page)) or [])

    def movie_top250(self, page: Optional[int] = 1, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取豆瓣电影TOP250

        :param page:  页码
        :param count:  每页数量
        """
        return cast(Optional[List[MediaInfo]], self.run_module("movie_top250", page=page, count=count))

    def movie_showing(self, page: Optional[int] = 1, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取正在上映的电影
        """
        return cast(Optional[List[MediaInfo]], self.run_module("movie_showing", page=page, count=count))

    def tv_weekly_chinese(self, page: Optional[int] = 1, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取本周中国剧集榜
        """
        return cast(Optional[List[MediaInfo]], self.run_module("tv_weekly_chinese", page=page, count=count))

    def tv_weekly_global(self, page: Optional[int] = 1, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取本周全球剧集榜
        """
        return cast(Optional[List[MediaInfo]], self.run_module("tv_weekly_global", page=page, count=count))

    def douban_discover(self, mtype: MediaType, sort: str, tags: str,
                        page: Optional[int] = 0, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        发现豆瓣电影、剧集

        :param mtype:  媒体类型
        :param sort:  排序方式
        :param tags:  标签
        :param page:  页码
        :param count:  数量
        :return: 媒体信息列表
        """
        return cast(Optional[List[MediaInfo]], self.run_module("douban_discover", mtype=mtype, sort=sort, tags=tags,
                               page=page, count=count))

    def tv_animation(self, page: Optional[int] = 1, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取动画剧集
        """
        return cast(Optional[List[MediaInfo]], self.run_module("tv_animation", page=page, count=count))

    def movie_hot(self, page: Optional[int] = 1, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取热门电影
        """
        return cast(Optional[List[MediaInfo]], self.run_module("movie_hot", page=page, count=count))

    def tv_hot(self, page: Optional[int] = 1, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取热门剧集
        """
        return cast(Optional[List[MediaInfo]], self.run_module("tv_hot", page=page, count=count))

    def movie_credits(self, doubanid: str) -> Optional[List[_SchemaMediaPerson]]:
        """
        根据TMDBID查询电影演职人员

        :param doubanid:  豆瓣ID
        """
        return cast(Optional[List[_SchemaMediaPerson]], self.run_module("douban_movie_credits", doubanid=doubanid))

    def tv_credits(self, doubanid: str) -> Optional[List[_SchemaMediaPerson]]:
        """
        根据TMDBID查询电视剧演职人员

        :param doubanid:  豆瓣ID
        """
        return cast(Optional[List[_SchemaMediaPerson]], self.run_module("douban_tv_credits", doubanid=doubanid))

    def movie_recommend(self, doubanid: str) -> List[MediaInfo]:
        """
        根据豆瓣ID查询推荐电影

        :param doubanid:  豆瓣ID
        """
        return cast(List[MediaInfo], (self.run_module("douban_movie_recommend", doubanid=doubanid)) or [])

    def tv_recommend(self, doubanid: str) -> List[MediaInfo]:
        """
        根据豆瓣ID查询推荐电视剧

        :param doubanid:  豆瓣ID
        """
        return cast(List[MediaInfo], (self.run_module("douban_tv_recommend", doubanid=doubanid)) or [])

    async def async_person_detail(self, person_id: int) -> Optional[_SchemaMediaPerson]:
        """
        根据人物ID查询豆瓣人物详情（异步版本）

        :param person_id:  人物ID
        """
        return cast(Optional[_SchemaMediaPerson], await self.async_run_module("async_douban_person_detail", person_id=person_id))

    async def async_person_credits(self, person_id: int, page: Optional[int] = 1) -> List[MediaInfo]:
        """
        根据人物ID查询人物参演作品（异步版本）

        :param person_id:  人物ID
        :param page:  页码
        """
        return cast(List[MediaInfo], (await self.async_run_module("async_douban_person_credits", person_id=person_id, page=page)) or [])

    async def async_movie_top250(self, page: Optional[int] = 1,
                                 count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取豆瓣电影TOP250（异步版本）

        :param page:  页码
        :param count:  每页数量
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_movie_top250", page=page, count=count))

    async def async_movie_showing(self, page: Optional[int] = 1,
                                  count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取正在上映的电影（异步版本）
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_movie_showing", page=page, count=count))

    async def async_tv_weekly_chinese(self, page: Optional[int] = 1,
                                      count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取本周中国剧集榜（异步版本）
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_tv_weekly_chinese", page=page, count=count))

    async def async_tv_weekly_global(self, page: Optional[int] = 1,
                                     count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取本周全球剧集榜（异步版本）
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_tv_weekly_global", page=page, count=count))

    async def async_douban_discover(self, mtype: MediaType, sort: str, tags: str,
                                    page: Optional[int] = 0, count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        发现豆瓣电影、剧集（异步版本）

        :param mtype:  媒体类型
        :param sort:  排序方式
        :param tags:  标签
        :param page:  页码
        :param count:  数量
        :return: 媒体信息列表
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_douban_discover", mtype=mtype, sort=sort, tags=tags,
                                           page=page, count=count))

    async def async_tv_animation(self, page: Optional[int] = 1,
                                 count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取动画剧集（异步版本）
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_tv_animation", page=page, count=count))

    async def async_movie_hot(self, page: Optional[int] = 1,
                              count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取热门电影（异步版本）
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_movie_hot", page=page, count=count))

    async def async_tv_hot(self, page: Optional[int] = 1,
                           count: Optional[int] = 30) -> Optional[List[MediaInfo]]:
        """
        获取热门剧集（异步版本）
        """
        return cast(Optional[List[MediaInfo]], await self.async_run_module("async_tv_hot", page=page, count=count))

    async def async_movie_credits(self, doubanid: str) -> Optional[List[_SchemaMediaPerson]]:
        """
        根据TMDBID查询电影演职人员（异步版本）

        :param doubanid:  豆瓣ID
        """
        return cast(Optional[List[_SchemaMediaPerson]], await self.async_run_module("async_douban_movie_credits", doubanid=doubanid))

    async def async_tv_credits(self, doubanid: str) -> Optional[List[_SchemaMediaPerson]]:
        """
        根据TMDBID查询电视剧演职人员（异步版本）

        :param doubanid:  豆瓣ID
        """
        return cast(Optional[List[_SchemaMediaPerson]], await self.async_run_module("async_douban_tv_credits", doubanid=doubanid))

    async def async_movie_recommend(self, doubanid: str) -> List[MediaInfo]:
        """
        根据豆瓣ID查询推荐电影（异步版本）

        :param doubanid:  豆瓣ID
        """
        return cast(List[MediaInfo], (await self.async_run_module("async_douban_movie_recommend", doubanid=doubanid)) or [])

    async def async_tv_recommend(self, doubanid: str) -> List[MediaInfo]:
        """
        根据豆瓣ID查询推荐电视剧（异步版本）

        :param doubanid:  豆瓣ID
        """
        return cast(List[MediaInfo], (await self.async_run_module("async_douban_tv_recommend", doubanid=doubanid)) or [])

    def movie_interests(self, doubanid: str, start: int = 0, count: int = 20) -> _SchemaMediaCommentPage:
        """
        根据豆瓣ID查询电影短评

        :param doubanid:  豆瓣ID
        :param start:  起始偏移
        :param count:  数量
        """
        return cast(_SchemaMediaCommentPage, self.run_module("douban_movie_interests", doubanid=doubanid, start=start, count=count))

    def tv_interests(self, doubanid: str, start: int = 0, count: int = 20) -> _SchemaMediaCommentPage:
        """
        根据豆瓣ID查询电视剧短评

        :param doubanid:  豆瓣ID
        :param start:  起始偏移
        :param count:  数量
        """
        return cast(_SchemaMediaCommentPage, self.run_module("douban_tv_interests", doubanid=doubanid, start=start, count=count))

    def movie_reviews(self, doubanid: str, start: int = 0, count: int = 20) -> _SchemaMediaReviewPage:
        """
        根据豆瓣ID查询电影影评

        :param doubanid:  豆瓣ID
        :param start:  起始偏移
        :param count:  数量
        """
        return cast(_SchemaMediaReviewPage, self.run_module("douban_movie_reviews", doubanid=doubanid, start=start, count=count))

    def tv_reviews(self, doubanid: str, start: int = 0, count: int = 20) -> _SchemaMediaReviewPage:
        """
        根据豆瓣ID查询电视剧影评

        :param doubanid:  豆瓣ID
        :param start:  起始偏移
        :param count:  数量
        """
        return cast(_SchemaMediaReviewPage, self.run_module("douban_tv_reviews", doubanid=doubanid, start=start, count=count))

    async def async_movie_interests(self, doubanid: str, start: int = 0,
                                    count: int = 20) -> _SchemaMediaCommentPage:
        """
        根据豆瓣ID查询电影短评（异步版本）

        :param doubanid:  豆瓣ID
        :param start:  起始偏移
        :param count:  数量
        """
        return cast(_SchemaMediaCommentPage, await self.async_run_module("async_douban_movie_interests", doubanid=doubanid,
                                                      start=start, count=count))

    async def async_tv_interests(self, doubanid: str, start: int = 0,
                                 count: int = 20) -> _SchemaMediaCommentPage:
        """
        根据豆瓣ID查询电视剧短评（异步版本）

        :param doubanid:  豆瓣ID
        :param start:  起始偏移
        :param count:  数量
        """
        return cast(_SchemaMediaCommentPage, await self.async_run_module("async_douban_tv_interests", doubanid=doubanid,
                                                      start=start, count=count))

    async def async_movie_reviews(self, doubanid: str, start: int = 0,
                                  count: int = 20) -> _SchemaMediaReviewPage:
        """
        根据豆瓣ID查询电影影评（异步版本）

        :param doubanid:  豆瓣ID
        :param start:  起始偏移
        :param count:  数量
        """
        return cast(_SchemaMediaReviewPage, await self.async_run_module("async_douban_movie_reviews", doubanid=doubanid,
                                                      start=start, count=count))

    async def async_tv_reviews(self, doubanid: str, start: int = 0,
                               count: int = 20) -> _SchemaMediaReviewPage:
        """
        根据豆瓣ID查询电视剧影评（异步版本）

        :param doubanid:  豆瓣ID
        :param start:  起始偏移
        :param count:  数量
        """
        return cast(_SchemaMediaReviewPage, await self.async_run_module("async_douban_tv_reviews", doubanid=doubanid,
                                                      start=start, count=count))
