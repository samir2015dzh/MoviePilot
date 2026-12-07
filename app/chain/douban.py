"""
豆瓣媒体详情、搜索与推荐能力的模块调度入口。
"""

from typing import List, Optional, cast

from app.chain.base import ChainBase
from app.domain.context import MediaInfo
from app.schemas.context import MediaPerson as _SchemaMediaPerson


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
