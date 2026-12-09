"""Vercel entrypoint: exposes the FastAPI app as a serverless function.

vercel.json rewrites every path to /api/index?__p=<original path>; this wrapper restores
the original path before FastAPI routes the request.
"""
import sys
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from triage_agent.main import create_app  # noqa: E402

_app = create_app()


async def app(scope, receive, send):
    if scope.get("type") == "http":
        params = parse_qsl(scope.get("query_string", b"").decode(), keep_blank_values=True)
        original = next((v for k, v in params if k == "__p"), None)
        if original is not None:
            path = "/" + unquote(original).lstrip("/")
            rest = urlencode([(k, v) for k, v in params if k != "__p"])
            scope = {**scope, "path": path, "raw_path": path.encode(), "query_string": rest.encode()}
    await _app(scope, receive, send)
