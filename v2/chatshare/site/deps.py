"""请求级的依赖：当前用户、数据库。

会话解析每个请求都要做一次读。这是不可避免的——**但不能阻塞事件循环**，
所以走 `db.run_read`，它内部丢到线程里（方案 6.5）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request

from chatshare.db import Db
from chatshare.errors import Denied
from chatshare.site import session


@dataclass(frozen=True)
class CurrentUser:
    user_id: str
    email: str
    sid: str


def get_db(request: Request) -> Db:
    return request.app.state.db


async def current_user_optional(
    request: Request,
    db: Annotated[Db, Depends(get_db)],
) -> CurrentUser | None:
    """已登录就返回用户，没登录返回 None。

    页面自己决定要不要跳登录页——介绍页、价格页对匿名开放。
    """
    sid = request.cookies.get(session.COOKIE_NAME, "")
    found = await session.resolve(db, sid)
    if found is None:
        return None
    return CurrentUser(found.user_id, found.email, found.sid)


async def current_user(
    user: Annotated[CurrentUser | None, Depends(current_user_optional)],
) -> CurrentUser:
    """必须登录。没登录抛 `Denied`，由异常处理器转成跳登录页。"""
    if user is None:
        raise Denied("请先登录。")
    return user


DbDep = Annotated[Db, Depends(get_db)]
UserDep = Annotated[CurrentUser, Depends(current_user)]
MaybeUserDep = Annotated[CurrentUser | None, Depends(current_user_optional)]
