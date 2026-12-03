# ChatShare v2 应用镜像。
#
# 只拷运行需要的东西：依赖清单、源码包、启动脚本。
# **不写 `COPY . /app`** —— .env、data/、tests/ 都留在构建上下文里，
# `.env` 因此根本没有被烤进镜像的路径：进镜像的东西由下面几行 COPY 逐个点名，
# 不依赖 .dockerignore 写对没有。
#（构建上下文的大小是另一回事，见 deploy/README.md 第 6 节。）
#
# 基础镜像钉 python:3.11：requirements.txt 里那套版本组合是照老项目生产上
# 跑通的版本抄的，老项目就是在 3.11 上验证的。
FROM python:3.11-slim

# 依赖单独一层：只改业务代码时不会重装依赖。
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

WORKDIR /app
COPY chatshare /app/chatshare
COPY scripts /app/scripts
RUN chmod +x /app/scripts/*.sh

# 日志不缓冲。不设它，docker logs 会攒着不输出，排障时最容易被这个耽误。
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 8000 主站（create_app）、8001 聊天域（create_chat_app）。
# 两个端口在 compose 里只发布到宿主机回环，对外一律由 nginx 终止 TLS。
EXPOSE 8000 8001

# 不写 CMD：起哪个应用是部署决定，由 docker-compose.yml 的 command 指定
# （scripts/run.sh site|chat）。镜像里放一个默认角色只会让「起错了」看起来像正常。
