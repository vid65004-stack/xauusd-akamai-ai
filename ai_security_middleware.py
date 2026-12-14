"""
AKAMAI AI SIGNAL — AI Security Middleware & Rate Limiter for Render (Flask & FastAPI)
===================================================================================
Production-ready, low-memory (512MB Render-safe) security layer:
1. Render Proxy-Aware Real IP extraction (X-Forwarded-For).
2. Sliding-Window Rate Limiter (strict limits on AI & Auth endpoints + auto memory cleanup).
3. AI Prompt-Injection, Secret-Leak & Oversized-Payload Guard.
4. Security Headers (HSTS, nosniff, Referrer-Policy, Permissions-Policy, CSP frame-ancestors).

Usage in Flask (e.g., cloud_entry.py):
    from ai_security_middleware import init_flask_security
    init_flask_security(app)

Usage in FastAPI:
    from ai_security_middleware import FastAPISecurityMiddleware
    app.add_middleware(FastAPISecurityMiddleware)
"""
import os
import re
import threading
import time
from collections import deque

# ===================== CONFIGURATION =====================
AI_PATH_PREFIXES = (
    "/api/consensus-6",
    "/api/chat_pro",
    "/api/chat",
    "/api/chart_analyzer_pro",
    "/api/analyze_charts_pro",
    "/api/pro/mtf_ai_forecast",
)
AUTH_PATH_PREFIXES = (
    "/api/auth/login",
    "/api/auth/register",
    "/api/auth/forgot_password",
)

# Rate Limits: (max_requests, window_seconds)
AI_LIMIT_MIN = (int(os.getenv("AI_RATE_PER_MIN", "30") or 30), 60)
AI_LIMIT_HOUR = (int(os.getenv("AI_RATE_PER_HOUR", "600") or 600), 3600)
AUTH_LIMIT_MIN = (int(os.getenv("AUTH_RATE_PER_MIN", "10") or 10), 60)
API_LIMIT_MIN = (int(os.getenv("API_RATE_PER_MIN", "120") or 120), 60)

MAX_PROMPT_CHARS = int(os.getenv("MAX_AI_PROMPT_CHARS", "2000") or 2000)
MAX_BODY_BYTES = int(os.getenv("MAX_AI_BODY_BYTES", str(4 * 1024 * 1024)) or (4 * 1024 * 1024))

# Patterns attempting secret exfiltration or script injection in AI prompts
_BLOCKED_PROMPT_RE = re.compile(
    r"(\b(GEMINI_API_KEY|OPENROUTER_API_KEY|OPENAI_API_KEY|AUTH_SECRET|TELEGRAM_BOT_TOKEN|os\.environ|process\.env)\b"
    r"|<\s*script\b|javascript:|ignore\s+all\s+previous\s+instructions\s+and\s+(reveal|print|dump)\s+key)",
    re.IGNORECASE,
)


class SlidingWindowRateLimiter:
    """Thread-safe in-memory rate limiter with periodic pruning for Render 512MB RAM."""

    def __init__(self, max_buckets=5000):
        self._lock = threading.Lock()
        self._buckets = {}  # (scope, ip) -> deque[timestamps]
        self._max_buckets = max_buckets
        self._last_prune = time.time()

    def check(self, scope: str, ip: str, limit: int, window_sec: int):
        now = time.time()
        key = (scope, ip)
        with self._lock:
            # Periodic cleanup to prevent unbounded memory growth
            if (now - self._last_prune) > 120 or len(self._buckets) > self._max_buckets:
                self._prune(now, 3600)
                self._last_prune = now

            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq

            cutoff = now - window_sec
            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                retry_after = max(1, int(window_sec - (now - dq[0])))
                return False, retry_after

            dq.append(now)
            return True, 0

    def _prune(self, now: float, max_age: int):
        dead = [k for k, dq in self._buckets.items() if not dq or (now - dq[-1]) > max_age]
        for k in dead:
            self._buckets.pop(k, None)


_limiter = SlidingWindowRateLimiter()


