import json
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app import app
from gateway.chatgpt import chatgpt_html
from gateway import chat_access
from gateway.identity import local_chat_session
from utils.kv_utils import set_value_for_key_list

with open("templates/gpts_context.json", "r", encoding="utf-8") as f:
    gpts_context = json.load(f)


def _local_gizmo_context():
    """Encode the existing Remix reference-table shape using only local identity.

    The historical captured sample embeds another user's expired workspace and
    analytics payload. It is not a template for paid authorization. Gizmo content
    continues to load through the separately authorized backend gizmo routes.
    """
    session = local_chat_session({})
    data = {'routes/g.$gizmoId._index': {'data': {
        'authStatus': 'logged_in', 'session': session, 'user': session['user'],
        'locale': 'zh-CN', 'kind': 'chat_page',
    }}}
    table = []

    def encode(value):
        index = len(table)
        table.append(None)
        if isinstance(value, dict):
            table[index] = {'_' + str(encode(key)): encode(item) for key, item in value.items()}
        elif isinstance(value, list):
            table[index] = [encode(item) for item in value]
        else:
            table[index] = value
        return index

    encode(data)
    return table


@app.get("/gpts")
async def get_gpts(request: Request):
    return await chatgpt_html(request)

@app.get("/gpts.data")
async def get_gpts(request: Request):
    referrer = request.headers.get("referer", "")
    response_str = '[{"_1":2},"routes/gpts._index",{"_3":4},"data",{"_5":6,"_7":8},"kind","store","referrer","https://chatgpt.com/"]'
    response_str = response_str.replace("https://chatgpt.com/", referrer)
    return Response(content=response_str, media_type="text/x-script; charset=utf-8")


@app.get("/g/g-{gizmo_id}")
async def get_gizmo_json(request: Request, gizmo_id: str):
    params = request.query_params
    if params.get("_routes") == "routes/g.$gizmoId._index":
        if chat_access.current():
            return Response(content=json.dumps(_local_gizmo_context(), ensure_ascii=False),
                            media_type='text/x-script; charset=utf-8',
                            headers={'Cache-Control': 'no-store'})
        # 这是一个 Remix 的**数据加载端点**（`?_routes=routes/g.$gizmoId._index`），
        # 不是页面。它此前在无 seed cookie 时回落到运营者的 token 入口页
        # （`gateway/login.py::login_html`）—— 与 B2 是同一处错误：那一页只给运营者，
        # 摆给一个匿名访客既没有出口（那页 0 个站内链接），又等于把内部门户当成产品
        # 的一部分。当初写它的目的是「别 500」，但答案不该是另一张页面。
        #
        # 数据端点给数据：本网关的约定是 ``{"detail": ...}``。前端照常 JSON.parse，
        # 拿到的是一条错误而不是一本登录页。
        token = request.cookies.get("token") or ""
        if not token:
            return JSONResponse({"detail": "Not signed in"}, status_code=401)
        if len(token) != 45 and not token.startswith("eyJhbGciOi"):
            token = quote(token)
        user_gpts_context = gpts_context.copy()
        set_value_for_key_list(user_gpts_context, "accessToken", token)
        response_str = json.dumps(user_gpts_context, separators=(',', ':'), ensure_ascii=False)
        return Response(content=response_str, media_type="text/x-script; charset=utf-8")
    else:
        return await chatgpt_html(request)
