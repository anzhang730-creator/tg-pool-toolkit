"""chain_proxy.py — 两级代理串联器: 本地 HTTP 代理 -> 机场出口 -> 1024proxy 网关 -> 目标国住宅 IP。

为什么要有它:
  1024proxy 网关拒绝来自中国大陆家宽/移动 IP 的直连(403 forbidden ip=... not supported),
  但从境外出口发起 + 正确账号密码就 200。所以注册机必须"先跳境外, 再跳住宅网关"。
  Telethon 只能挂一个代理, 这一层把两级合成一个本地 http 代理端口。

用法:
  # 印尼->17360, 菲律宾->17361, 美国->17362
  python chain_proxy.py --upstream 127.0.0.1:7890 --gw us.1024proxy.io:3000 \
      --account YOUR_ACCOUNT --pwd YOUR_PASSWORD --keep 5 id:17360 ph:17361 us:17362

  # 自检(走一遍代理, 打印出口 IP 与归属国)
  python chain_proxy.py --selftest --listen 17360 --country id ...

生成的本地端口直接写进 data/proxies.txt:
  127.0.0.1:17360:::indonesia:http
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import secrets
import string
import time
import sys
from dataclasses import dataclass, field

logger = logging.getLogger("chain")

MAX_HEAD = 16 * 1024


def new_sid(n: int = 8) -> str:
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(n))


async def socks5_open(upstream: tuple[str, int], host: str, port: int,
                      timeout: float = 20.0,
                      retries: int = 3) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """经机场 SOCKS5 打开到网关的 TCP 隧道(握手按 RFC1928, 只支持无认证)。

    上游/网关偶发半包断连(实测 Telethon 重连 DC 时会撞), 这里做有界重试。
    """
    last: Exception | None = None
    for attempt in range(retries):
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(upstream[0], upstream[1]), timeout
            )
            writer.write(b"\x05\x01\x00")
            await writer.drain()
            if await reader.readexactly(2) != b"\x05\x00":
                writer.close()
                raise ConnectionError("upstream socks5 拒绝无认证")
            name = host.encode()
            writer.write(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
            await writer.drain()
            rep = await reader.readexactly(4)
            if rep[1] != 0:
                writer.close()
                raise ConnectionError(f"upstream socks5 CONNECT code={rep[1]}")
            atyp = rep[3]
            if atyp == 1:
                await reader.readexactly(4)
            elif atyp == 3:
                await reader.readexactly((await reader.readexactly(1))[0])
            elif atyp == 4:
                await reader.readexactly(16)
            await reader.readexactly(2)
            return reader, writer
        except (asyncio.IncompleteReadError, ConnectionError, OSError, TimeoutError) as exc:
            last = exc
            await asyncio.sleep(0.6 * (attempt + 1))
    raise ConnectionError(f"upstream 建链失败: {last}")


@dataclass
class Route:
    country: str          # 本地端口对应的国家(txt 里的标签, 如 indonesia)
    region: str           # 1024proxy 的 region 值, 如 id / ph / us
    listen: int           # 本地监听端口
    gw: tuple[str, int] = field(default=("", 0))
    account: str = ""
    pwd: str = ""
    keep: int = 5
    upstream: tuple[str, int] = field(default=("127.0.0.1", 7890))
    # 粘性会话: 同一个 keep 窗口内所有新连接复用同一个 sid -> 出口 IP 不跳
    # (Telethon 连主 DC、迁移 DC、重连会开多条 TCP, 每条换 IP 会被 TG 判异地并断连)
    _sid: str = field(default="", repr=False)
    _sid_at: float = field(default=0.0, repr=False)

    def session_id(self) -> str:
        now = time.time()
        if not self._sid or now - self._sid_at >= self.keep * 60:
            self._sid = new_sid()
            self._sid_at = now
            logger.info("[chain] %s 新会话 sid=%s (keep=%dmin)",
                        self.country, self._sid, self.keep)
        return self._sid


async def read_head(reader: asyncio.StreamReader) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = await reader.read(4096)
        if not chunk:
            return data
        data += chunk
        if len(data) > MAX_HEAD:
            raise ValueError("请求头过长")
    return data


def split_head(head: bytes) -> tuple[str, dict[str, str]]:
    text = head.split(b"\r\n\r\n", 1)[0].decode("latin1")
    lines = text.split("\r\n")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return lines[0], headers


async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await src.read(65536)
            if not data:
                break
            dst.write(data)
            await dst.drain()
    except (ConnectionError, asyncio.IncompleteReadError, OSError):
        pass
    finally:
        try:
            dst.write_eof()
        except Exception:
            pass


async def handle_client(route: Route, creader: asyncio.StreamReader,
                        cwriter: asyncio.StreamWriter) -> None:
    peer = cwriter.get_extra_info("peername")
    sid = route.session_id()
    upstream_reader: asyncio.StreamReader | None = None
    upstream_writer: asyncio.StreamWriter | None = None
    try:
        head = await read_head(creader)
        if not head:
            return
        request_line, headers = split_head(head)
        method, target, version = (request_line.split(" ") + ["", ""])[:3]
        if not method or not target:
            return

        # 每条连接一个 sid: 一条连接的多次请求粘在同一出口 IP 上
        user = f"{route.account}-region-{route.region}-sid-{sid}-t-{route.keep}"
        auth = base64.b64encode(f"{user}:{route.pwd}".encode()).decode()

        upstream_reader, upstream_writer = await socks5_open(
            route.upstream, route.gw[0], route.gw[1]
        )

        # 转给网关: CONNECT 保留原目标, GET 保留绝对 URI
        rewrite = [f"{method} {target} {version}"]
        for key, value in headers.items():
            if key in ("proxy-authorization", "proxy-connection", "connection"):
                continue
            rewrite.append(f"{key.title().replace('_', '-')}: {value}")
        rewrite.append(f"Proxy-Authorization: Basic {auth}")
        rewrite.append("Proxy-Connection: keep-alive")
        rewrite.append("")
        rewrite.append("")
        upstream_writer.write("\r\n".join(rewrite).encode("latin1"))
        await upstream_writer.drain()

        upstream_reader, upstream_writer = await finish_handshake(
            upstream_reader, upstream_writer, creader, cwriter, method
        )
        if upstream_reader is None:
            return
        await asyncio.gather(
            pump(upstream_reader, cwriter),
            pump(creader, upstream_writer),
        )
    except Exception as exc:
        logger.debug("[%s] %s 连接失败: %s", route.country, peer, type(exc).__name__)
    finally:
        for w in (upstream_writer, cwriter):
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass


async def finish_handshake(ureader: asyncio.StreamReader, uwriter: asyncio.StreamWriter,
                           creader: asyncio.StreamReader, cwriter: asyncio.StreamWriter,
                           method: str):
    """读网关响应头: CONNECT 回 200 后交给双向泵; 普通请求把整段响应回给客户端。"""
    if method.upper() == "CONNECT":
        head = await ureader.readuntil(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 200" not in status:
            body = await ureader.read(400)
            logger.info("[chain] 网关拒绝: %s %s", status.decode("latin1"),
                        body.decode("utf-8", "replace")[:120])
            cwriter.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            await cwriter.drain()
            return None, None
        cwriter.write(head)
        await cwriter.drain()
        return ureader, uwriter
    # 非 CONNECT: 直接把网关的响应流回客户端(网关会按需回完整响应)
    return ureader, uwriter


async def serve(route: Route, ready: asyncio.Event | None = None) -> None:
    server = await asyncio.start_server(
        lambda r, w: handle_client(route, r, w), "127.0.0.1", route.listen
    )
    logger.info("[chain] %-10s 127.0.0.1:%d -> gw %s:%d region=%s",
                route.country, route.listen, route.gw[0], route.gw[1], route.region)
    if ready:
        ready.set()
    async with server:
        await server.serve_forever()


async def selftest(route: Route) -> int:
    import aiohttp

    proxy = f"http://127.0.0.1:{route.listen}"
    task = asyncio.create_task(serve(route))
    await asyncio.sleep(1.0)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as s:
            async with s.get("http://ip-api.com/json/?fields=query,countryCode,isp,as",
                             proxy=proxy) as r:
                data = await r.json(content_type=None)
        got = str(data.get("countryCode") or "")
        print(f"[{'OK ' if got.lower() == route.region else 'MISMATCH'}] "
              f"{route.country}: {data.get('query')} {got} "
              f"{str(data.get('isp'))[:28]}")
        return 0 if got.lower() == route.region else 3
    finally:
        task.cancel()


def parse_routes(specs: list[str], args: argparse.Namespace) -> list[Route]:
    routes = []
    for spec in specs:
        country, _, port = spec.partition(":")
        region = args.region_map.get(country.lower(), country[:2].lower())
        routes.append(Route(
            country=country.lower(), region=region, listen=int(port),
            gw=(args.gw_host, args.gw_port), account=args.account, pwd=args.pwd,
            keep=args.keep, upstream=(args.upstream_host, args.upstream_port),
        ))
    return routes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("pairs", nargs="*", help="国家:本地端口, 如 id:17360")
    ap.add_argument("--upstream", default="127.0.0.1:7890")
    ap.add_argument("--gw", default="us.1024proxy.io:3000")
    ap.add_argument("--account", default="")
    ap.add_argument("--pwd", default="")
    ap.add_argument("--keep", type=int, default=5)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--listen", type=int, default=0)
    ap.add_argument("--country", default="id")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="[%(asctime)s] %(levelname)s %(message)s")
    a.upstream_host, _, a.upstream_port = a.upstream.partition(":")
    a.upstream_port = int(a.upstream_port or 7890)
    a.gw_host, _, a.gw_port = a.gw.partition(":")
    a.gw_port = int(a.gw_port or 3000)
    a.region_map = {"indonesia": "id", "philippines": "ph", "thailand": "th",
                    "vietnam": "vn", "usa": "us", "japan": "jp", "singapore": "sg",
                    "malaysia": "my", "india": "in", "hongkong": "hk"}
    if not a.account or not a.pwd:
        print("--account / --pwd 必填", file=sys.stderr)
        return 2

    if a.selftest:
        route = Route(country=a.country, region=a.region_map.get(a.country, a.country),
                      listen=a.listen or 17400, gw=(a.gw_host, a.gw_port),
                      account=a.account, pwd=a.pwd, keep=a.keep,
                      upstream=(a.upstream_host, a.upstream_port))
        return asyncio.run(selftest(route))

    if not a.pairs:
        print("至少给一个 国家:端口", file=sys.stderr)
        return 2
    routes = parse_routes(a.pairs, a)

    async def run_all() -> None:
        await asyncio.gather(*(serve(r) for r in routes))

    try:
        asyncio.run(run_all())
    except KeyboardInterrupt:
        print("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())