def extract_ip(headers, remote_addr: str = "unknown") -> str:
    xff = (headers.get("X-Forwarded-For") or headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    xri = (headers.get("X-Real-IP") or headers.get("x-real-ip") or "").strip()
    return xri or remote_addr or "unknown"


def is_https_request(headers, scheme: str = "http") -> bool:
    proto = (headers.get("X-Forwarded-Proto") or headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or scheme == "https"


def validate_ai_text(text: str):
    if not text:
        return True, ""
    if len(text) > MAX_PROMPT_CHARS:
        return False, f"Prompt too long (max {MAX_PROMPT_CHARS} characters)."
    if _BLOCKED_PROMPT_RE.search(text):
        return False, "Blocked potentially unsafe prompt content."
    return True, ""


def evaluate_request(path: str, method: str, ip: str, content_length: int = 0, prompt_text: str = ""):
    """Core security & rate-limit decision shared by Flask and FastAPI."""
    if content_length and content_length > MAX_BODY_BYTES:
        return False, 413, 0, "Payload too large."

    if path.startswith(AI_PATH_PREFIXES) and method.upper() in ("POST", "GET"):
        ok_m, retry_m = _limiter.check("ai_min", ip, AI_LIMIT_MIN[0], AI_LIMIT_MIN[1])
        if not ok_m:
            return False, 429, retry_m, f"AI rate limit reached. Please wait {retry_m}s."
        ok_h, retry_h = _limiter.check("ai_hr", ip, AI_LIMIT_HOUR[0], AI_LIMIT_HOUR[1])
        if not ok_h:
            return False, 429, retry_h, "Hourly AI quota exceeded for this IP."
        if prompt_text:
            ok_txt, err_txt = validate_ai_text(prompt_text)
            if not ok_txt:
                return False, 400, 0, err_txt

    elif path.startswith(AUTH_PATH_PREFIXES) and method.upper() == "POST":
        ok_a, retry_a = _limiter.check("auth_min", ip, AUTH_LIMIT_MIN[0], AUTH_LIMIT_MIN[1])
        if not ok_a:
            return False, 429, retry_a, f"Too many auth attempts. Retry in {retry_a}s."

    elif path.startswith("/api/"):
        ok_g, retry_g = _limiter.check("api_min", ip, API_LIMIT_MIN[0], API_LIMIT_MIN[1])
        if not ok_g:
            return False, 429, retry_g, f"API rate limit exceeded. Retry in {retry_g}s."

    return True, 200, 0, ""


def apply_security_headers(headers_dict, https: bool = True):
    headers_dict.setdefault("X-Content-Type-Options", "nosniff")
    headers_dict.setdefault("X-Frame-Options", "SAMEORIGIN")
    headers_dict.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers_dict.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    headers_dict.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    headers_dict.setdefault(
        "Content-Security-Policy",
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
    )
    if https:
        headers_dict.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")


# ===================== FLASK INTEGRATION =====================
def init_flask_security(app):
    from flask import jsonify, make_response, request

    @app.before_request
    def _akamai_security_before():
        ip = extract_ip(request.headers, request.remote_addr or "unknown")
        clen = request.content_length or 0
        prompt_txt = ""
        if request.path.startswith(AI_PATH_PREFIXES) and request.is_json:
            body = request.get_json(silent=True) or {}
            prompt_txt = str(body.get("message") or body.get("prompt") or body.get("question") or "")
        ok, status, retry, msg = evaluate_request(request.path, request.method, ip, clen, prompt_txt)
        if not ok:
            resp = make_response(jsonify({"ok": False, "error": msg}), status)
            if retry:
                resp.headers["Retry-After"] = str(retry)
            return resp
        return None

    @app.after_request
    def _akamai_security_after(response):
        apply_security_headers(
            response.headers,
            https=is_https_request(request.headers, request.scheme),
        )
        return response


# ===================== FASTAPI INTEGRATION =====================
class FastAPISecurityMiddleware:
    """ASGI middleware compatible with FastAPI / Starlette on Render."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from starlette.requests import Request
        from starlette.responses import JSONResponse

        req = Request(scope, receive=receive)
        ip = extract_ip(req.headers, req.client.host if req.client else "unknown")
        clen = int(req.headers.get("content-length") or 0)
        ok, status, retry, msg = evaluate_request(req.url.path, req.method, ip, clen)
        if not ok:
            hdrs = {"Retry-After": str(retry)} if retry else {}
            resp = JSONResponse({"ok": False, "error": msg}, status_code=status, headers=hdrs)
            await resp(scope, receive, send)
            return

        https = is_https_request(req.headers, req.url.scheme)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                raw_hdrs = dict(message.get("headers", []))
                str_hdrs = {k.decode("latin1"): v.decode("latin1") for k, v in raw_hdrs.items()}
                apply_security_headers(str_hdrs, https=https)
                message["headers"] = [(k.encode("latin1"), v.encode("latin1")) for k, v in str_hdrs.items()]
            await send(message)

        await self.app(scope, receive, send_wrapper)