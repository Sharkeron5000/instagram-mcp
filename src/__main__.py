import argparse
import asyncio
from pathlib import Path

import httpx
import uvicorn

from src.action.mcp import build_server, http_app
from src.runtime import Runtime
from src.action.oauth import OAuth


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", action="store_true", help="Streamable HTTP вместо stdio")
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--env-file", type=Path, help="Путь к .env с токеном Instagram")
    args = parser.parse_args()
    path = args.env_file or (Path(".env") if Path(".env").exists() else None)
    async with httpx.AsyncClient(timeout=12.0) as client:
        runtime = Runtime(client, path)
        server = build_server(client, runtime.username, runtime.host, graph=runtime.graph, history=runtime.history)
        if args.http:
            oauth = None
            if runtime.oauth_secret or runtime.owner_key:
                if runtime.mcp_token in (runtime.oauth_secret, runtime.owner_key):
                    raise ValueError("Не используйте MCP_TOKEN в настройках OAuth.")
                oauth = OAuth(runtime.host, runtime.oauth_secret, runtime.owner_key,
                              Path("/var/lib/instagram-mcp/sessions.db"))
            app = http_app(server, runtime.mcp_token, oauth)
            config = uvicorn.Config(app, host=args.bind, port=8000, access_log=False)
            async with runtime.running(http=True):
                await uvicorn.Server(config).serve()
        else:
            async with runtime.running(http=False):
                await server.run_stdio_async()


if __name__ == "__main__":
    asyncio.run(main())
