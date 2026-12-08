import argparse
import asyncio
import datetime
import hmac
import io
import ipaddress
import json
import collections
import logging
import os
import re
import secrets
import signal
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import aiohttp
import requests
import httpx
from aiohttp import ClientConnectorError
from aiohttp.client_exceptions import ClientError
from dotenv import load_dotenv

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

BASE_DIR = Path(__file__).resolve().parent


class Settings:
    """
    Configuration settings for the Nebula application, loaded from environment variables with sensible defaults.

    Attributes:
        controller_host (str): Hostname or IP address of the Nebula controller service.
        controller_port (int): Port on which the Nebula controller listens (default: 5050).
        resources_threshold (float): Threshold for resource usage alerts (default: 0.0).
        port (int): Port for the Nebula frontend service (default: 8080).
        production (bool): Whether the application is running in production mode.
        advanced_analytics (bool): Whether advanced analytics features are enabled.
        host_platform (str): Underlying host operating platform (e.g., 'unix').
        log_dir (str): Directory path where application logs are stored.
        config_dir (str): Directory path for general configuration files.
        cert_dir (str): Directory path for SSL/TLS certificates.
        root_host_path (str): Root path on the host for volume mounting.
        config_frontend_dir (str): Subdirectory for frontend-specific configuration (default: 'config').
        env_file (str): Path to the environment file to load additional variables (default: '.env').
        statistics_port (int): Port for the statistics/metrics endpoint (default: 8080).
        PERMANENT_SESSION_LIFETIME (datetime.timedelta): Duration for session permanence (default: 60 minutes).
        templates_dir (str): Directory name containing template files (default: 'templates').
        frontend_log (str): File path for the frontend log output.
    """

    controller_host: str = os.environ.get("NEBULA_CONTROLLER_HOST")
    controller_port: int = os.environ.get("NEBULA_CONTROLLER_PORT", 5050)
    controller_scheme: str = os.environ.get("NEBULA_CONTROLLER_SCHEME", "http")
    controller_public_endpoint: str = os.environ.get("NEBULA_CONTROLLER_PUBLIC_ENDPOINT", "")
    resources_threshold: float = 0.0
    port: int = os.environ.get("NEBULA_FRONTEND_PORT", 8080)
    production: bool = os.environ.get("NEBULA_PRODUCTION", "False") == "True"
    advanced_analytics: bool = os.environ.get("NEBULA_ADVANCED_ANALYTICS", "False") == "True"
    host_platform: str = os.environ.get("NEBULA_HOST_PLATFORM", "unix")
    log_dir: str = os.environ.get("NEBULA_LOGS_DIR")
    config_dir: str = os.environ.get("NEBULA_CONFIG_DIR")
    cert_dir: str = os.environ.get("NEBULA_CERTS_DIR")
    root_host_path: str = os.environ.get("NEBULA_ROOT_HOST")
    config_frontend_dir: str = os.environ.get("NEBULA_CONFIG_FRONTEND_DIR", "config")
    env_file: str = os.environ.get("NEBULA_ENV_PATH", ".env")
    statistics_port: int = os.environ.get("NEBULA_STATISTICS_PORT", 8080)
    PERMANENT_SESSION_LIFETIME: datetime.timedelta = datetime.timedelta(minutes=60)
    templates_dir: str = str(BASE_DIR / "templates")
    frontend_log: str = os.environ.get("NEBULA_FRONTEND_LOG", "")


def _resolve_frontend_log() -> str:
    """
    Return a writable path for the frontend log file.

    Uses NEBULA_FRONTEND_LOG when set. Otherwise it prefers ``app/logs`` inside
    the repository (the convention used by the Docker deployment) and falls back
    to ``/tmp`` when that location is not writable, so importing the app never
    fails because of an unwritable log path.

    Returns:
        str: Absolute path of the frontend log file.
    """
    configured = str(os.environ.get("NEBULA_FRONTEND_LOG") or "").strip()
    if configured:
        Path(configured).expanduser().parent.mkdir(parents=True, exist_ok=True)
        return configured
    candidate = BASE_DIR.parent.parent / "app" / "logs" / "frontend.log"
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        with open(candidate, "a", encoding="utf-8"):
            pass
        return str(candidate)
    except OSError:
        fallback = Path("/tmp/nebula-frontend.log")
        fallback.parent.mkdir(parents=True, exist_ok=True)
        return str(fallback)


settings = Settings()
settings.frontend_log = _resolve_frontend_log()

Path(settings.frontend_log).expanduser().parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(settings.frontend_log, mode="w"),
    ],
)

uvicorn_loggers = ["uvicorn", "uvicorn.error", "uvicorn.access"]
for logger_name in uvicorn_loggers:
    logger = logging.getLogger(logger_name)
    logger.propagate = False  # Prevent duplicate logs
    handler = logging.FileHandler(settings.frontend_log, mode="a")
    handler.setFormatter(logging.Formatter("[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s"))
    logger.addHandler(handler)

if os.path.exists(settings.env_file):
    logging.info(f"Loading environment variables from {settings.env_file}")
    load_dotenv(settings.env_file, override=True)

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from nebula.config.defaults import (
    RETRY_BASE_S,
    RETRY_FACTOR,
    RETRY_JITTER,
    RETRY_MAX,
    RETRY_MAX_DELAY_S,
    SERIES_DEFAULT_POINTS,
    SMAC_CHAT_MODEL,
    SMAC_MAX_TOKENS,
    SMAC_REASONING_EFFORT,
    SMAC_TIMEOUT_S,
)
from nebula.frontend.smac_chat import ROLE_ADMIN, ROLE_OPERATOR, require_role
from nebula.utils import EnvUtils, FileUtils

logging.info(f"🚀  Starting Nebula Frontend on port {settings.port}")

logging.info(f"NEBULA_PRODUCTION: {settings.production}")

if "SECRET_KEY" not in os.environ:
    if settings.production:
        raise RuntimeError(
            "SECRET_KEY must be set explicitly when NEBULA_PRODUCTION=True "
            "(generate with: python -c 'import secrets; print(secrets.token_hex(32))')"
        )
    logging.info("Generating SECRET_KEY")
    import secrets as _secrets

    os.environ["SECRET_KEY"] = _secrets.token_hex(32)
    logging.info(f"Saving SECRET_KEY to {settings.env_file}")
    with open(settings.env_file, "a") as f:
        f.write(f"SECRET_KEY={os.environ['SECRET_KEY']}\n")
else:
    logging.info("SECRET_KEY already set")

_cors_origins = [o.strip() for o in os.environ.get("NEBULA_CORS_ORIGINS", "").split(",") if o.strip()]

app = FastAPI()
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SECRET_KEY"),
    session_cookie=os.environ.get("NEBULA_SESSION_COOKIE", f"session_{settings.port}"),
    https_only=settings.production,
    same_site="lax",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/platform/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


HISTORIC_MAX = 1000


