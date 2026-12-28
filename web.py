"""Localhost HTTP layer: a route table, request checks and one place for errors.

Handlers take a Request and return a Response. They raise HttpError for a
problem that the person can act on.
"""
import json
import re
import sys
import traceback
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from replay import JournalDamaged
from store import Conflict, StoreBusy, StoreDamaged, StoreError

WEB_ROOT = Path(__file__).resolve().parent / 'web'
STATIC_TYPES = {'.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8'}
MAX_BODY = 1048576
STREAM_WRITE_SECONDS = 30
SECURITY_HEADERS = {
    'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
    'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self'; frame-ancestors 'none'; form-action 'none'; object-src 'none'; base-uri 'none'"}


class HttpError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.body = status, dict(error=message, **extra)


@dataclass
class Response:
    body: bytes
    content_type: str
    status: int = 200


@dataclass
class StreamResponse:
    """Server-sent events. messages yields (id, text), or None to check that the page is still there."""
    messages: object
    content_type: str = 'text/event-stream; charset=utf-8'
    status: int = 200


def json_response(value, status=200):
    return Response(json.dumps(value).encode(), 'application/json; charset=utf-8', status)


def html_response(text):
    return Response(text.encode(), 'text/html; charset=utf-8')


def file_response(name):
    """Serve one file directly inside web/."""
    path = WEB_ROOT / name
    if re.fullmatch(r'[A-Za-z0-9_-]+\.(html|js|css)', name) is None or not path.is_file():
        raise HttpError(404, 'Not found')
    return Response(path.read_bytes(), STATIC_TYPES.get(path.suffix, 'text/html; charset=utf-8'))


@dataclass
class Request:
    method: str
    path: str
    query: dict
    headers: object
    stream: object
    params: dict = field(default_factory=dict)

    def one(self, name):
        """The single value of a query parameter, or None if it is missing or repeated."""
        values = self.query.get(name, [])
        return values[0] if len(values) == 1 else None

    def json(self):
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise HttpError(415, 'JSON requests only')
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_BODY:
                raise ValueError('request size must be between 1 and ' + str(MAX_BODY) + ' bytes')
            value = json.loads(self.stream.read(length))
            if not isinstance(value, dict):
                raise ValueError('expected a JSON object')
            return value
        except (ValueError, RecursionError) as error:
            raise HttpError(400, 'Invalid request: ' + str(error)) from error


class Router:
    def __init__(self):
        self._routes = {}

    def add(self, method, pattern, handler):
        """pattern may hold {name} parts; each matches one path segment."""
        shape = (method, re.sub(r'\{[a-z_]+\}', '{}', pattern))
        if shape in self._routes:
            raise ValueError('Route already registered: ' + method + ' ' + pattern)
        parts = re.split(r'(\{[a-z_]+\})', pattern)
        regex = ''.join('(?P<' + p[1:-1] + '>[^/]+)' if p.startswith('{') else re.escape(p) for p in parts)
        self._routes[shape] = (method, re.compile(regex), handler)

    def get(self, pattern, handler):
        self.add('GET', pattern, handler)

    def post(self, pattern, handler):
        self.add('POST', pattern, handler)

    def dispatch(self, request):
        path = request.path.rstrip('/') or '/'
        # A fixed path wins over one with {name} parts, whatever order they were registered in.
        for (_, shape), (method, regex, handler) in sorted(self._routes.items(), key=lambda r: '{}' in r[0][1]):
            match = regex.fullmatch(path) if method == request.method else None
            if match:
                request.params = {k: unquote(v) for k, v in match.groupdict().items()}
                return handler(request)
        raise HttpError(404, 'Not found')


def respond(router, request):
    """Run a request and turn every failure into a clear JSON error."""
    try:
        return router.dispatch(request)
    except HttpError as error:
        return json_response(error.body, error.status)
    except JournalDamaged as error:
        return json_response(dict(error=str(error), code=error.code), 503)
    except StoreDamaged as error:
        return json_response(dict(error=str(error), code='DATA_DAMAGED'), 503)
    except StoreBusy as error:
        return json_response(dict(error=str(error), code='BUSY'), 503)
    except Conflict as error:
        return json_response(dict(error=str(error), code='CONFLICT'), 409)
    except StoreError as error:
        return json_response(dict(error=str(error), code='STORE_UNAVAILABLE'), 503)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return json_response(dict(error='Unexpected error. The terminal running the server has the details.',
                                  code='INTERNAL'), 500)


def make_server(router, port):
    class Handler(BaseHTTPRequestHandler):
        def local_request(self):
            hosts = {name + ':' + str(self.server.server_port) for name in ('127.0.0.1', 'localhost')}
            if self.headers.get('Host') not in hosts:
                return 'Localhost Host header required'
            origin = self.headers.get('Origin')
            if origin and origin not in {'http://' + h for h in hosts}:
                return 'Same-origin localhost requests only'
            return None

        def handle_request(self):
            refused = self.local_request()
            if refused:
                response = json_response(dict(error=refused), 403)
            else:
                url = urlsplit(self.path)
                response = respond(router, Request(self.command, url.path, parse_qs(url.query), self.headers, self.rfile))
            try:
                self.send_response(response.status)
                self.send_header('Content-Type', response.content_type)
                streaming = isinstance(response, StreamResponse)
                if streaming:
                    self.send_header('Connection', 'close')
                else:
                    self.send_header('Content-Length', str(len(response.body)))
                for name, value in SECURITY_HEADERS.items():
                    self.send_header(name, value)
                self.end_headers()
                if streaming:
                    self.send_messages(response.messages)
                else:
                    self.wfile.write(response.body)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass  # The browser left.
            finally:
                if isinstance(response, StreamResponse):
                    response.messages.close()

        def send_messages(self, messages):
            self.connection.settimeout(STREAM_WRITE_SECONDS)
            self.wfile.write(b'retry: 1000\n\n')
            try:
                for message in messages:
                    if message is None:
                        self.wfile.write(b': still here\n\n')
                    else:
                        lines = ''.join('data: ' + line + '\n' for line in message[1].splitlines())
                        self.wfile.write(('id: ' + message[0] + '\n' + lines + '\n').encode())
            except OSError:
                raise
            except Exception:  # The headers are sent, so the page can only reconnect.
                traceback.print_exc(file=sys.stderr)

        do_GET = do_POST = handle_request

    return ThreadingHTTPServer(('127.0.0.1', port), Handler)
