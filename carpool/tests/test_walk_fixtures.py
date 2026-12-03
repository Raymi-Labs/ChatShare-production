"""走查用的那张图，本身必须是**一张图**。

## 为什么值得一条单测

走查里那条最有价值的断言是「模型看见的是红色」——它写在**上游那一侧**，
所以它能抓到的正好是「我们这一侧看起来全对」的那些坏法。而它成立的前提是
我们喂进去的确实是一张纯红的 PNG。这块数据坏过两次，两次都**静静地**坏：

  1. 手写十六进制，IDAT 的 adler32 对不上。
  2. 块和 CRC 都按规范拼了，但扫描线按每行 5 字节拼，而 IHDR 声明的是
     RGBA（每像素 4 字节）：8 行解出 40 字节，应当是 264。

两次的现象都一样：文件写得出、传得上、`file` 说它是 PNG，而走上游之后
回 `image_parse_error`。走查在此之前把「上传成功」当通过，于是「附件坏了」
这件事挂在产品头上很久——坏的是尺子。

## 这里断言两件事

  * 拼出来的字节能**独立地**解回一张 8x8 的图（自己扫块、自己解 zlib）。
  * 那个自查器**认得出坏数据**——拿第一版那种形状的字节喂给它，它必须抛。
    少了这一半，生成器改错之后自查会跟着一起错，而测试仍然全绿。
"""
from __future__ import annotations

import binascii
import struct
import zlib

import pytest

from tools import walklib

SIZE = 8


def _chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    """独立地把 PNG 拆成块，顺便校每个块的 CRC。

    **不复用 walklib 的代码**：用同一套错假设去验自己，只会一致地错。
    """
    out, pos = [], 8
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        assert crc == binascii.crc32(kind + body) & 0xFFFFFFFF, kind
        out.append((kind, body))
        pos += 12 + length
    return out


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (struct.pack(">I", len(body)) + kind + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))


def test_拼出来的是一张能解开的图(tmp_path) -> None:
    path = tmp_path / "probe.png"
    data = walklib.png_fixture(str(path))
    assert path.read_bytes() == data, "写下去的和返回的应当是同一份字节"
    assert data[:8] == b"\x89PNG\r\n\x1a\n"

    got = _chunks(data)
    assert [kind for kind, _ in got] == [b"IHDR", b"IDAT", b"IEND"]

    width, height, depth, color = struct.unpack(">IIBB", got[0][1][:10])
    assert (width, height, depth, color) == (SIZE, SIZE, 8, 6), "8 位深、RGBA"

    idat = b"".join(body for kind, body in got if kind == b"IDAT")
    raw = zlib.decompress(idat)
    assert len(raw) == SIZE * (1 + 4 * SIZE), "每行 1 字节滤波 + RGBA"

    # 每一行都应当是「滤波字节 0 + 同一个不透明像素」——也就是真的是纯红。
    assert raw == (b"\x00" + (bytes((220, 20, 20)) + b"\xff") * SIZE) * SIZE


def test_自查认得出扫描线写错的那一版() -> None:
    """第一版的形状：每行 5 字节（1 滤波 + 3 颜色 + 1 个多余的 0xff）。

    这条钉的是**自查器**，不是生成器。生成器哪天改错，自查要能当场拦住；
    否则坏数据照样走到上游去，而那正是它上一轮的样子。
    """
    broken = (b"\x89PNG\r\n\x1a\n"
              + _chunk(b"IHDR", struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0))
              + _chunk(b"IDAT", zlib.compress(b"".join(
                  b"\x00" + bytes((220, 20, 20)) + b"\xff" for _ in range(SIZE))))
              + _chunk(b"IEND", b""))
    # 签名对、IHDR 对、CRC 全对——`file` 会说它是 PNG。只有解出来的长度不对。
    with pytest.raises(SystemExit, match="解不开"):
        walklib.verify_png(broken, SIZE)


def test_自查也对_crc_说话(tmp_path) -> None:
    """CRC 错了也要拦：那是「字节被改过」的形状，不是「拼错了」。"""
    good = walklib.png_fixture(str(tmp_path / "x.png"))
    bad = bytearray(good)
    bad[20] ^= 0xFF                     # IHDR 正文里翻一位，CRC 就对不上了
    with pytest.raises(SystemExit, match="CRC"):
        walklib.verify_png(bytes(bad), SIZE)