class ConnectionManager:
    """
    Manages WebSocket client connections, broadcasts messages to all connected clients, and retains a history of exchanged messages.

    Attributes:
        historic_messages (dict[str, dict]): Stores each received or broadcast message keyed by timestamp (formatted as "%Y-%m-%d %H:%M:%S").
        active_connections (list[WebSocket]): List of currently open WebSocket connections.

    Methods:
        async connect(websocket: WebSocket):
            Accepts a new WebSocket connection, registers it, and broadcasts a control message indicating the new client count.
        disconnect(websocket: WebSocket):
            Removes the specified WebSocket from the active connections list if present.
        add_message(message: str):
            Parses the incoming JSON-formatted message string, timestamps it, and adds it to historic_messages.
        async send_personal_message(message: str, websocket: WebSocket):
            Sends a text message to a single WebSocket; on connection closure, cleans up the connection.
        async broadcast(message: str):
            Logs the message via add_message, then iterates through active_connections to send the message to all clients;
            collects and removes any connections that have been closed or error out, logging exceptions as needed.
        get_historic() -> dict[str, dict]:
            Returns the full history of timestamped messages.
    """

    def __init__(self):
        self.historic_messages = collections.deque(maxlen=HISTORIC_MAX)
        self.active_connections: list[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        message = {
            "type": "control",
            "message": f"Client #{len(self.active_connections)} connected",
        }
        try:
            await self.broadcast(json.dumps(message))
        except:
            pass

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    def add_message(self, message):
        current_timestamp = datetime.datetime.fromtimestamp(time.time()).strftime("%Y-%m-%d %H:%M:%S")
        try:
            parsed = json.loads(message)
        except (json.JSONDecodeError, TypeError):
            parsed = message
        self.historic_messages.append((current_timestamp, parsed))

    async def send_personal_message(self, message: str, websocket: WebSocket):
        try:
            await websocket.send_text(message)
        except RuntimeError:
            # Connection was closed, remove it from active connections
            self.disconnect(websocket)

    async def broadcast(self, message: str):
        self.add_message(message)
        disconnected_websockets = []

        for connection in self.active_connections:
            try:
                await connection.send_text(message)
            except RuntimeError:
                # Mark connection for removal
                disconnected_websockets.append(connection)
            except Exception as e:
                logging.exception(f"Error broadcasting message: {e}")
                disconnected_websockets.append(connection)

        # Remove disconnected websockets
        for websocket in disconnected_websockets:
            self.disconnect(websocket)

    def get_historic(self):
        return [{"timestamp": ts, "message": msg} for ts, msg in self.historic_messages]


manager = ConnectionManager()


@app.websocket("/platform/ws/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: int):
    """
    WebSocket endpoint for real-time chat at /platform/ws/{client_id}.

    Parameters:
        websocket (WebSocket): The client's WebSocket connection instance.
        client_id (int): Unique identifier for the connecting client.

    Functionality:
        - On connection: registers the client via manager.connect(websocket).
        - Message loop: awaits incoming text frames, wraps each in a control message including the client_id, and broadcasts to all active clients using manager.broadcast().
        - On WebSocketDisconnect: deregisters the client via manager.disconnect(websocket) and broadcasts a "client left" control message.
        - Error handling: logs exceptions during broadcast or any unexpected WebSocket errors, ensuring the connection is cleaned up on failure.
    """
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            message = {
                "type": "control",
                "message": f"Client #{client_id} says: {data}",
            }
            try:
                await manager.broadcast(json.dumps(message))
            except Exception as e:
                logging.exception(f"Error broadcasting message: {e}")
    except WebSocketDisconnect:
        manager.disconnect(websocket)
        try:
            message = {"type": "control", "message": f"Client #{client_id} left the chat"}
            await manager.broadcast(json.dumps(message))
        except Exception as e:
            logging.exception(f"Error broadcasting disconnect message: {e}")
    except Exception as e:
        logging.exception(f"WebSocket error: {e}")
        manager.disconnect(websocket)


templates = Jinja2Templates(directory=settings.templates_dir)

# Config inyectada a window.NebulaConfig + versión de estáticos (?v=): una sola
# fuente (env NEBULA_*), sin fechas literales en los templates.
from nebula.config import defaults as _frontend_defaults

templates.env.globals.update(
    static_v=_frontend_defaults.STATIC_VERSION,
    nebula_config={
        "pollMs": _frontend_defaults.FRONTEND_POLL_MS,
        "copyResetMs": _frontend_defaults.COPY_RESET_MS,
        "histMaxMsg": _frontend_defaults.HIST_MAX_MSG,
        "histMaxSc": _frontend_defaults.HIST_MAX_SC,
        "histMaxLen": _frontend_defaults.HIST_MAX_LEN,
        "sseMaxWaitS": _frontend_defaults.SSE_MAX_WAIT_S,
        "ssePollS": _frontend_defaults.SSE_POLL_S,
        "breakpointDock": _frontend_defaults.BREAKPOINT_DOCK,
        "chipsMax": _frontend_defaults.CHAT_CHIPS_MAX,
        "chatReadyResetMs": _frontend_defaults.CHAT_READY_RESET_MS,
        "monitorPollMs": _frontend_defaults.MONITOR_POLL_MS,
        "monitorQueueMs": _frontend_defaults.MONITOR_QUEUE_MS,
        "monitorStaleBaseMs": _frontend_defaults.MONITOR_STALE_BASE_MS,
        "monitorStalePerNodeMs": _frontend_defaults.MONITOR_STALE_PER_NODE_MS,
        "topoHeightPx": _frontend_defaults.TOPO_HEIGHT_PX,
        "firebase": {
            "apiKey": _frontend_defaults.FIREBASE_API_KEY,
            "authDomain": _frontend_defaults.FIREBASE_AUTH_DOMAIN,
            "projectId": _frontend_defaults.FIREBASE_PROJECT_ID,
        },
        "gtagId": _frontend_defaults.GTAG_ID,
    },
)


def datetimeformat(value, format="%B %d, %Y %H:%M"):
    """
    Formats a datetime string into a specified output format.

    Parameters:
        value (str): Input datetime string in "%Y-%m-%d %H:%M:%S" format.
        format (str): Desired output datetime format (default: "%B %d, %Y %H:%M").

    Returns:
        str: The datetime string formatted according to the provided format.
    """
    return datetime.datetime.strptime(value, "%Y-%m-%d %H:%M:%S").strftime(format)


def add_global_context(request: Request):
    """
    Add global context variables for template rendering.

    Parameters:
        request (Request): The incoming request object.

    Returns:
        dict[str, bool]:
            is_production: Flag indicating if the application is running in production mode.
    """
    return {
        "is_production": settings.production,
    }


templates.env.filters["datetimeformat"] = datetimeformat
templates.env.globals.update(add_global_context=add_global_context)


def get_session(request: Request) -> dict:
    """
    Retrieve the session data associated with the incoming request.

    Parameters:
        request (Request): The HTTP request object containing session information.

    Returns:
        dict: The session data dictionary stored in the request.
    """
    return request.session


def _safe_login_redirect(next_url: str | None) -> str:
    """Return a local platform URL for continuing after login."""
    if not next_url:
        return "/platform"

    parsed = urlsplit(next_url)
    if parsed.scheme or parsed.netloc or not (parsed.path == "/platform" or parsed.path.startswith("/platform/")):
        return "/platform"
    return parsed.geturl()


SCENARIO_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
FIREBASE_LOOKUP_URL = "https://identitytoolkit.googleapis.com/v1/accounts:lookup"


def _validate_scenario_name(scenario_name: str) -> str:
    """
    Return the scenario name when it is safe to use in a path, else raise 400.

    Parameters:
        scenario_name (str): Scenario name taken from the request path.

    Returns:
        str: The validated scenario name.

    Raises:
        HTTPException: 400 Bad Request when the name is empty or contains unsafe characters.
    """
    if not scenario_name or not SCENARIO_NAME_RE.fullmatch(scenario_name):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid scenario name")
    return scenario_name


def _require_session_role(session: dict, *allowed: str) -> str:
    """
    Return the session role when the user is authenticated and holds an allowed role.

    Parameters:
        session (dict): Session data extracted via dependency.
        allowed (str): Roles accepted for the operation.

    Returns:
        str: The resolved role of the current user.

    Raises:
        HTTPException: 401 Unauthorized when there is no session, 403 Forbidden for a wrong role.
    """
    if "user" not in session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")
    try:
        return require_role(session, *allowed)
    except PermissionError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        ) from error


CONTROLLER_TOKEN_ENV = "NEBULA_CONTROLLER_TOKEN"


def _controller_token() -> str:
    """
    Return the internal controller service token, empty when unset.

    Returns:
        str: The configured token or an empty string when not configured.
    """
    return str(os.environ.get(CONTROLLER_TOKEN_ENV) or "").strip()


def _controller_request_headers() -> dict[str, str]:
    """
    Return the headers carrying the internal controller service token.

    Returns:
        dict[str, str]: Authorization header when the token is configured, empty otherwise.
    """
    token = _controller_token()
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def controller_base_url() -> str:
    """
    Return the base URL used to reach the controller service.

    Resolution order: NEBULA_CONTROLLER_PUBLIC_ENDPOINT (absolute URL, used
    as-is), otherwise scheme://host[:port] built from NEBULA_CONTROLLER_SCHEME,
    NEBULA_CONTROLLER_HOST and NEBULA_CONTROLLER_PORT.

    Returns:
        str: The controller base URL without a trailing slash.
    """
    endpoint = str(os.environ.get("NEBULA_CONTROLLER_PUBLIC_ENDPOINT") or "").strip().rstrip("/")
    if endpoint:
        return endpoint
    scheme = str(os.environ.get("NEBULA_CONTROLLER_SCHEME") or settings.controller_scheme or "http")
    scheme = scheme.strip().rstrip(":/").lower() or "http"
    host = str(os.environ.get("NEBULA_CONTROLLER_HOST") or settings.controller_host or "").strip()
    if not host:
        host = "127.0.0.1"
    try:
        port = int(os.environ.get("NEBULA_CONTROLLER_PORT") or settings.controller_port)
    except (TypeError, ValueError):
        port = 5050
    if port in (80, 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _presented_token(request: Request) -> str:
    """
    Return the bearer or custom header token presented by the caller, empty when absent.

    Parameters:
        request (Request): FastAPI request object containing the headers.

    Returns:
        str: The presented token or an empty string when missing.
    """
    authorization = str(request.headers.get("authorization") or "")
    parts = authorization.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return str(request.headers.get("x-nebula-token") or "").strip()


def _internal_service_authorized(request: Request) -> bool:
    """
    Return True when the caller presents a valid internal service token.

    Parameters:
        request (Request): FastAPI request object containing the headers.

    Returns:
        bool: True when a valid controller service token was presented.
    """
    expected = _controller_token()
    presented = _presented_token(request)
    if not expected or not presented:
        return False
    return hmac.compare_digest(presented, expected)


def _require_internal_or_session(request: Request, session: dict, *allowed: str) -> None:
    """
    Accept either a valid internal service token or an authenticated session with an allowed role.

    Parameters:
        request (Request): FastAPI request object containing the headers.
        session (dict): Session data extracted via dependency.
        allowed (str): Roles accepted for the operation.

    Raises:
        HTTPException: 401 Unauthorized or 403 Forbidden.
    """
    if _internal_service_authorized(request):
        return
    _require_session_role(session, *allowed)


class UserData:
    """
    Holds runtime state and synchronization events for user-specific scenario execution.

    Attributes:
        nodes_registration (dict): Mapping of node identifiers to their registration data.
        scenarios_list (list): Ordered list of scenario identifiers or objects to be executed.
        scenarios_list_length (int): Total number of scenarios in scenarios_list.
        scenarios_finished (int): Count of scenarios that have completed execution.
        nodes_finished (list): List of node identifiers that have finished processing.
        stop_all_scenarios_event (asyncio.Event): Event used to signal all scenarios should be halted.
        finish_scenario_event (asyncio.Event): Event used to signal a single scenario has finished.
    """

    def __init__(self):
        self.nodes_registration = {}
        self.scenarios_list = []
        self.scenarios_list_length = 0
        self.scenarios_finished = 0
        self.nodes_finished = []
        self.stop_all_scenarios_event = asyncio.Event()
        self.finish_scenario_event = asyncio.Event()


user_data_store = {}


# Detect CTRL+C from parent process
async def signal_handler(signal, frame):
    """
    Asynchronous signal handler for Ctrl+C (SIGINT) in the frontend.

    Logs the interrupt event, schedules all scenarios to be marked as finished by creating an asyncio task for `scenario_set_status_to_finished(all=True)`, and then exits the process.

    Parameters:
        signal (int): The signal number received (e.g., signal.SIGINT).
        frame (types.FrameType): The current stack frame at the moment the signal was handled.
    """
    logging.info("You pressed Ctrl+C [frontend]!")
    asyncio.get_event_loop().create_task(scenario_set_status_to_finished(all=True))
    sys.exit(0)


signal.signal(signal.SIGINT, signal_handler)


def _wants_json(request: Request) -> bool:
    """True when the caller expects JSON (API/fetch), not an HTML page."""
    path = request.url.path
    if path.startswith("/platform/api/") or path.startswith("/platform/smac/"):
        return True
    if "application/json" in request.headers.get("accept", "").lower():
        return True
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and \
            "application/json" in request.headers.get("content-type", "").lower():
        return True
    return request.headers.get("x-requested-with", "").lower() == "xmlhttprequest"


@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    """
    Custom HTTP exception handler for Starlette applications.

    Parameters:
        request (Request): The incoming HTTP request object.
        exc (StarletteHTTPException): The HTTP exception instance containing the status code to handle.

    Functionality:
        - For API/fetch requests always returns JSON, so clients never try to
          parse an HTML error page (the old behaviour produced
          ``JSON.parse: unexpected character`` in the chat UI).
        - For browser navigation, renders the matching HTML error page for
          specific status codes (401, 403, 404, 405, 413).

    Returns:
        Response: Either a TemplateResponse for navigation or a JSON response
        with the error details.
    """
    if _wants_json(request):
        return JSONResponse(
            {"detail": exc.detail, "error": exc.detail, "status_code": exc.status_code},
            status_code=exc.status_code,
            headers=getattr(exc, "headers", None),
        )
    context = {"request": request, "session": request.session}
    if exc.status_code == status.HTTP_401_UNAUTHORIZED:
        return templates.TemplateResponse("401.html", context, status_code=exc.status_code)
    elif exc.status_code == status.HTTP_403_FORBIDDEN:
        return templates.TemplateResponse("403.html", context, status_code=exc.status_code)
    elif exc.status_code == status.HTTP_404_NOT_FOUND:
        return templates.TemplateResponse("404.html", context, status_code=exc.status_code)
    elif exc.status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
        return templates.TemplateResponse("405.html", context, status_code=exc.status_code)
    elif exc.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE:
        return templates.TemplateResponse("413.html", context, status_code=exc.status_code)
    return JSONResponse({"detail": exc.detail, "status_code": exc.status_code}, status_code=exc.status_code)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Return JSON for unhandled API errors instead of Starlette's plain text.

    Without this, a 500 reaches the chat UI as ``Internal Server Error`` and
    the client fails while parsing it as JSON. The traceback is still logged.
    """
    logging.exception("Unhandled error on %s %s", request.method, request.url.path)
    if _wants_json(request):
        return JSONResponse(
            {"detail": "Internal Server Error", "error": "Internal Server Error", "status_code": 500},
            status_code=500,
        )
    return PlainTextResponse("Internal Server Error", status_code=500)


async def retry_with_backoff(
    func, *args, max_retries=RETRY_MAX, initial_delay=RETRY_BASE_S
):
    """
    Retry a function with exponential backoff + jitter.

    Retries connection errors, timeouts and 429/503 statuses. Delays are
    capped at RETRY_MAX_DELAY_S to avoid hanging requests.

    Args:
        func: The async function to retry
        *args: Arguments to pass to the function
        max_retries: Maximum number of retry attempts
        initial_delay: Initial delay between retries in seconds

    Returns:
        The result of the function if successful

    Raises:
        The last exception if all retries fail
    """
    import random as _random

    delay = initial_delay
    last_exception = None

    for attempt in range(max_retries):
        try:
            return await func(*args)
        except (ClientConnectorError, ClientError, TimeoutError) as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if isinstance(e, ClientError) and status not in (None, 429, 503):
                raise
            last_exception = e
            if attempt < max_retries - 1:
                wait = min(delay, RETRY_MAX_DELAY_S)
                wait += _random.uniform(0, RETRY_JITTER * wait)
                logging.warning(
                    f"Connection attempt {attempt + 1} failed: {e!s}. Retrying in {wait:.1f} seconds..."
                )
                await asyncio.sleep(wait)
                delay = min(delay * RETRY_FACTOR, RETRY_MAX_DELAY_S)
            else:
                logging.exception(f"All {max_retries} connection attempts failed")
                raise last_exception


async def controller_get(url):
    """
    Fetch JSON data from a remote controller endpoint via asynchronous HTTP GET.

    Parameters:
        url (str): The full URL of the controller API endpoint.

    Returns:
        Any: Parsed JSON response when the HTTP status code is 200.

    Raises:
        HTTPException: If the response status is not 200, raises with the response status code and an error detail.
    """

    async def _get():
        async with aiohttp.ClientSession() as session, session.get(url, headers=_controller_request_headers()) as response:
            if response.status == 200:
                return await response.json()
            else:
                raise HTTPException(status_code=response.status, detail="Error fetching data")

    return await retry_with_backoff(_get)


async def controller_post(url, data=None):
    """
    Asynchronously send a JSON payload via HTTP POST to a controller endpoint and parse the response.

    Parameters:
        url (str): The full URL of the controller API endpoint.
        data (Any, optional): JSON-serializable payload to include in the POST request (default: None).

    Returns:
        Any: Parsed JSON response when the HTTP status code is 200.

    Raises:
        HTTPException: If the response status is not 200, with the status code and an error detail.
    """

    async def _post():
        async with aiohttp.ClientSession() as session, session.post(url, json=data, headers=_controller_request_headers()) as response:
            if response.status == 200:
                return await response.json()
            else:
                detail = await response.text()
                raise HTTPException(status_code=response.status, detail=detail)

    return await retry_with_backoff(_post)


async def get_available_gpus():
    """
    Fetch the list of available GPUs from the controller service.

    Returns:
        Any: Parsed JSON response containing available GPU information.

    Raises:
        HTTPException: If the underlying HTTP request fails.
    """
    url = f"{controller_base_url()}/available_gpus"
    return await controller_get(url)


async def get_least_memory_gpu():
    """
    Fetch the GPU with the least memory usage from the controller service.

    Returns:
        Any: Parsed JSON response with details of the GPU having the least memory usage.

    Raises:
        HTTPException: If the underlying HTTP request fails.
    """
    url = f"{controller_base_url()}/least_memory_gpu"
    return await controller_get(url)


# ─────────────────────────────────────────────
# Node discovery helpers
# ─────────────────────────────────────────────
@app.get("/platform/api/discover-vpn", response_class=JSONResponse)
async def frontend_discover_vpn(session: dict = Depends(get_session)):
    """
    Proxy endpoint that forwards a node-discovery request from the frontend
    to the internal controller, then returns the JSON result back to the client.
    Requires the user to be logged in.
    """

    # 1) Enforce authentication
    if "user" not in session:
        # If there's no user in session, return HTTP 401 Unauthorized
        raise HTTPException(status_code=401, detail="Login required")

    # 2) Build the controller URL (using host/port from settings)
    url = f"{controller_base_url()}/discover-vpn"

    try:
        # 3) Call the controller's /discover-vpn endpoint
        data = await controller_get(url)

        # 4) Return whatever JSON the controller gave us
        return JSONResponse(content=data)

    except HTTPException as e:
        # 5) If the controller itself raised an HTTPException, propagate it as-is
        raise e

    except Exception as e:
        # 6) For any other error, log it and return a generic 500 response
        logging.exception(f"Error proxying discover-vpn: {e}")
        raise HTTPException(status_code=500, detail="Error discovering nodes")


@app.get("/platform/api/physical/state/{ip}", response_class=JSONResponse)
async def proxy_physical_state(ip: str, request: Request, session: dict = Depends(get_session)):
    """
    Forward the request to the controller so the frontend
    can query a node state without exposing controller host/port
    to the browser.

    Parameters:
        ip (str): IP address of the node to query.
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: The node state reported by the controller.

    Raises:
        HTTPException: 401 Unauthorized when there is no session.
        HTTPException: 403 Forbidden when the role is not allowed.
        HTTPException: 400 Bad Request when the address is invalid or not private.
    """
    _require_internal_or_session(request, session, ROLE_ADMIN, ROLE_OPERATOR)
    try:
        address = ipaddress.ip_address(ip)
    except ValueError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid IP address") from error
    if not address.is_private:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only private IP addresses are allowed")

    url = f"{controller_base_url()}/physical/state/{ip}"
    return await controller_get(url)


async def physical_nodes_available(ips: list[str]) -> bool:
    """
    Return True only if *every* ip answered with {"running": false}.
    Any error or timeout counts as *not available*.
    """
    tasks = [
        controller_get(f"{controller_base_url()}/physical/state/{ip}")
        for ip in ips
    ]
    states = await asyncio.gather(*tasks, return_exceptions=True)

    for st in states:
        if not isinstance(st, dict):
            return False
        if st.get("running") is True:
            return False
    return True


async def deploy_scenario(scenario_data, role, user):
    """
    Deploy a new scenario on the controller with the given parameters.

    Parameters:
        scenario_data (Any): Data payload describing the scenario to run.
        role (str): Role identifier for the scenario execution.
        user (str): Username initiating the deployment.

    Returns:
        Any: Parsed JSON response confirming scenario deployment.

    Raises:
        HTTPException: If the underlying HTTP POST request fails.
    """
    url = f"{controller_base_url()}/scenarios/run"
    data = {"scenario_data": scenario_data, "role": role, "user": user}
    return await controller_post(url, data)


async def stop_scenario_by_name(scenario_name, username, all=False):
    """
    Stops a running scenario via the NEBULA controller.

    This function sends an HTTP POST request to the controller to stop a specific scenario.
    It can stop only the nodes associated with a particular user, or all nodes in the scenario
    if specified.

    Args:
        scenario_name (str): The name of the scenario to be stopped.
        username (str): The username requesting the scenario to be stopped.
        all (bool, optional): If True, stops all nodes in the scenario regardless of the user.
            Defaults to False.

    Returns:
        dict: Response from the controller indicating the result of the operation.

    Raises:
        HTTPException: If the request to the controller fails or returns an error.
    """
    url = f"{controller_base_url()}/scenarios/stop"
    data = {"scenario_name": scenario_name, "username": username, "all": all}
    return await controller_post(url, data)


async def get_scenarios(user, role):
    """
    Retrieve all scenarios available for a specific user and role.

    Parameters:
        user (str): Username to query scenarios for.
        role (str): Role identifier to filter scenarios.

    Returns:
        Any: Parsed JSON response listing available scenarios.

    Raises:
        HTTPException: If the underlying HTTP GET request fails.
    """
    url = f"{controller_base_url()}/scenarios/{user}/{role}"
    return await controller_get(url)


async def scenario_update_record(scenario_name, start_time, end_time, scenario, status, role, username):
    """
    Update the record of a scenario's execution status on the controller.

    Parameters:
        scenario_name (str): Unique name of the scenario.
        start_time (str): ISO-formatted start timestamp.
        end_time (str): ISO-formatted end timestamp.
        scenario (Any): Scenario payload or identifier.
        status (str): New status value (e.g., 'running', 'finished').
        role (str): Role associated with the scenario.
        username (str): User who ran or updated the scenario.

    Raises:
        HTTPException: If the underlying HTTP POST request fails.
    """
    url = f"{controller_base_url()}/scenarios/update"
    data = {
        "scenario_name": scenario_name,
        "start_time": start_time,
        "end_time": end_time,
        "scenario": scenario,
        "status": status,
        "role": role,
        "username": username,
    }
    await controller_post(url, data)


async def scenario_set_status_to_finished(scenario_name, all=False):
    """
    Mark one or all scenarios as finished on the controller.

    Parameters:
        scenario_name (str): Name of the scenario to update.
        all (bool): If True, mark all scenarios as finished; otherwise only the named one.

    Raises:
        HTTPException: If the underlying HTTP POST request fails.
    """
    url = f"{controller_base_url()}/scenarios/set_status_to_finished"
    data = {"scenario_name": scenario_name, "all": all}
    await controller_post(url, data)


async def remove_scenario_by_name(scenario_name):
    """
    Remove a scenario by name from the controller's records.

    Parameters:
        scenario_name (str): Name of the scenario to remove.

    Raises:
        HTTPException: If the underlying HTTP POST request fails.
    """
    url = f"{controller_base_url()}/scenarios/remove"
    data = {"scenario_name": scenario_name}
    await controller_post(url, data)


async def check_scenario_with_role(role, scenario_name):
    """
    Check if a specific scenario is allowed for the session's role.

    Parameters:
        session (dict): Session data containing at least a 'role' key.
        scenario_name (str): Name of the scenario to check.

    Returns:
        bool: True if the scenario is allowed for the role, False otherwise.

    Raises:
        HTTPException: If the underlying HTTP GET request fails.
    """
    url = f"{controller_base_url()}/scenarios/check/{role}/{scenario_name}"
    check_data = await controller_get(url)
    return check_data.get("allowed", False)


async def get_scenario_by_name(scenario_name):
    """
    Fetch the details of a scenario by name from the controller.

    Parameters:
        scenario_name (str): Name of the scenario to retrieve.

    Returns:
        Any: Parsed JSON response with scenario details.

    Raises:
        HTTPException: If the underlying HTTP GET request fails.
    """
    url = f"{controller_base_url()}/scenarios/{scenario_name}"
    return await controller_get(url)


async def get_running_scenarios(get_all=False):
    """
    Retrieve a list of currently running scenarios.

    Parameters:
        get_all (bool): If True, include all running scenarios; if False, apply default filtering.

    Returns:
        Any: Parsed JSON response listing running scenarios.

    Raises:
        HTTPException: If the underlying HTTP GET request fails.
    """
    url = f"{controller_base_url()}/scenarios/running?get_all={get_all}"
    return await controller_get(url)


async def list_nodes_by_scenario_name(scenario_name):
    """
    List all nodes associated with a given scenario.

    Parameters:
        scenario_name (str): Name of the scenario to list nodes for.

    Returns:
        Any: Parsed JSON response containing node details.

    Raises:
        HTTPException: If the underlying HTTP GET request fails.
    """
    url = f"{controller_base_url()}/nodes/{scenario_name}"
    return await controller_get(url)


async def remove_nodes_by_scenario_name(scenario_name):
    """
    Remove all nodes associated with a scenario from the controller records.

    Parameters:
        scenario_name (str): Name of the scenario whose nodes should be removed.

    Raises:
        HTTPException: If the underlying HTTP POST request fails.
    """
    url = f"{controller_base_url()}/nodes/remove"
    data = {"scenario_name": scenario_name}
    await controller_post(url, data)


async def get_notes(scenario_name):
    """
    Fetch saved notes for a specific scenario.

    Parameters:
        scenario_name (str): Name of the scenario to retrieve notes for.

    Returns:
        Any: Parsed JSON response containing the notes.

    Raises:
        HTTPException: If the underlying HTTP GET request fails.
    """
    url = f"{controller_base_url()}/notes/{scenario_name}"
    return await controller_get(url)


async def save_notes(scenario_name, notes):
    """
    Save or update notes for a specific scenario on the controller.

    Parameters:
        scenario_name (str): Name of the scenario to attach notes to.
        notes (Any): Content of the notes to be saved.

    Raises:
        HTTPException: If the underlying HTTP POST request fails.
    """
    url = f"{controller_base_url()}/notes/update"
    data = {"scenario_name": scenario_name, "notes": notes}
    await controller_post(url, data)


async def remove_note(scenario_name):
    """
    Remove notes for a specific scenario from the controller.

    Parameters:
        scenario_name (str): Name of the scenario whose notes should be removed.

    Raises:
        HTTPException: If the underlying HTTP POST request fails.
    """
    url = f"{controller_base_url()}/notes/remove"
    data = {"scenario_name": scenario_name}
    await controller_post(url, data)


async def list_users(allinfo=True):
    """
    Retrieves the list of users by calling the controller endpoint.

    Parameters:
    - all_info (bool): If True, retrieves detailed information for each user.

    Returns:
    - A list of users, as provided by the controller.
    """
    url = f"{controller_base_url()}/user/list?all_info={allinfo}"
    data = await controller_get(url)
    user_list = data["users"]

    return user_list


async def get_user_by_scenario_name(scenario_name):
    """
    Fetch user data for a given scenario from the controller.

    Parameters:
    - scenario_name (str): The name of the scenario whose user data to retrieve.

    Returns:
    - dict: The user data associated with the specified scenario.
    """
    url = f"{controller_base_url()}/user/{scenario_name}"
    return await controller_get(url)


async def add_user(user, password, role):
    """
    Create a new user via the controller endpoint.

    Parameters:
    - user (str): The username for the new user.
    - password (str): The password for the new user.
    - role (str): The role assigned to the new user.

    Returns:
    - None
    """
    url = f"{controller_base_url()}/user/add"
    data = {"user": user, "password": password, "role": role}
    await controller_post(url, data)


async def update_user(user, password, role):
    """
    Update an existing user's credentials and role via the controller endpoint.

    Parameters:
    - user (str): The username to update.
    - password (str): The new password for the user.
    - role (str): The new role to assign to the user.

    Returns:
    - None
    """
    url = f"{controller_base_url()}/user/update"
    data = {"user": user, "password": password, "role": role}
    await controller_post(url, data)


async def get_users_roles():
    """
    Retrieves who administers the platform, according to the users database.

    The platform administrator is the first registered user, so the answer
    comes from the database and not from a hardcoded username.

    Returns:
        dict: {"users": [...], "platform_admin": str | None, "first_registered": str | None}
    """
    url = f"{controller_base_url()}/users/roles"
    return await controller_get(url)


async def persist_admin_password(username: str, password: str) -> None:
    """
    Refleja en el ``.env`` la password del administrador de la plataforma.

    El ``.env`` es lo que el lanzador muestra al operador y lo que el controller
    toma como referencia al arrancar. Si no se actualiza aqui, un reinicio
    devolveria la password antigua y el cambio hecho en la UI se perderia.

    Solo se refleja si el usuario es el administrador de la plataforma segun la
    base de datos (el primer usuario registrado); ningun nombre esta fijo en el
    codigo.

    Args:
    - username (str): Usuario cuya password ha cambiado.
    - password (str): Nueva password.

    Returns:
    - None
    """
    try:
        info = await get_users_roles()
    except Exception as e:
        logging.warning(f"No se pudo resolver el administrador de la plataforma: {e!s}")
        return

    admin = (info.get("platform_admin") or "").strip()
    if not admin or admin.upper() != username.strip().upper():
        return
    if EnvUtils.persist_credentials(settings.env_file, admin, password):
        logging.info(f"Password de '{admin}' reflejada en {settings.env_file}")



async def delete_user(user):
    """
    Delete an existing user via the controller endpoint.

    Parameters:
    - user (str): The username of the user to delete.

    Returns:
    - None
    """
    url = f"{controller_base_url()}/user/delete"
    data = {"user": user}
    await controller_post(url, data)


async def verify_user(username: str, password: str) -> bool:
    """
    Verify user credentials with the controller.

    Args:
        username (str): The username to verify
        password (str): The password to verify

    Returns:
        dict: User data if credentials are valid, False otherwise

    Raises:
        HTTPException: If there's an error communicating with the controller
    """
    try:
        url = f"{controller_base_url()}/user/verify"
        logging.info(f"Verifying user {username} with controller at {url}")

        response = await controller_post(url, {"user": username, "password": password})
    except HTTPException as e:
        logging.exception(f"HTTP error verifying user {username}: {e!s}")
        raise
    except Exception as e:
        logging.exception(f"Unexpected error verifying user {username}: {e!s}")
        raise HTTPException(status_code=500, detail=f"Error verifying credentials: {e!s}")

    if not isinstance(response, dict):
        logging.error("Invalid response format from controller")
        return False

    # Return the user data if verification was successful
    if response.get("user") and response.get("role"):
        logging.info(f"Controller verification for user {username}: success")
        return response
    logging.warning(f"Controller verification for user {username}: failure")
    return False


@app.get("/", response_class=HTMLResponse)
async def index():
    """
    Handle root path by redirecting to the platform home page.

    Returns:
        RedirectResponse: Redirects client to the '/platform' endpoint.
    """
    return RedirectResponse(url="/platform")


@app.get("/platform", response_class=HTMLResponse)
@app.get("/platform/", response_class=HTMLResponse)
async def nebula_home(request: Request):
    """
    Render the Nebula platform home page.

    Parameters:
        request (Request): FastAPI request object.

    Returns:
        HTMLResponse: Rendered 'index.html' template with alerts context.
    """
    alerts = []
    return templates.TemplateResponse("index.html", {"request": request, "alerts": alerts})


@app.get("/platform/historic")
async def nebula_ws_historic(session: dict = Depends(get_session)):
    """
    Retrieve historical data for admin users.

    Parameters:
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: Historical data if available, otherwise an error message.
    """
    if session.get("role") == "admin":
        historic = manager.get_historic()
        if historic:
            pretty_historic = historic
            return JSONResponse(content=pretty_historic)
        else:
            return JSONResponse({"status": "error", "message": "Historic not found"})


@app.get("/platform/dashboard/{scenario_name}/private", response_class=HTMLResponse)
async def nebula_dashboard_private(request: Request, scenario_name: str, session: dict = Depends(get_session)):
    """
    Render the private scenario dashboard for authenticated users.

    Parameters:
        request (Request): FastAPI request object.
        scenario_name (str): Name of the scenario to display.
        session (dict): Session data extracted via dependency.

    Returns:
        HTMLResponse: Rendered 'private.html' template with scenario context.

    Raises:
        HTTPException: 401 Unauthorized if the user is not authenticated.
    """
    if "user" in session:
        return templates.TemplateResponse("private.html", {"request": request, "scenario_name": scenario_name})
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


@app.get("/platform/admin", response_class=HTMLResponse)
async def nebula_admin(request: Request, session: dict = Depends(get_session)):
    """
    Render the admin interface showing a list of users for admin role.

    Parameters:
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        HTMLResponse: Rendered 'admin.html' template with user table context.

    Raises:
        HTTPException: 401 Unauthorized if the user is not an admin.
    """
    if session.get("role") == "admin":
        # Los roles vienen de la base de datos (sin hashes de password).
        roles = await get_users_roles()
        user_list = roles.get("users", [])

        user_table = zip(
            range(1, len(user_list) + 1),
            [user["user"] for user in user_list],
            [user["role"] for user in user_list],
            strict=False,
        )
        return templates.TemplateResponse(
            "admin.html",
            {
                "request": request,
                "users": user_table,
                "platform_admin": roles.get("platform_admin"),
            },
        )
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


@app.get("/platform/settings", response_class=HTMLResponse)
async def nebula_settings(request: Request, session: dict = Depends(get_session)):
    """
    Render the settings interface for authenticated users.
    Enable to change the password of the user.
    """
    if "user" in session:
        return templates.TemplateResponse("settings.html", {"request": request})
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


@app.post("/platform/user/change_password")
async def nebula_change_password(
    request: Request,
    session: dict = Depends(get_session),
    current_password: str = Form(...),
    new_password: str = Form(...),
):
    """
    Allow an authenticated user to change their own password by verifying the current password first.
    """
    if "user" not in session:
        return RedirectResponse(url="/platform/login", status_code=status.HTTP_302_FOUND)

    username = session["user"]
    # Verify current password
    try:
        user_data = await verify_user(username, current_password)
    except HTTPException as e:
        if e.status_code == 401:
            return templates.TemplateResponse(
                "settings.html",
                {"request": request, "error": "Current password is incorrect."},
            )
        else:
            return templates.TemplateResponse(
                "settings.html",
                {"request": request, "error": f"Error: {e.detail}"},
            )
    # Update password (keep role unchanged)
    await update_user(username, new_password, user_data["role"])
    await persist_admin_password(username, new_password)
    return templates.TemplateResponse(
        "settings.html",
        {"request": request, "success": "Password changed successfully."},
    )


@app.post("/platform/dashboard/{scenario_name}/save_note")
async def save_note_for_scenario(scenario_name: str, request: Request, session: dict = Depends(get_session)):
    """
    Save notes for a specific scenario for authenticated users.

    Parameters:
        scenario_name (str): Name of the scenario.
        request (Request): FastAPI request object containing JSON payload.
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: {"status": "success"} on success, or error message on failure.
    """
    if "user" in session:
        data = await request.json()
        notes = data["notes"]
        from nebula.frontend.metrics import synthetic as demo_data

        if demo_data.is_synthetic(scenario_name):
            return JSONResponse({"status": "success", "synthetic": True})
        try:
            await save_notes(scenario_name, notes)
            return JSONResponse({"status": "success"})
        except Exception as e:
            logging.exception(e)
            return JSONResponse(
                {"status": "error", "message": "Could not save the notes"},
                status_code=500,
            )
    else:
        return JSONResponse({"status": "error", "message": "User not logged in"}, status_code=401)


@app.get("/platform/dashboard/{scenario_name}/notes")
async def get_notes_for_scenario(scenario_name: str, session: dict = Depends(get_session)):
    """
    Retrieve saved notes for a specific scenario.

    Parameters:
        scenario_name (str): Name of the scenario to retrieve notes for.
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: {"status": "success", "notes": <notes>} if found, otherwise an error message.

    Raises:
        HTTPException: 401 Unauthorized when there is no session.
        HTTPException: 400 Bad Request when the scenario name is invalid.
        HTTPException: 403 Forbidden when the role cannot access the scenario.
    """
    await _require_scenario_access(session, scenario_name)
    from nebula.frontend.metrics import synthetic as demo_data

    if demo_data.is_synthetic(scenario_name):
        return JSONResponse({"status": "success", "notes": "", "synthetic": True})
    notes_record = await get_notes(scenario_name)
    if notes_record:
        notes_data = dict(notes_record)
        return JSONResponse({"status": "success", "notes": notes_data["scenario_notes"]})
    else:
        return JSONResponse({"status": "error", "message": "Notes not found for the specified scenario"})


@app.get("/platform/dashboard/{scenario_name}/config")
async def get_config_for_scenario(scenario_name: str, session: dict = Depends(get_session)):
    """
    Load configuration for a specific scenario from the filesystem.

    Parameters:
        scenario_name (str): Name of the scenario to load configuration for.
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: {"status": "success", "config": <data>} if successful, or error message if file not found or invalid JSON.

    Raises:
        HTTPException: 401 Unauthorized when there is no session.
        HTTPException: 400 Bad Request when the scenario name is not safe to use in a path.
        HTTPException: 403 Forbidden when the role cannot access the scenario.
    """
    if "user" not in session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")
    scenario_name = _validate_scenario_name(scenario_name)
    await _require_scenario_access(session, scenario_name)

    from nebula.frontend.metrics import synthetic as demo_data

    if demo_data.is_synthetic(scenario_name):
        return JSONResponse({"status": "success", "config": demo_data.config(scenario_name),
                             "synthetic": True})

    json_path = os.path.join(os.environ.get("NEBULA_CONFIG_DIR"), scenario_name, "scenario.json")

    try:
        with open(json_path) as file:
            scenarios_data = json.load(file)

        if scenarios_data:
            return JSONResponse({"status": "success", "config": scenarios_data})
        else:
            return JSONResponse({"status": "error", "message": "Configuration not found for the specified scenario"})

    except FileNotFoundError:
        return JSONResponse({"status": "error", "message": "scenario.json file not found"})
    except json.JSONDecodeError:
        return JSONResponse({"status": "error", "message": "Error decoding JSON file"})


@app.get("/platform/login", response_class=HTMLResponse)
async def nebula_login_page(
    request: Request,
    session: dict = Depends(get_session),
):
    """Render the login page and preserve a safe destination after sign-in."""
    destination = _safe_login_redirect(request.query_params.get("next"))
    if "user" in session:
        return RedirectResponse(url=destination, status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(
        "login.html",
        {"request": request, "next_url": destination},
    )


@app.post("/platform/login")
async def nebula_login(
    request: Request,
    session: dict = Depends(get_session),
    user: str = Form(...),
    password: str = Form(...),
    next_url: str | None = Form(None, alias="next"),
):
    """
    Authenticate a user and initialize session data.

    Parameters:
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.
        user (str): Username provided in form data.
        password (str): Password provided in form data.

    Returns:
        JSONResponse: {"message": "Login successful"} with HTTP 200 status on success.
    """
    logging.info(f"Login attempt for user: {user}")
    try:
        user_data = await verify_user(user, password)
        if not user_data:
            logging.error(f"Login failed: Invalid credentials for user {user}")
            return JSONResponse({"message": "Invalid credentials"}, status_code=401)

        session["user"] = user_data.get("user")
        session["role"] = user_data.get("role")
        logging.info(f"Login successful for user: {user} with role: {user_data.get('role')}")
        return JSONResponse(
            {"message": "Login successful", "redirect_url": _safe_login_redirect(next_url)},
            status_code=200,
        )
    except HTTPException as e:
        if e.status_code == status.HTTP_401_UNAUTHORIZED:
            logging.exception(f"Login failed: Invalid credentials for user {user}")
            return JSONResponse({"message": "Invalid credentials"}, status_code=401)
        logging.exception(f"Login error for user {user}: {e!s}")
        return JSONResponse({"message": "Login failed", "error": str(e)}, status_code=401)
    except Exception as e:
        logging.exception(f"Login error for user {user}: {e!s}")
        return JSONResponse({"message": "Login failed", "error": str(e)}, status_code=401)


@app.get("/platform/logout")
async def nebula_logout(request: Request, session: dict = Depends(get_session)):
    """
    Log out the authenticated user and redirect to the platform home.

    Parameters:
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        RedirectResponse: Redirects client to the '/platform' endpoint.
    """
    session.pop("user", None)
    return RedirectResponse(url="/platform")


@app.get("/platform/register", response_class=HTMLResponse)
async def nebula_register_page(request: Request):
    """
    Render the registration page.
    """
    return templates.TemplateResponse("register.html", {"request": request})


@app.post("/platform/register")
async def nebula_register(
    request: Request,
    user: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    """
    Register a new user account.

    The username must match the platform username policy (letters, digits, dot,
    underscore and dash, between 3 and 64 characters), so that it can never carry
    markup that would later be rendered.

    Parameters:
        request (Request): FastAPI request object.
        user (str): Username provided in form data.
        password (str): Password provided in form data.
        confirm_password (str): Password confirmation provided in form data.

    Returns:
        RedirectResponse: Redirects to '/platform' on success, to '/platform/register' otherwise.
    """
    if password != confirm_password:
        return RedirectResponse(url="/platform/register", status_code=status.HTTP_303_SEE_OTHER)

    user_list = await list_users(allinfo=False)
    if user.upper() in user_list or not USERNAME_RE.fullmatch(user):
        return RedirectResponse(url="/platform/register", status_code=status.HTTP_303_SEE_OTHER)

    try:
        # El primer usuario registrado en la plataforma es el administrador
        # (la base de datos lo decides al insertar).
        await add_user(user, password, "user")
        return RedirectResponse(url="/platform", status_code=status.HTTP_303_SEE_OTHER)
    except Exception as e:
        logging.exception(f"Error registering user: {e}")
        return RedirectResponse(url="/platform/register", status_code=status.HTTP_303_SEE_OTHER)


def _firebase_api_key() -> str:
    """
    Return the configured Firebase API key, or an empty string when it is not configured.

    Returns:
        str: The Firebase Web API key.
    """
    return str(getattr(_frontend_defaults, "FIREBASE_API_KEY", "") or "").strip()


def _verify_firebase_id_token(id_token: str) -> dict[str, str] | None:
    """
    Verify a Firebase ID token server-side through the Google Identity Toolkit.

    The token and the raw response body are never logged.

    Parameters:
        id_token (str): Firebase ID token presented by the browser.

    Returns:
        dict[str, str] | None: The verified claims (email and localId), or None when the token is invalid.

    Raises:
        HTTPException: 503 Service Unavailable when Firebase authentication is not configured.
    """
    api_key = _firebase_api_key()
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Firebase authentication is not configured",
        )

    try:
        response = requests.post(
            f"{FIREBASE_LOOKUP_URL}?key={api_key}",
            json={"idToken": id_token},
            timeout=10,
        )
    except Exception:
        logging.warning("Firebase token verification request failed")
        return None

    if response.status_code != 200:
        logging.warning("Firebase rejected the presented ID token")
        return None

    try:
        payload = response.json()
    except ValueError:
        logging.warning("Firebase token verification returned an unreadable body")
        return None

    users = payload.get("users") if isinstance(payload, dict) else None
    if not users:
        return None

    record = users[0] if isinstance(users[0], dict) else {}
    return {
        "email": str(record.get("email") or ""),
        "localId": str(record.get("localId") or ""),
    }


def _firebase_username(email: str, local_id: str) -> str:
    """
    Derive a safe username from the verified Firebase claims.

    Parameters:
        email (str): Email claim of the verified token (may be empty).
        local_id (str): Firebase user id claim of the verified token (may be empty).

    Returns:
        str: A username that satisfies the platform username policy, or an empty string when invalid.
    """
    for candidate in (email, local_id):
        sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", candidate or "")[:64]
        if USERNAME_RE.fullmatch(sanitized):
            return sanitized
    return ""


def _roles_by_user(roles_info: dict) -> dict[str, str]:
    """
    Map every known username (uppercase) to its role from the users-roles payload.

    Parameters:
        roles_info (dict): Payload returned by the users-roles controller endpoint.

    Returns:
        dict[str, str]: Mapping of uppercase username to role.
    """
    users = roles_info.get("users", []) if isinstance(roles_info, dict) else []
    return {
        str(entry.get("user", "")).upper(): str(entry.get("role") or "user")
        for entry in users
        if isinstance(entry, dict) and entry.get("user")
    }


@app.post("/platform/firebase_auth")
async def nebula_firebase_auth(request: Request, session: dict = Depends(get_session)):
    """
    Authenticate a user with a Firebase ID token and create the account when it is missing.

    The identity comes only from the server-verified token: the ``user`` and ``email``
    form fields that the browser may still send are ignored. New accounts get an
    unusable random password, because they can only authenticate through Firebase.

    Parameters:
        request (Request): FastAPI request object carrying the bearer token.
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: {"message": "Login successful"} on success, a generic error otherwise.
    """
    header = request.headers.get("Authorization", "")
    parts = header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        return JSONResponse({"message": "Invalid credentials"}, status_code=status.HTTP_401_UNAUTHORIZED)

    claims = _verify_firebase_id_token(parts[1])
    if not claims:
        return JSONResponse({"message": "Invalid credentials"}, status_code=status.HTTP_401_UNAUTHORIZED)

    username = _firebase_username(claims.get("email", ""), claims.get("localId", ""))
    if not username:
        return JSONResponse({"message": "Invalid credentials"}, status_code=status.HTTP_401_UNAUTHORIZED)

    username_upper = username.upper()
    try:
        known_users = _roles_by_user(await get_users_roles())
        if username_upper not in known_users:
            await add_user(username_upper, secrets.token_urlsafe(32), "user")
            known_users = _roles_by_user(await get_users_roles())
        role = known_users.get(username_upper, "user")
    except Exception:
        logging.exception("Could not resolve the Firebase account in the users database")
        return JSONResponse({"message": "Login failed"}, status_code=status.HTTP_401_UNAUTHORIZED)

    session["user"] = username_upper
    session["role"] = role
    logging.info(f"Firebase login successful for user: {username_upper}")
    return JSONResponse({"message": "Login successful"}, status_code=status.HTTP_200_OK)



@app.get("/platform/user/delete/{user}/")
async def nebula_delete_user(user: str, request: Request, session: dict = Depends(get_session)):
    """
    Delete a specified user account via admin privileges, preventing deletion of the platform admin or self.

    The platform admin is the first registered user, according to the users
    database; no username is hardcoded here.

    Parameters:
        user (str): Username of the account to delete.
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        RedirectResponse: Redirects client to '/platform/admin' on success.

    Raises:
        HTTPException: 403 Forbidden if attempting to delete the platform admin or the current user.
    """
    if session.get("role") == "admin":
        try:
            roles = await get_users_roles()
        except Exception as e:
            logging.warning(f"No se pudo resolver el administrador de la plataforma: {e!s}")
            roles = {}
        platform_admin = (roles.get("platform_admin") or "").upper()
        if platform_admin and user.upper() == platform_admin:
            # La cuenta del administrador de la plataforma no se puede borrar.
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        if user == session["user"]:  # Current user can't delete himself.
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

        await delete_user(user)
        return RedirectResponse(url="/platform/admin")


@app.post("/platform/user/add")
async def nebula_add_user(
    request: Request,
    session: dict = Depends(get_session),
    user: str = Form(...),
    password: str = Form(...),
    role: str = Form(...),
):
    """
    Add a new user to the system via form submission, available only to admin users, with basic username validation.

    Parameters:
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.
        user (str): Username provided in form data.
        password (str): Password provided in form data.
        role (str): Role provided in form data.

    Returns:
        RedirectResponse: Redirects client to '/platform/admin' with status 303 on success.

    Raises:
        HTTPException: 401 Unauthorized if the current user is not an admin.
    """
    # Only admin users can add new users.
    if session.get("role") != "admin":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    # Basic validation on the user value before calling the controller.
    user_list = await list_users()

    if user.upper() in user_list or " " in user or "'" in user or '"' in user:
        return RedirectResponse(url="/platform/admin", status_code=status.HTTP_303_SEE_OTHER)

    # Call the controller's endpoint to add the user.
    await add_user(user, password, role)
    return RedirectResponse(url="/platform/admin", status_code=status.HTTP_303_SEE_OTHER)


@app.post("/platform/user/update")
async def nebula_update_user(
    request: Request,
    session: dict = Depends(get_session),
    user: str = Form(...),
    password: str = Form(...),
    role: str = Form(...),
):
    """
    Update an existing user's credentials and role via form submission, accessible only to admin users.

    Parameters:
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.
        user (str): Username provided in form data.
        password (str): New password provided in form data.
        role (str): New role provided in form data.

    Returns:
        RedirectResponse: Redirects client to '/platform/admin' on success, or to '/platform' if unauthorized.
    """
    if "user" not in session or session["role"] != "admin":
        return RedirectResponse(url="/platform", status_code=status.HTTP_302_FOUND)

    await update_user(user, password, role)
    await persist_admin_password(user, password)
    return RedirectResponse(url="/platform/admin", status_code=status.HTTP_302_FOUND)


@app.get("/platform/api/dashboard/runningscenario", response_class=JSONResponse)
async def nebula_dashboard_runningscenario(session: dict = Depends(get_session)):
    """
    Get information about currently running scenario(s) for the authenticated user or admin.

    Parameters:
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: JSON object containing running scenario details and status, or {"scenario_status": "not running"}.
    """
    scenario_running = False
    if session.get("role") == "admin":
        scenario_running = await get_running_scenarios()
    elif "user" in session:
        scenario_running = await get_running_scenarios(session["user"])
    if scenario_running:
        scenario_running_as_dict = dict(scenario_running)
        scenario_running_as_dict["scenario_status"] = "running"
        return JSONResponse(scenario_running_as_dict)
    else:
        return JSONResponse({"scenario_status": "not running"})


async def get_host_resources():
    """
    Retrieve host resource usage data from the controller endpoint.

    Returns:
        dict: Parsed JSON resource metrics on success, or {'error': <message>} on parse failure.
        None: If the HTTP response status is not 200.
    """
    url = f"{controller_base_url()}/resources"
    headers = _controller_request_headers()

    async def _get_resources():
        async with aiohttp.ClientSession() as session, session.get(url, headers=headers) as response:
            if response.status == 200:
                try:
                    return await response.json()
                except Exception as e:
                    return {"error": f"Failed to parse JSON: {e}"}
            else:
                return None

    return await retry_with_backoff(_get_resources)


async def check_enough_resources():
    """
    Check if the host's memory usage is below the configured threshold.

    Returns:
        bool: True if sufficient resources are available (or threshold is 0.0), False otherwise.
    """
    resources = await get_host_resources()

    mem_percent = resources.get("memory_percent")

    if settings.resources_threshold == 0.0:
        return True

    if mem_percent >= settings.resources_threshold:
        return False

    return True


async def wait_for_enough_ram():
    """
    Asynchronously wait until the host's memory usage falls below 80% of its initial measurement.

    Returns:
        None
    """
    resources = await get_host_resources()
    initial_ram = resources.get("memory_percent")

    desired_ram = initial_ram * 0.8

    while True:
        resources = await get_host_resources()
        actual_ram = resources.get("memory_percent")

        if actual_ram <= desired_ram:
            break

        await asyncio.sleep(_frontend_defaults.RAM_POLL_S)  # §7: espera RAM con nombre


async def monitor_resources():
    """
    Continuously monitor host resources and, if usage exceeds the threshold, stop the last running scenario
    after broadcasting a message, then wait for resources to recover.
    """
    while True:
        try:
            enough_resources = await check_enough_resources()
            if not enough_resources:
                running_scenarios = await get_running_scenarios(get_all=True)
                if running_scenarios:
                    last_running_scenario = running_scenarios.pop()
                    running_scenario_as_dict = dict(last_running_scenario)
                    scenario_name = running_scenario_as_dict["name"]
                    user = running_scenario_as_dict["username"]

                    # Notify that the scenario has been stopped due to excessive resource usage
                    scenario_exceed_resources = {
                        "type": "exceed_resources",
                        "user": user,
                    }
                    try:
                        await manager.broadcast(json.dumps(scenario_exceed_resources))
                    except Exception as e:
                        print(f"[monitor_resources] Error while broadcasting message: {e}")

                    await stop_scenario_by_name(scenario_name, user)

                    user_data = user_data_store[user]
                    user_data.scenarios_list_length -= 1

                    await wait_for_enough_ram()
                    user_data.finish_scenario_event.set()

        except Exception as e:
            print(f"[monitor_resources] Error while checking resources or handling scenario: {e}")
            await asyncio.sleep(_frontend_defaults.MONITOR_ERROR_S)  # §7
            continue

        await asyncio.sleep(_frontend_defaults.MONITOR_INTERVAL_S)  # §7


try:
    asyncio.create_task(monitor_resources())
except Exception as e:
    logging.exception(f"Error creating monitoring background_task {e}")


#: Background crew precomputes keyed by scenario (plan §3.4 / §11.5). The crew
#: runs while the round advances so a later manual request hits the state-hash
#: cache instead of paying the full reasoning latency.
_CREW_WATCH_INFLIGHT: dict[str, asyncio.Task] = {}
_CREW_WATCH_LAST: dict[str, tuple[str, float]] = {}


async def _crew_watch_precompute(deps, scenario: str, user: str, state: dict):
    """Precompute one crew decision in the background; never raises."""
    try:
        from nebula.agentic.config import load_crew_config
        from nebula.frontend.agentic_context import build_frontend_context, run_crew

        cfg = load_crew_config(deps.config_dir, scenario)
        ctx = build_frontend_context(deps, scenario, user, state=state)
        now = time.monotonic()
        last_hash, last_ts = _CREW_WATCH_LAST.get(scenario, ("", 0.0))
        ttl = max(cfg.cache_ttl_s, 5.0)
        min_interval = max(5.0, ttl / 3)
        if ctx.state_hash == last_hash and now - last_ts < ttl:
            return
        if now - last_ts < min_interval:
            return
        _CREW_WATCH_LAST[scenario] = (ctx.state_hash, now)
        result = await run_crew(deps, scenario, user, context=ctx, trigger="watch")
        if result is not None and result.strategy not in ("disabled", "carry_over"):
            from nebula.frontend.smac_chat import record_metric

            record_metric("crew_watch")
    except Exception as e:
        logging.debug(f"[adaptive_watch] crew precompute failed ({scenario}): {e}")
    finally:
        _CREW_WATCH_INFLIGHT.pop(scenario, None)


def _watch_scenario(deps, row: dict) -> None:
    """Apply the adaptive-watch actions for one running scenario."""
    from nebula.agentic.config import load_crew_config
    from nebula.frontend.exec_interpreter import adaptive_flags
    from nebula.frontend.smac_api import get_panel_state

    scenario = row.get("name")
    user = row.get("username") or row.get("user") or "?"
    if not scenario:
        return
    state = None
    if adaptive_flags(deps.config_dir, scenario).get("pause_on_suggestion", False):
        state = get_panel_state(deps, scenario, user, use_cache=False)
    try:
        crew_cfg = load_crew_config(deps.config_dir, scenario)
    except Exception:
        crew_cfg = None
    if not (crew_cfg is not None and crew_cfg.enabled and deps.api_key):
        return
    if scenario in _CREW_WATCH_INFLIGHT:
        return
    if state is None:
        state = get_panel_state(deps, scenario, user)
    if state:
        _CREW_WATCH_INFLIGHT[scenario] = asyncio.create_task(
            _crew_watch_precompute(deps, scenario, user, state)
        )


async def adaptive_watch():
    """Fase 2 (Copilot) + plan §11.5: pause on suggestions and warm the crew.

    Every ``ADAPTIVE_WATCH_POLL_S`` it walks the running scenarios of the
    federations owned by each user. For ``pause_on_suggestion`` scenarios it
    calls ``get_panel_state(..., use_cache=False)`` — which fires
    ``maybe_auto_pause`` (the single source of pause logic). For
    ``multi_agent`` scenarios it precomputes one ``ContextPack`` and, when the
    ``state_hash`` changed, launches the crew in the background so the next
    operator request reuses the cached decision. Tolerant to any failure (never
    blocks the loop, never raises); a finished scenario drops out of ``running``.
    """
    while True:
        try:
            running = await get_running_scenarios(get_all=True)
            deps = _smac_deps() if running else None
            for entry in running or []:
                try:
                    row = dict(entry) if not isinstance(entry, dict) else entry
                    _watch_scenario(deps, row)
                except Exception as e:
                    logging.warning(f"[adaptive_watch] scenario scan failed: {e}")
        except Exception as e:
            logging.warning(f"[adaptive_watch] poll failed: {e}")
        await asyncio.sleep(_frontend_defaults.ADAPTIVE_WATCH_POLL_S)


try:
    asyncio.create_task(adaptive_watch())
except Exception as e:
    logging.exception(f"Error creating adaptive watch background_task {e}")


def _no_store(response):
    """Prevent the browser from serving a stale dashboard after a change.

    The scenario list is rendered server-side from the database; without this
    header a redirect after deleting a scenario (or a status change) can be
    answered from the browser cache, so the operator sees the old list until a
    manual reload.
    """
    response.headers["Cache-Control"] = "no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return response


@app.get("/platform/api/dashboard", response_class=JSONResponse)
@app.get("/platform/dashboard", response_class=HTMLResponse)
async def nebula_dashboard(request: Request, session: dict = Depends(get_session)):
    """
    Render the dashboard with the scenarios visible to the current user, or
    return those scenarios as JSON for the dashboard API.

    Parameters:
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        TemplateResponse: Rendered 'dashboard.html' for HTML endpoint.
        JSONResponse: List of scenario dictionaries or status message for API endpoint.

    Raises:
        HTTPException: 401 Unauthorized for invalid path access.
    """
    if "user" in session:
        response = await get_scenarios(session["user"], session["role"])
        scenarios = response.get("scenarios")
        scenario_running = response.get("scenario_running")

        # Escenarios demo (opt-in con NEBULA_DEMO_DATA=1): se añaden solo a la
        # tabla del dashboard y van marcados como sintéticos. No se inyectan en
        # /platform/api/scenarios para que el agente SMAC no los consuma.
        from nebula.frontend.metrics import synthetic as demo_data

        try:
            if demo_data.is_enabled():
                scenarios = list(scenarios or []) + demo_data.dashboard_rows()
                demo_data.ensure_event_logs(settings.log_dir)
            else:
                # Si se desactiva la demo, retira sus event files (solo los
                # marcados) para no dejar runs sintéticos en TensorBoard.
                demo_data.cleanup_event_logs(settings.log_dir)
        except Exception:
            pass

        if session["user"] not in user_data_store:
            user_data_store[session["user"]] = UserData()

        user_data = user_data_store[session["user"]]
    else:
        scenarios = None
        scenario_running = None

    bool_completed = False
    if scenario_running:
        bool_completed = scenario_running["status"] == "completed"
    if scenarios:
        if request.url.path == "/platform/dashboard":
            return _no_store(templates.TemplateResponse(
                "dashboard.html",
                {
                    "request": request,
                    "scenarios": scenarios,
                    "scenarios_list_length": user_data.scenarios_list_length,
                    "scenarios_finished": user_data.scenarios_finished,
                    "scenario_running": scenario_running,
                    "scenario_completed": bool_completed,
                    "user_logged_in": session.get("user"),
                    "user_role": session.get("role"),
                    "user_data_store": user_data_store,
                },
            ))
        elif request.url.path == "/platform/api/dashboard":
            scenarios_as_dict = [dict(row) for row in scenarios]
            return _no_store(JSONResponse(scenarios_as_dict))
        else:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    else:
        if request.url.path == "/platform/dashboard":
            return _no_store(templates.TemplateResponse(
                "dashboard.html",
                {
                    "request": request,
                    "user_logged_in": session.get("user"),
                },
            ))
        elif request.url.path == "/platform/api/dashboard":
            return _no_store(JSONResponse({"scenarios_status": "not found in database"}))
        else:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


@app.get("/platform/api/dashboard/{scenario_name}/monitor", response_class=JSONResponse)
@app.get("/platform/dashboard/{scenario_name}/monitor", response_class=HTMLResponse)
async def nebula_dashboard_monitor(scenario_name: str, request: Request, session: dict = Depends(get_session)):
    """
    Display or return monitoring information for a specific scenario, including node statuses.

    Parameters:
        scenario_name (str): Name of the scenario to monitor.
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        TemplateResponse: Rendered 'monitor.html' for HTML endpoint.
        JSONResponse: JSON object containing scenario status, node list, and scenario metadata.

    Raises:
        HTTPException: 401 Unauthorized for invalid path access.
    """
    from nebula.frontend.metrics import synthetic as demo_data

    if demo_data.is_synthetic(scenario_name):
        demo_nodes = demo_data.monitor_nodes(scenario_name)
        demo_scenario = demo_data.monitor_scenario(scenario_name)
        if request.url.path == f"/platform/dashboard/{scenario_name}/monitor":
            return templates.TemplateResponse(
                "monitor.html",
                {
                    "request": request,
                    "scenario_name": scenario_name,
                    "scenario": demo_scenario,
                    "nodes": [[node[k] for k in (
                        "uid", "idx", "ip", "port", "role", "neighbors", "latitude",
                        "longitude", "timestamp", "federation", "round",
                        "scenario_name", "hash", "malicious", "status",
                    )] for node in demo_nodes],
                    "synthetic": True,
                    "synthetic_label": demo_data.SYNTHETIC_LABEL,
                    "user_logged_in": session.get("user"),
                },
            )
        return JSONResponse({
            "scenario_status": "synthetic",
            "nodes": demo_nodes,
            "scenario_name": scenario_name,
            "title": demo_scenario["title"],
            "description": demo_scenario["description"],
            "synthetic": True,
            "synthetic_label": demo_data.SYNTHETIC_LABEL,
        })
    scenario = await get_scenario_by_name(scenario_name)
    if scenario:
        nodes_list = await list_nodes_by_scenario_name(scenario_name)
        if nodes_list:
            formatted_nodes = []
            for node in nodes_list:
                # Calculate initial status based on timestamp
                timestamp = datetime.datetime.strptime(node["timestamp"], "%Y-%m-%d %H:%M:%S.%f")
                is_online = (datetime.datetime.now() - timestamp) <= datetime.timedelta(seconds=25)

                formatted_nodes.append({
                    "uid": node["uid"],
                    "idx": node["idx"],
                    "ip": node["ip"],
                    "port": node["port"],
                    "role": node["role"],
                    "neighbors": node["neighbors"],
                    "latitude": node["latitude"],
                    "longitude": node["longitude"],
                    "timestamp": node["timestamp"],
                    "federation": node["federation"],
                    "round": str(node["round"]),
                    "scenario_name": node["scenario"],
                    "hash": node["hash"],
                    "malicious": node["malicious"],
                    "status": is_online,
                })

            # For HTML response, return the template with basic data
            if request.url.path == f"/platform/dashboard/{scenario_name}/monitor":
                return templates.TemplateResponse(
                    "monitor.html",
                    {
                        "request": request,
                        "scenario_name": scenario_name,
                        "scenario": scenario,
                        "nodes": [list(node.values()) for node in formatted_nodes],
                        "user_logged_in": session.get("user"),
                    },
                )
            # For API response, return the formatted node data
            elif request.url.path == f"/platform/api/dashboard/{scenario_name}/monitor":
                return JSONResponse({
                    "scenario_status": scenario["status"],
                    "nodes": formatted_nodes,
                    "scenario_name": scenario["name"],
                    "title": scenario["title"],
                    "description": scenario["description"],
                })
            else:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
        else:
            # No nodes found
            if request.url.path == f"/platform/dashboard/{scenario_name}/monitor":
                return templates.TemplateResponse(
                    "monitor.html",
                    {
                        "request": request,
                        "scenario_name": scenario_name,
                        "scenario": scenario,
                        "nodes": [],
                        "user_logged_in": session.get("user"),
                    },
                )
            elif request.url.path == f"/platform/api/dashboard/{scenario_name}/monitor":
                return JSONResponse({
                    "scenario_status": scenario["status"],
                    "nodes": [],
                    "scenario_name": scenario["name"],
                    "title": scenario["title"],
                    "description": scenario["description"],
                })
            else:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    else:
        # Scenario not found
        if request.url.path == f"/platform/dashboard/{scenario_name}/monitor":
            return templates.TemplateResponse(
                "monitor.html",
                {
                    "request": request,
                    "scenario_name": scenario_name,
                    "scenario": None,
                    "nodes": [],
                    "user_logged_in": session.get("user"),
                },
            )
        elif request.url.path == f"/platform/api/dashboard/{scenario_name}/monitor":
            return JSONResponse({"scenario_status": "not exists"})
        else:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


@app.post("/platform/dashboard/{scenario_name}/node/update")
async def nebula_update_node(scenario_name: str, request: Request, session: dict = Depends(get_session)):
    """
    Process a node update request for a scenario and broadcast the updated node information.

    Parameters:
        scenario_name (str): Name of the scenario.
        request (Request): FastAPI request object containing a JSON payload with node update data.
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: {"message": "Node updated", "status": "success"} on success.

    Raises:
        HTTPException: 401 Unauthorized when there is no session.
        HTTPException: 403 Forbidden when the role is not allowed.
        HTTPException: 400 Bad Request when the scenario name or the content type is invalid.
    """
    _require_internal_or_session(request, session, ROLE_ADMIN, ROLE_OPERATOR)
    scenario_name = _validate_scenario_name(scenario_name)
    if request.method == "POST":
        if request.headers.get("content-type") == "application/json":
            config = await request.json()

            node_update = {
                "type": "node_update",
                "scenario_name": scenario_name,
                "uid": config["device_args"]["uid"],
                "idx": config["device_args"]["idx"],
                "ip": config["network_args"]["ip"],
                "port": str(config["network_args"]["port"]),
                "role": config["device_args"]["role"],
                "neighbors": config["network_args"]["neighbors"],
                "latitude": config["mobility_args"]["latitude"],
                "longitude": config["mobility_args"]["longitude"],
                "timestamp": config["timestamp"],
                "federation": config["scenario_args"]["federation"],
                "round": config["federation_args"]["round"],
                "name": config["scenario_args"]["name"],
                "status": True,
                "neighbors_distance": config["mobility_args"]["neighbors_distance"],
                "malicious": str(config["device_args"]["malicious"]),
            }

            try:
                await manager.broadcast(json.dumps(node_update))
            except Exception:
                pass

            return JSONResponse({"message": "Node updated", "status": "success"}, status_code=200)
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)


# Recieve a stopped node
@app.post("/platform/dashboard/{scenario_name}/node/done")
async def node_stopped(scenario_name: str, request: Request, session: dict = Depends(get_session)):
    """
    Handle notification that a node has finished its task; mark the node as finished
    and signal scenario completion when all nodes are done.

    Parameters:
        scenario_name (str): Name of the scenario.
        request (Request): FastAPI request object containing a JSON payload with the finished node index.
        session (dict): Session data extracted via dependency.

    Returns:
        JSONResponse: Message indicating node completion status or scenario completion.

    Raises:
        HTTPException: 401 Unauthorized when there is no session.
        HTTPException: 403 Forbidden when the role is not allowed.
        HTTPException: 400 Bad Request when the scenario name or the content type is invalid.
    """
    _require_internal_or_session(request, session, ROLE_ADMIN, ROLE_OPERATOR)
    scenario_name = _validate_scenario_name(scenario_name)
    user = await get_user_by_scenario_name(scenario_name)
    user_data = user_data_store[user]

    if request.headers.get("content-type") == "application/json":
        data = await request.json()
        user_data.nodes_finished.append(data["idx"])
        nodes_list = await list_nodes_by_scenario_name(scenario_name)

        # Check if all nodes have finished by comparing sets of node IDs
        finished_node_ids = set(map(str, user_data.nodes_finished))
        all_node_ids = {str(node["idx"]) for node in nodes_list}
        all_nodes_finished = finished_node_ids >= all_node_ids

        if all_nodes_finished:
            user_data.nodes_finished.clear()
            user_data.finish_scenario_event.set()
            return JSONResponse(
                status_code=200,
                content={"message": "All nodes finished, scenario marked as completed."},
            )
        else:
            return JSONResponse(
                status_code=200,
                content={"message": "Node marked as finished, waiting for other nodes."},
            )
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)


@app.get("/platform/dashboard/{scenario_name}/topology/image/")
async def nebula_monitor_image(scenario_name: str):
    """
    Serve the topology image for a given scenario if available.

    Parameters:
        scenario_name (str): Name of the scenario.

    Returns:
        FileResponse: The topology.png image for the scenario.

    Raises:
        HTTPException: 404 Not Found if the topology image does not exist.
    """
    topology_image = FileUtils.check_path(settings.config_dir, os.path.join(scenario_name, "topology.png"))
    if os.path.exists(topology_image):
        return FileResponse(topology_image, media_type="image/png", filename=f"{scenario_name}_topology.png")
    else:
        raise HTTPException(status_code=404, detail="Topology image not found")


@app.get("/platform/dashboard/{scenario_name}/stop/{stop_all}")
async def nebula_stop_scenario(
    scenario_name: str,
    stop_all: bool,
    request: Request,
    session: dict = Depends(get_session),
):
    """
    Stop one or all scenarios for the current user and redirect to the dashboard.

    Parameters:
        scenario_name (str): Name of the scenario to stop.
        stop_all (bool): If True, stop all scenarios; otherwise stop only the specified one.
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        RedirectResponse: Redirects to the '/platform/dashboard' endpoint.

    Raises:
        HTTPException: 401 Unauthorized if the user is not authenticated or lacks permission.
    """
    if "user" in session:
        user = await get_user_by_scenario_name(scenario_name)
        user_data = user_data_store.get(user)
        if user_data is None:
            for _k, _v in user_data_store.items():
                if str(_k).lower() == str(user).lower():
                    user_data = _v
                    break
        if user_data is None:
            user_data = UserData()
            user_data_store[user] = user_data

        if session["role"] == "demo":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
        if stop_all:
            user_data.stop_all_scenarios_event.set()
            user_data.scenarios_list_length = 0
            user_data.scenarios_finished = 0
            await stop_scenario_by_name(scenario_name, user)
        else:
            user_data.finish_scenario_event.set()
            user_data.scenarios_list_length -= 1
            await stop_scenario_by_name(scenario_name, user)
        return RedirectResponse(url="/platform/dashboard")
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


async def remove_scenario(scenario_name=None, user=None):
    """
    Remove all data and resources associated with a scenario, including nodes, notes, and files.

    Parameters:
        scenario_name (str, optional): Name of the scenario to remove.
        user (str, optional): Username associated with the scenario.

    Returns:
        None
    """

    user_data = user_data_store.setdefault(user, UserData())

    if settings.advanced_analytics:
        logging.info("Advanced analytics enabled")
    # Remove registered nodes and conditions
    user_data.nodes_registration.pop(scenario_name, None)
    await remove_nodes_by_scenario_name(scenario_name)
    await remove_scenario_by_name(scenario_name)
    try:
        await remove_note(scenario_name)
    except Exception:
        # The scenario is already deleted from the database; a leftover note
        # must not turn a successful deletion into an error.
        logging.exception(f"Could not remove the note of scenario {scenario_name}; the row is already deleted")


@app.get("/platform/dashboard/{scenario_name}/relaunch")
async def nebula_relaunch_scenario(
    scenario_name: str, background_tasks: BackgroundTasks, session: dict = Depends(get_session)
):
    """
    Relaunch a previously run scenario by loading its configuration, enqueuing it,
    and starting execution in the background.

    Parameters:
        scenario_name (str): Name of the scenario to relaunch.
        background_tasks (BackgroundTasks): FastAPI BackgroundTasks instance for deferred execution.
        session (dict): Session data extracted via dependency.

    Returns:
        RedirectResponse: Redirects to the '/platform/dashboard' endpoint.

    Raises:
        HTTPException: 401 Unauthorized if the user is not authenticated or lacks permission.
    """
    # This in-memory queue is created by the dashboard. A valid session can
    # survive a frontend restart while the process-local store is reset, so a
    # direct index here would turn a valid deployment into a 500 KeyError.
    user_data = user_data_store.setdefault(session["user"], UserData())

    if "user" in session:
        if session["role"] == "demo":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
        elif session["role"] == "user":
            if not await check_scenario_with_role(session["role"], scenario_name):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

        scenario_path = FileUtils.check_path(settings.config_dir, os.path.join(scenario_name, "scenario.json"))
        with open(scenario_path) as scenario_file:
            scenario = json.load(scenario_file)

        user_data.scenarios_list_length = user_data.scenarios_list_length + 1

        if user_data.scenarios_list_length == 1:
            user_data.scenarios_finished = 0
            user_data.scenarios_list.clear()
            user_data.scenarios_list.append(scenario)
            background_tasks.add_task(run_scenarios, session["role"], session["user"])
        else:
            user_data.scenarios_list.append(scenario)

        return RedirectResponse(url="/platform/dashboard", status_code=303)
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


@app.get("/platform/dashboard/{scenario_name}/remove")
async def nebula_remove_scenario(scenario_name: str, session: dict = Depends(get_session)):
    """
    Remove a scenario for the authenticated user and redirect back to the dashboard.

    Parameters:
        scenario_name (str): Name of the scenario to remove.
        session (dict): Session data extracted via dependency.

    Returns:
        RedirectResponse: Redirects to the '/platform/dashboard' endpoint.

    Raises:
        HTTPException: 401 Unauthorized if the user is not authenticated or lacks permission.
    """
    if "user" in session:
        if session["role"] == "demo":
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
        elif session["role"] == "user":
            if not await check_scenario_with_role(session["role"], scenario_name):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
        await remove_scenario(scenario_name, session["user"])
        return RedirectResponse(url="/platform/dashboard")
    else:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


if settings.advanced_analytics:
    logging.info("Advanced analytics enabled")
else:
    logging.info("Advanced analytics disabled")

    # TENSORBOARD START


@app.get("/platform/dashboard/statistics/", response_class=HTMLResponse)
@app.get("/platform/dashboard/{scenario_name}/statistics/", response_class=HTMLResponse)
async def nebula_dashboard_statistics(request: Request, scenario_name: str = None):
    """
    Render the TensorBoard statistics page for all experiments or filter by scenario.

    Parameters:
        request (Request): FastAPI request object.
        scenario_name (str, optional): Scenario name to filter statistics by; defaults to None.

    Returns:
        TemplateResponse: Rendered 'statistics.html' with the appropriate URL parameter for TensorBoard.
    """
    statistics_url = "/platform/statistics/"
    if scenario_name is not None:
        statistics_url += f"?smoothing=0&runFilter={scenario_name}"

    from nebula.frontend.metrics import synthetic as demo_data

    try:
        if demo_data.is_enabled():
            demo_data.ensure_event_logs(settings.log_dir)
        else:
            demo_data.cleanup_event_logs(settings.log_dir)
    except Exception:
        pass

    return templates.TemplateResponse(
        "statistics.html",
        {"request": request, "statistics_url": statistics_url, "scenario_name": scenario_name or ""},
    )


@app.api_route("/platform/statistics/", methods=["GET", "POST"])
@app.api_route("/platform/statistics/{path:path}", methods=["GET", "POST"])
async def statistics_proxy(request: Request, path: str = None, session: dict = Depends(get_session)):
    """
    Proxy requests to the TensorBoard backend to fetch experiment statistics,
    rewriting URLs and filtering headers as needed.

    Parameters:
        request (Request): FastAPI request object with original headers, cookies, and body.
        path (str, optional): Specific TensorBoard sub-path to proxy; defaults to None.
        session (dict): Session data extracted via dependency.

    Returns:
        Response: The proxied TensorBoard response with adjusted headers and content.

    Raises:
        HTTPException: 401 Unauthorized if the user is not authenticated.
    """
    if "user" not in session:
        raise HTTPException(status_code=401)

    query_string = urlencode(request.query_params)

    tb_host = os.environ.get("NEBULA_TENSORBOARD_HOST", "127.0.0.1")
    url = f"http://{tb_host}:{settings.statistics_port}"
    tensorboard_url = f"{url}{('/' + path) if path else ''}" + ("?" + query_string if query_string else "")

    excluded_request_headers = {"host", "cookie", "authorization", "connection", "content-length", "transfer-encoding"}
    headers = {key: value for key, value in request.headers.items() if key.lower() not in excluded_request_headers}

    excluded_response_headers = {
        "content-encoding",
        "content-length",
        "transfer-encoding",
        "connection",
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.request(
            method=request.method,
            url=tensorboard_url,
            headers=headers,
            content=await request.body(),
            cookies=request.cookies,
            follow_redirects=False,
        )

    filtered_headers = [
        (name, value) for name, value in response.headers.items() if name.lower() not in excluded_response_headers
    ]

    content_type = response.headers.get("content-type", "")
    if "text/html" in content_type:
        content = response.text
        content = content.replace("url(/", "url(/platform/statistics/")
        content = content.replace('src="/', 'src="/platform/statistics/')
        content = content.replace('href="/', 'href="/platform/statistics/')
        return Response(content, response.status_code, dict(filtered_headers))

    if path and path.endswith(".js"):
        content = response.text
        content = content.replace(
            "experiment/${s}/data/plugin",
            "nebula/statistics/experiment/${s}/data/plugin",
        )
        return Response(content, response.status_code, dict(filtered_headers))

    return Response(response.content, response.status_code, dict(filtered_headers))


@app.get("/experiment/{path:path}")
@app.post("/experiment/{path:path}")
async def metrics_proxy(path: str = None, request: Request = None, session: dict = Depends(get_session)):
    """
    Proxy experiment metric requests to the platform statistics endpoint.

    Parameters:
        path (str): The dynamic path segment to append to the statistics URL.
        request (Request): FastAPI request object containing query parameters.
        session (dict): Session data extracted via dependency.

    Returns:
        RedirectResponse: Redirects the client to the corresponding platform statistics experiment URL.

    Raises:
        HTTPException: 401 Unauthorized if the user is not authenticated.
    """
    if "user" not in session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")

    query_params = request.query_params
    new_url = "/platform/statistics/experiment/" + path
    if query_params:
        new_url += "?" + urlencode(query_params)

    return RedirectResponse(url=new_url)

    # TENSORBOARD END

    # SMAC CHAT START

    # SMAC API helpers (spec §12): dependency-explicit orchestration lives in
    # nebula.frontend.smac_api; routes below are thin authenticated wrappers.


def _smac_deps():
    """Build SMAC handler dependencies from frontend settings + environment."""
    from nebula.frontend.smac_api import SmacDeps

    config_dir = settings.config_dir
    databases_dir = os.path.join(os.path.dirname((config_dir or "").rstrip("/")), "databases")
    if not os.path.isdir(databases_dir):
        databases_dir = None
    # Catálogo de páginas derivado de las rutas reales de esta app: el chat
    # ofrece botones hacia ellas sin mantener una lista fija de destinos.
    from nebula.frontend.pages import build_page_catalog
    from nebula.frontend.smac_chat import resolve_gemini_keys

    gemini_keys = resolve_gemini_keys(
        os.environ.get("GEMINI_API_KEY", "") or os.environ.get("GOOGLE_API_KEY", "")
    )

    return SmacDeps(
        config_dir=config_dir,
        log_dir=settings.log_dir,
        databases_dir=databases_dir,
        controller_host=settings.controller_host,
        controller_port=settings.controller_port,
        controller_base_url=controller_base_url(),
        controller_token=_controller_token(),
        controller_name=os.environ.get("NEBULA_CONTROLLER_NAME", ""),
        api_key="\n".join(gemini_keys),
        chat_model=os.environ.get("SMAC_CHAT_MODEL", SMAC_CHAT_MODEL),
        chat_effort=os.environ.get("SMAC_CHAT_REASONING_EFFORT", SMAC_REASONING_EFFORT),
        timeout_s=float(os.environ.get("SMAC_TIMEOUT_S", str(SMAC_TIMEOUT_S))),
        max_tokens=int(os.environ.get("SMAC_CHAT_MAX_TOKENS", str(SMAC_MAX_TOKENS))),
        pages=build_page_catalog(app),
    )


@app.get("/platform/dashboard/smac/chat/", response_class=HTMLResponse)
async def nebula_dashboard_smac_chat(request: Request, session: dict = Depends(get_session)):
    """
    Render the SMAC chatbot page (conversational operator for the federation).

    Parameters:
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        HTMLResponse: Rendered 'smac_chat.html' template, or a redirect to login.
    """
    if "user" not in session:
        return RedirectResponse(url="/platform/login", status_code=status.HTTP_302_FOUND)
    scenario_name = request.query_params.get("scenario", "")
    return templates.TemplateResponse(
        "smac_chat.html",
        {
            "request": request,
            "user_logged_in": session.get("user"),
            "user_role": session.get("role", ""),
            "scenario_name": scenario_name,
        },
    )


@app.post("/platform/smac/chat/")
async def smac_chat_message(request: Request, session: dict = Depends(get_session)):
    """
    Chat with the SMAC operator assistant about a scenario.

    Body (JSON): {"message": str, "scenario": str, "page": str?, "request_id": str?, "node": str?}.
    Returns the assistant reply plus any proposed actions awaiting confirmation.
    """
    from nebula.frontend.smac_api import handle_ask

    if "user" not in session:
        raise HTTPException(status_code=401)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    body = body or {}
    status_code, payload = await handle_ask(
        _smac_deps(),
        session,
        (body.get("message") or "").strip(),
        (body.get("scenario") or "").strip(),
        request_id=body.get("request_id"),
        node=body.get("node"),
        page=(body.get("page") or "").strip(),
    )
    if status_code == 429:
        raise HTTPException(status_code=429, detail=payload.get("error", "Rate limit exceeded"))
    if status_code == 400:
        raise HTTPException(status_code=400, detail=payload.get("error", "Bad request"))
    return payload


@app.post("/platform/smac/chat/confirm")
async def smac_chat_confirm(request: Request, session: dict = Depends(get_session)):
    """
    Confirm (or reject) a proposed chat action.

    Body (JSON): {"id": str, "confirm": bool, "confirm_name": str?}. On
    confirmation the action is executed and the result returned for the UI.
    ``stop_scenario`` additionally requires ``confirm_name`` == scenario name.
    """
    from nebula.frontend.smac_api import handle_confirm

    if "user" not in session:
        raise HTTPException(status_code=401)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    body = body or {}
    status_code, payload = await handle_confirm(
        _smac_deps(), session, body.get("id", ""), bool(body.get("confirm", False)), body.get("confirm_name")
    )
    if status_code == 403:
        raise HTTPException(status_code=403, detail=payload.get("detail", "Forbidden"))
    if status_code == 404:
        raise HTTPException(status_code=404, detail=payload.get("detail", "Not found"))
    return payload


@app.post("/platform/smac/resume")
async def smac_resume(request: Request, session: dict = Depends(get_session)):
    """
    Manual resume override while the scenario is auto-paused for suggestions.

    Body (JSON): {"scenario": str}. Only resumes pauses issued by the agent
    itself (manual pauses are never touched). Operator/admin only.
    """
    from nebula.frontend.smac_api import handle_resume

    if "user" not in session:
        raise HTTPException(status_code=401)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    body = body or {}
    status_code, payload = await handle_resume(_smac_deps(), session, (body.get("scenario") or "").strip())
    if status_code == 403:
        raise HTTPException(status_code=403, detail=payload.get("error", "Forbidden"))
    if status_code == 400:
        raise HTTPException(status_code=400, detail=payload.get("error", "Bad request"))
    return payload


@app.get("/platform/smac/draft/{draft_id}")
async def smac_get_draft(draft_id: str, request: Request, session: dict = Depends(get_session)):
    """
    Load a new-simulation draft (Fase 4) for the creation page to preload.

    Auth + owner + TTL checked by ``load_draft``: 400 invalid id, 403 another
    user's draft, 404 missing/expired. Never served cross-user.
    """
    from nebula.frontend.smac_chat import load_draft

    if "user" not in session:
        raise HTTPException(status_code=401)
    status_code, payload = load_draft(_smac_deps().config_dir, draft_id, session.get("user"))
    if status_code != 200:
        raise HTTPException(status_code=status_code, detail=payload.get("error", "not found"))
    return payload


@app.get("/platform/smac/state")
async def smac_panel_state(request: Request, session: dict = Depends(get_session)):
    """
    Full cognitive-panel state for a scenario (topology + nodes + decisions).

    Query param: ``scenario``. Polled by the panel every few seconds to
    correlate LLM reasoning with live topology.
    """
    from nebula.frontend.smac_api import get_panel_state

    if "user" not in session:
        raise HTTPException(status_code=401)
    scenario_name = (request.query_params.get("scenario") or "").strip()
    if not scenario_name:
        raise HTTPException(status_code=400, detail="Query param 'scenario' is required")
    return get_panel_state(_smac_deps(), scenario_name, session.get("user"))


@app.get("/platform/smac/lineage")
async def smac_lineage(request: Request, session: dict = Depends(get_session)):
    """
    Resume lineage (ancestors) of a scenario, oldest first.

    Query param: ``scenario``. The floating chat uses it to inherit the thread
    only from the scenarios this one was derived from.
    """
    from nebula.frontend.smac_api import scenario_ancestors

    if "user" not in session:
        raise HTTPException(status_code=401)
    scenario_name = (request.query_params.get("scenario") or "").strip()
    if not scenario_name:
        raise HTTPException(status_code=400, detail="Query param 'scenario' is required")
    return scenario_ancestors(_smac_deps(), scenario_name)


@app.get("/platform/api/smac/crew/trace")
async def smac_crew_trace(request: Request, session: dict = Depends(get_session)):
    """
    Recent auditable crew decisions for a scenario (``crew_trace.jsonl``).

    Query params: ``scenario`` (required), ``limit`` (1..200, default 50).
    """
    from nebula.frontend.agentic_context import recent_traces

    if "user" not in session:
        raise HTTPException(status_code=401)
    scenario_name = (request.query_params.get("scenario") or "").strip()
    if not scenario_name:
        raise HTTPException(status_code=400, detail="Query param 'scenario' is required")
    try:
        limit = int(request.query_params.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    return {
        "scenario": scenario_name,
        "traces": recent_traces(_smac_deps(), scenario_name, max(1, min(200, limit))),
    }


@app.post("/platform/smac/analyze")
async def smac_analyze(request: Request, session: dict = Depends(get_session)):
    """
    One-shot LLM situation report for a scenario (State / Risks / Next actions).

    Body (JSON): {"scenario": str}. Returns {"analysis": str}.
    """
    from nebula.frontend.smac_api import handle_analyze

    if "user" not in session:
        raise HTTPException(status_code=401)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    status_code, payload = await handle_analyze(_smac_deps(), session, ((body or {}).get("scenario") or "").strip())
    if status_code == 429:
        raise HTTPException(status_code=429, detail=payload.get("error", "Rate limit exceeded"))
    if status_code == 400:
        raise HTTPException(status_code=400, detail=payload.get("error", "Bad request"))
    return payload


@app.post("/platform/smac/propose")
async def smac_propose_action(request: Request, session: dict = Depends(get_session)):
    """
    Propose a control action from the panel (returns a confirmation id).

    Body (JSON): {"scenario": str, "kind": str, "params": dict, "description": str}.
    The action only runs after confirmation via ``/platform/smac/chat/confirm``.
    """
    from nebula.frontend.smac_api import handle_propose

    if "user" not in session:
        raise HTTPException(status_code=401)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    body = body or {}
    status_code, payload = handle_propose(
        _smac_deps(),
        session,
        body.get("scenario", ""),
        body.get("kind", ""),
        body.get("params", {}) or {},
        body.get("description", ""),
    )
    if status_code == 403:
        raise HTTPException(status_code=403, detail=payload.get("error", "Forbidden"))
    if status_code == 400:
        raise HTTPException(status_code=400, detail=payload.get("error", "Bad request"))
    return payload


@app.post("/platform/api/smac/actions/execute")
async def smac_api_execute(request: Request, session: dict = Depends(get_session)):
    """
    Spec §4.3 unified execution endpoint (chat and manual buttons share it).

    Body (JSON): {"action": {"type": str, "params": dict}, "confirmation_token": str}.
    The token binds the exact proposal; mismatches are rejected without
    consuming it. Returns {"status": "ok"|"error"|"needs_confirm_name", ...}.
    """
    from nebula.frontend.smac_api import handle_execute_token

    if "user" not in session:
        raise HTTPException(status_code=401)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    body = body or {}
    status_code, payload = await handle_execute_token(
        _smac_deps(), session, body.get("action") or {}, body.get("confirmation_token", "")
    )
    if status_code in (403, 404):
        raise HTTPException(status_code=status_code, detail=payload.get("detail", "error"))
    if status_code == 400:
        raise HTTPException(status_code=400, detail=payload.get("detail", "Bad request"))
    return payload


@app.get("/platform/api/smac/events")
async def smac_api_events(request: Request, session: dict = Depends(get_session)):
    """
    Spec §4.5 proactive alerts as Server-Sent Events.

    Query param: ``scenario``. Emits ``predicted_straggler``, ``node_offline``,
    ``node_back``, ``aggregator_switched``, ``scenario_status`` and
    ``scenario_finished`` events (``text/event-stream``).
    """
    from nebula.frontend.smac_api import watch_scenario_events

    if "user" not in session:
        raise HTTPException(status_code=401)
    scenario_name = (request.query_params.get("scenario") or "").strip()
    if not scenario_name:
        raise HTTPException(status_code=400, detail="Query param 'scenario' is required")
    deps = _smac_deps()
    username = session.get("user")
    return StreamingResponse(
        watch_scenario_events(deps, scenario_name, username),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/platform/api/smac/metrics")
async def smac_api_metrics(session: dict = Depends(get_session)):
    """
    Spec §11 backend metrics: ask/degradation/action counters and latency p50/p95.
    """
    from nebula.frontend.smac_chat import get_metrics

    if "user" not in session:
        raise HTTPException(status_code=401)
    return get_metrics()

    # SMAC CHAT END


    # METRICS API START (SMAC improvements §4.3, Fase 1: una única fuente de
    # verdad para UI y agente; rutas finas sobre MetricsService).


def _metrics_service():
    """Build the metrics service from frontend settings."""
    from nebula.frontend.metrics import MetricsService
    from nebula.frontend.metrics import synthetic as demo_data

    config_dir = settings.config_dir
    databases_dir = os.path.join(os.path.dirname((config_dir or "").rstrip("/")), "databases")
    if not os.path.isdir(databases_dir):
        databases_dir = None
    if demo_data.is_enabled():
        try:
            demo_data.ensure_database(databases_dir)
        except Exception as exc:
            logging.warning("synthetic | cannot persist demo metrics: %s", exc)
    return MetricsService(
        log_dir=settings.log_dir,
        databases_dir=databases_dir,
        config_dir=config_dir,
    )


async def _require_scenario_access(session: dict, scenario_id: str):
    """401 sin sesión, 400 id inválido, 403 sin permiso de rol."""
    from nebula.frontend.metrics import check_scenario_id
    from nebula.frontend.metrics import synthetic as demo_data

    if "user" not in session:
        raise HTTPException(status_code=401)
    try:
        check_scenario_id(scenario_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid scenario id")
    # Los escenarios demo (NEBULA_DEMO_DATA=1) no existen en el controlador:
    # cualquier usuario autenticado puede abrirlos para previsualizar la UI.
    if demo_data.is_synthetic(scenario_id):
        return
    if not await check_scenario_with_role(session.get("role"), scenario_id):
        raise HTTPException(status_code=403, detail="Scenario not allowed for this role")


@app.get("/platform/api/scenarios")
async def metrics_list_scenarios(session: dict = Depends(get_session)):
    """Lista de escenarios recientes visibles para el usuario/rol."""
    if "user" not in session:
        raise HTTPException(status_code=401)
    return await get_scenarios(session.get("user"), session.get("role"))


@app.get("/platform/api/scenarios/{scenario_id}/summary")
async def metrics_scenario_summary(scenario_id: str, session: dict = Depends(get_session)):
    """Digest precomputado del escenario (meta + métricas + nodos + eventos)."""
    await _require_scenario_access(session, scenario_id)
    svc = _metrics_service()
    # Sprint 2: hallazgos del exec-interpreter tras la bandera
    # `adaptive_agent.exec_interpreter` de scenario.json (apagado por defecto).
    try:
        from nebula.frontend.exec_interpreter import interpreter_enabled

        flag = interpreter_enabled(settings.config_dir, scenario_id)
    except Exception:
        flag = False
    try:
        payload, info = svc.summary(scenario_id, findings_enabled=flag)
    except LookupError:
        raise HTTPException(status_code=404, detail="Scenario not found")
    return JSONResponse(
        content=payload,
        headers={"X-Cache": "HIT" if info["cached"] else "MISS", "X-Elapsed-Ms": str(info["elapsed_ms"])},
    )


@app.get("/platform/api/scenarios/{scenario_id}/metrics")
async def metrics_scenario_series(
    scenario_id: str,
    metric: str,
    node_ids: str | None = None,
    round_from: int | None = None,
    round_to: int | None = None,
    max_points: int = SERIES_DEFAULT_POINTS,
    session: dict = Depends(get_session),
):
    """Serie canónica por ronda (+ media global con scope=global)."""
    from nebula.config.defaults import SERIES_HARD_CAP
    from nebula.frontend.metrics import METRIC_META

    await _require_scenario_access(session, scenario_id)
    svc = _metrics_service()
    ids = None
    if node_ids:
        try:
            ids = [int(x) for x in node_ids.split(",") if x.strip() != ""]
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid node_ids")
    capped = max_points != max(1, min(max_points, SERIES_HARD_CAP))
    try:
        rows, info = svc.series(
            scenario_id, metric,
            node_ids=ids, round_from=round_from, round_to=round_to,
            max_points=max(1, min(max_points, SERIES_HARD_CAP)),
        )
    except KeyError:
        raise HTTPException(
            status_code=400,
            detail={"code": "METRIC_NOT_LOGGED",
                    "message": f"No hay '{metric}'.",
                    "available_metrics": svc.available_metrics(scenario_id)},
        )
    return {"metric": metric, "meta": METRIC_META[metric], "points": info["points"],
            "warnings": info["warnings"], "series": rows, "truncated": capped}


@app.get("/platform/api/scenarios/{scenario_id}/events")
async def metrics_scenario_events(
    scenario_id: str,
    node_id: int | None = None,
    types: str | None = None,
    session: dict = Depends(get_session),
):
    """Eventos del escenario (auditoría + ciclo de vida), filtrables."""
    await _require_scenario_access(session, scenario_id)
    svc = _metrics_service()
    kinds = [t.strip() for t in types.split(",") if t.strip()] if types else None
    events = svc.events(scenario_id, node_id=node_id, types=kinds)
    return {"scenario": scenario_id, "count": len(events), "events": events}


@app.get("/platform/api/scenarios/{scenario_id}/action-checkpoints")
async def metrics_scenario_action_checkpoints(
    scenario_id: str,
    session: dict = Depends(get_session),
):
    """Lifecycle and saved before/after metric checkpoints for agent changes."""
    await _require_scenario_access(session, scenario_id)
    actions = _metrics_service().action_checkpoints(scenario_id)
    return {"scenario": scenario_id, "count": len(actions), "actions": actions}

    # METRICS API END


def zipdir(path, ziph):
    """
    Recursively add all files from a directory into a zip archive.

    Parameters:
        path (str): The root directory whose contents will be zipped.
        ziph (zipfile.ZipFile): An open ZipFile handle to which files will be written.

    Returns:
        None
    """
    # ziph is zipfile handle
    for root, _, files in os.walk(path):
        for file in files:
            ziph.write(
                os.path.join(root, file),
                os.path.relpath(os.path.join(root, file), os.path.join(path, "..")),
            )


@app.get("/platform/dashboard/{scenario_name}/download/logs")
async def nebula_dashboard_download_logs_metrics(
    scenario_name: str, request: Request, session: dict = Depends(get_session)
):
    """
    Package scenario logs and configuration into a zip archive and stream it to the client.

    Parameters:
        scenario_name (str): Name of the scenario whose files are to be downloaded.
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        StreamingResponse: A zip file containing the scenario's logs and configuration.

    Raises:
        HTTPException: 401 Unauthorized if the user is not logged in.
        HTTPException: 400 Bad Request if the scenario id is invalid.
        HTTPException: 403 Forbidden if the role cannot access the scenario.
        HTTPException: 404 Not Found if the log or config folder does not exist.
    """
    if "user" in session:
        await _require_scenario_access(session, scenario_name)
        log_folder = FileUtils.check_path(settings.log_dir, scenario_name)
        config_folder = FileUtils.check_path(settings.config_dir, scenario_name)
        if os.path.exists(log_folder) and os.path.exists(config_folder):
            # Crear un archivo zip con los logs y los archivos de configuración, enviarlo al usuario
            memory_file = io.BytesIO()
            with zipfile.ZipFile(memory_file, "w", zipfile.ZIP_DEFLATED) as zipf:
                zipdir(log_folder, zipf)
                zipdir(config_folder, zipf)

            memory_file.seek(0)

            return StreamingResponse(
                memory_file,
                media_type="application/zip",
                headers={"Content-Disposition": f"attachment; filename={scenario_name}.zip"},
            )
        else:
            raise HTTPException(status_code=404, detail="Log or config folder not found")
    else:
        raise HTTPException(status_code=401)


@app.get("/platform/api/operator-changes/{scenario_name}")
async def nebula_operator_changes(scenario_name: str, session: dict = Depends(get_session)):
    """Return operator (SMAC) commands applied to a scenario for highlighting."""
    if "user" not in session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Login required")
    scenario_name = _validate_scenario_name(scenario_name)
    await _require_scenario_access(session, scenario_name)

    import glob as _glob
    changes = []
    base = os.environ.get("NEBULA_CONFIG_DIR")
    if base:
        folder = os.path.join(base, scenario_name, "operator_commands")
        if os.path.isdir(folder):
            for cmd_path in sorted(_glob.glob(os.path.join(folder, "*.json"))):
                if ".result." in os.path.basename(cmd_path):
                    continue
                try:
                    with open(cmd_path) as f:
                        cmd = json.load(f)
                except Exception:
                    continue
                cid = cmd.get("id") or os.path.splitext(os.path.basename(cmd_path))[0]
                results = []
                for res_path in _glob.glob(os.path.join(folder, f"{cid}.result.*.json")):
                    try:
                        with open(res_path) as f:
                            results.append(json.load(f))
                    except Exception:
                        pass
                changes.append({
                    "id": cid,
                    "action": cmd.get("action"),
                    "params": cmd.get("params", {}),
                    "target": cmd.get("target"),
                    "issued_at": cmd.get("issued_at"),
                    "results": results,
                })
    return JSONResponse({"status": "success", "changes": changes})


@app.get("/platform/dashboard/deployment/", response_class=HTMLResponse)
async def nebula_dashboard_deployment(request: Request, session: dict = Depends(get_session)):
    """
    Render the deployment dashboard with running scenarios and GPU availability.

    Parameters:
        request (Request): FastAPI request object.
        session (dict): Session data extracted via dependency.

    Returns:
        HTMLResponse: Rendered 'deployment.html' template with scenario and GPU context.

    Raises:
        HTTPException: 403 Forbidden when the role is not allowed to deploy scenarios.
    """
    if "user" not in session:
        login_url = f"/platform/login?{urlencode({'next': request.url.path})}"
        return RedirectResponse(url=login_url, status_code=status.HTTP_302_FOUND)
    _require_session_role(session, ROLE_ADMIN, ROLE_OPERATOR)

    scenario_running = await get_running_scenarios()
    return templates.TemplateResponse(
        "deployment.html",
        {
            "request": request,
            "scenario_running": scenario_running,
            "user_logged_in": session.get("user"),
            "user_role": session.get("role", ""),
        },
    )


async def assign_available_gpu(scenario_data, role):
    """
    Assign available GPU(s) or default to CPU for a scenario based on system resources and user role.

    Parameters:
        scenario_data (dict): Scenario configuration dict to be updated with accelerator settings.
        role (str): User role ('user', 'admin', or other).

    Returns:
        dict: Updated scenario_data including 'accelerator' and 'gpu_id' fields.
    """
    available_gpus = []

    response = await get_available_gpus()
    # Obtain available system_gpus
    available_system_gpus = response.get("available_gpus", None) if response is not None else None

    if available_system_gpus:
        running_scenarios = await get_running_scenarios(get_all=True)
        # Obtain currently used gpus
        if running_scenarios:
            running_gpus = []
            # Obtain associated gpus of the running scenarios
            for scenario in running_scenarios:
                scenario_gpus = json.loads(scenario["gpu_id"])
                # Obtain the list of gpus in use without duplicates
                for gpu in scenario_gpus:
                    if gpu not in running_gpus:
                        running_gpus.append(gpu)

            # Add available system gpus if they are not in use
            for gpu in available_system_gpus:
                if gpu not in running_gpus:
                    available_gpus.append(gpu)
        else:
            available_gpus = available_system_gpus

    # Assign gpus based in user role
    if len(available_gpus) > 0:
        if role == "user":
            scenario_data["accelerator"] = "gpu"
            scenario_data["gpu_id"] = [available_gpus.pop()]
        elif role == "admin":
            scenario_data["accelerator"] = "gpu"
            scenario_data["gpu_id"] = available_gpus
        else:
            scenario_data["accelerator"] = "cpu"
            scenario_data["gpu_id"] = []
    else:
        scenario_data["accelerator"] = "cpu"
        scenario_data["gpu_id"] = []

    return scenario_data


async def run_scenario(scenario_data: dict, role: str, user: str) -> str:
    """
    Deploy a single scenario (physical / docker / process).

    • If it's physical → wait for all Raspberry nodes to be free.
    • Then reserve GPU/CPU based on availability and role.
    • Call the controller to launch the scenario.
    • Record the necessary info to track node completion.

    Returns:
        str: The name of the launched scenario.
    """
    user_data = user_data_store[user]

    # PHYSICAL  ➜ wait until all nodes are idle
    is_physical = scenario_data.get("deployment") == "physical"
    phys_ips = scenario_data.get("physical_ips", [])

    if is_physical:
        wait_start = asyncio.get_event_loop().time()
        while not await physical_nodes_available(phys_ips):
            elapsed = int(asyncio.get_event_loop().time() - wait_start)
            mins, secs = divmod(elapsed, 60)
            logging.info(
            f"[{scenario_data.get('scenario_title', 'Unnamed')}] "
            f"Raspberry nodes busy – waited {mins:02d}:{secs:02d}; "
            f"retrying in {_frontend_defaults.PHYSICAL_BUSY_S:g} s…"
        )
            await asyncio.sleep(_frontend_defaults.PHYSICAL_BUSY_S)  # §7

    # Reserve CPU/GPU based on availability and role
    scenario_data = await assign_available_gpu(scenario_data, role)

    # Launch on the controller
    scenario_name = await deploy_scenario(scenario_data, role, user)

    # Register for synchronization
    user_data.nodes_registration[scenario_name] = {
        "n_nodes": scenario_data["n_nodes"],
        "nodes": set(),
        "condition": asyncio.Condition(),
    }

    return scenario_name


async def scenario_reached_terminal_status(scenario_name: str) -> bool:
    """True when the controller no longer lists the scenario as running.

    The controller closes a scenario as soon as the federation reaches its last
    round, so this tells the orchestrator that the training ended even if the
    final "done" report never arrived.
    """
    if not scenario_name:
        return False
    try:
        scenario = await get_scenario_by_name(scenario_name)
    except Exception as e:
        logging.warning(f"Could not read status of scenario {scenario_name}: {e}")
        return False
    if not scenario:
        return False
    status = str(scenario.get("status") or "").strip().lower()
    return status in ("completed", "finished")


# Deploy the list of scenarios
async def run_scenarios(role, user):
    """
    Sequentially execute all enqueued scenarios for a user, waiting for each to complete
    and for sufficient resources before starting the next.

    Parameters:
        role (str): The role of the user initiating the scenarios.
        user (str): Username associated with the scenarios.

    Returns:
        None
    """
    try:
        user_data = user_data_store[user]

        for scenario_data in user_data.scenarios_list:
            user_data.finish_scenario_event.clear()
            logging.info(f"Running scenario {scenario_data['scenario_title']}")
            scenario_name = await run_scenario(scenario_data, role, user)
            # Waits till the scenario is completed
            while not user_data.finish_scenario_event.is_set() and not user_data.stop_all_scenarios_event.is_set():
                # The scenario closes itself when the rounds finish. Relying only
                # on the "done" report would block the queue forever if that
                # report is lost.
                if await scenario_reached_terminal_status(scenario_name):
                    logging.info(f"Scenario {scenario_name} reached its last round; releasing the queue")
                    user_data.finish_scenario_event.set()
                    break
                await asyncio.sleep(_frontend_defaults.FINISH_POLL_S)  # §7

            # Wait until theres enough resources to launch the next scenario
            while not await check_enough_resources():
                await asyncio.sleep(_frontend_defaults.RESOURCE_POLL_S)  # §7

            if user_data.stop_all_scenarios_event.is_set():
                user_data.stop_all_scenarios_event.clear()
                user_data.scenarios_list_length = 0
                return
            user_data.scenarios_finished += 1
            await asyncio.sleep(_frontend_defaults.CONTROLLER_RETRY_S)  # §7
    finally:
        user_data.scenarios_list_length = 0


@app.post("/platform/dashboard/deployment/run")
async def nebula_dashboard_deployment_run(
    request: Request,
    background_tasks: BackgroundTasks,
    session: dict = Depends(get_session),
):
    """
    Handle incoming deployment requests to run one or more scenarios, enqueue them,
    and trigger background execution.

    Parameters:
        request (Request): FastAPI request object containing a JSON list of scenarios to run.
        background_tasks (BackgroundTasks): Instance for scheduling tasks.
        session (dict): Session data extracted via dependency.

    Returns:
        RedirectResponse: Redirects to '/platform/dashboard' on successful enqueue.

    Raises:
        HTTPException: 401 Unauthorized if the user is not logged in or content type is invalid.
        HTTPException: 503 Service Unavailable if resources are insufficient.
    """
    enough_resources = await check_enough_resources()

    if "user" not in session:
        raise HTTPException(status_code=401, detail="Login in to deploy scenarios")
    elif not enough_resources:
        raise HTTPException(status_code=503, detail="Not enough resources to run a scenario")

    if request.headers.get("content-type") != "application/json":
        raise HTTPException(status_code=401)

    data = await request.json()
    # A valid session can survive a frontend restart while this process-local
    # queue has been reset. Recreate it so a new deployment does not fail 500.
    user_data = user_data_store.setdefault(session["user"], UserData())

    if user_data.scenarios_list_length < 1:
        user_data.scenarios_finished = 0
        user_data.scenarios_list_length = len(data)
        user_data.scenarios_list = data
        background_tasks.add_task(run_scenarios, session["role"], session["user"])
    else:
        user_data.scenarios_list_length += len(data)
        user_data.scenarios_list.extend(data)
        await asyncio.sleep(_frontend_defaults.PHYSICAL_FINISH_S)  # §7
    logging.info(
        f"Running deployment with {len(data)} scenarios_list_length: {user_data.scenarios_list_length} scenarios"
    )
    return RedirectResponse(url="/platform/dashboard", status_code=303)
    # return Response(content="Success", status_code=200)


if __name__ == "__main__":
    # Parse args from command line
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080, help="Port to run the frontend on.")
    args = parser.parse_args()
    logging.info(f"Starting frontend on port {args.port}")
    import uvicorn

    uvicorn.run(app, host=os.environ.get("NEBULA_BIND_HOST", "127.0.0.1"), port=args.port)
