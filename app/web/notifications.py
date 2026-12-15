"""Short-lived, authenticated redirect messages; never use a message as an authorization proof."""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode, urlsplit
from fastapi.responses import RedirectResponse
from app.core.config import settings

LEVELS = {"success", "info", "warning", "error"}


def _signature(path, message, level, issued):
    data = json.dumps([path, message, level, issued], ensure_ascii=False, separators=(",", ":"))
    return hmac.new(settings.secret_key.encode(), ("notice:" + data).encode(), hashlib.sha256).hexdigest()


def notice_redirect(path, message="", level="success"):
    if not message:
        return RedirectResponse(path, status_code=303)
    level = level if level in LEVELS else "info"
    issued = str(int(time.time()))
    params = urlencode({"msg": message, "level": level, "notice_at": issued,
                        "notice_sig": _signature(urlsplit(path).path, message, level, issued)})
    return RedirectResponse(path + ("&" if "?" in path else "?") + params, status_code=303)


def read_notice(request):
    query = request.query_params
    msg, level, issued, sig = (query.get(x, "") for x in ("msg", "level", "notice_at", "notice_sig"))
    if not msg or level not in LEVELS or not issued.isascii() or not issued.isdecimal() or len(issued) > 12 or len(sig) != 64 or not sig.isascii():
        return None, "info"
    age = time.time() - int(issued)
    if age < -5 or age > 300 or not hmac.compare_digest(sig, _signature(request.url.path, msg, level, issued)):
        return None, "info"
    return msg, level
