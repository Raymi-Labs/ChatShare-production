from dataclasses import dataclass


@dataclass(frozen=True)
class Grant:
    user_id: str
    # 哪个上游号。席位号是**按号作用域**的（每个号都有自己的 seat-1），
    # 所以只给席位号的话，镜像不知道该打开哪个号的会话。
    account_id: str
    seat: str
    # 这个席位的权益什么时候到期。镜像把它写进进门凭证——
    # 凭证活得比权益长，就等于到期之后还能进来。
    ends_at: int
    binding_id: str = ""
    grant_id: str = ""
