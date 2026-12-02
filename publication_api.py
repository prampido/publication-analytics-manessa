import argparse
import json
import os
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen


CONSENSUS_SEARCH_ENDPOINT = "https://api.consensus.app/v1/search"
ALLOWED_ORIGINS = {
    origin.strip().rstrip("/")
    for origin in os.environ.get(
        "ALLOWED_ORIGINS",
        "https://prampido.github.io",
    ).split(",")
    if origin.strip()
}
SEARCH_WINDOW_SECONDS = 60
MAX_SEARCHES_PER_WINDOW = 20
_search_timestamps = deque()
_search_lock = Lock()


def allow_consensus_search():
    now = monotonic()
    with _search_lock:
        while _search_timestamps and now - _search_timestamps[0] >= SEARCH_WINDOW_SECONDS:
            _search_timestamps.popleft()
        if len(_search_timestamps) >= MAX_SEARCHES_PER_WINDOW:
            return False
        _search_timestamps.append(now)
        return True


class ConsensusConfigurationError(Exception):
    pass


class ConsensusApiError(Exception):
    pass


def search_consensus(query):
    api_key = os.environ.get("CONSENSUS_API_KEY", "")
    if not api_key:
        raise ConsensusConfigurationError(
            "Consensus API belum dikonfigurasi di backend."
        )

    url = f"{CONSENSUS_SEARCH_ENDPOINT}?{urlencode({'query': query})}"
    request = Request(
        url,
        headers={"x-api-key": api_key, "Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise ConsensusApiError(
            f"Consensus API mengembalikan HTTP {error.code}."
        ) from error
    except (URLError, TimeoutError) as error:
        raise ConsensusApiError("Tidak dapat menghubungi Consensus API.") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ConsensusApiError("Consensus API mengembalikan JSON yang tidak valid.") from error

    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ConsensusApiError("Respons Consensus API memiliki format yang tidak dikenal.")
    return data


class PublicationApiHandler(BaseHTTPRequestHandler):
    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.add_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def add_cors_headers(self):
        origin = self.request_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def request_origin(self):
        origin = self.headers.get("Origin", "").rstrip("/")
        if origin in ALLOWED_ORIGINS or (
            origin and urlparse(origin).netloc == self.headers.get("Host")
        ):
            return origin
        return ""

    def require_allowed_origin(self):
        if self.request_origin():
            return True
        self.send_json({"error": "Origin tidak diizinkan."}, 403)
        return False

    def do_OPTIONS(self):
        if urlparse(self.path).path != "/api/consensus-search":
            self.send_error(404)
            return
        if not self.require_allowed_origin():
            return
        self.send_response(204)
        self.add_cors_headers()
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/healthz":
            self.send_json({"status": "ok"})
            return
        if path == "/api/config/status":
            if not self.require_allowed_origin():
                return
            self.send_json({
                "consensus_configured": bool(os.environ.get("CONSENSUS_API_KEY")),
            })
            return
        self.send_error(404)

    def do_POST(self):
        if urlparse(self.path).path != "/api/consensus-search":
            self.send_error(404)
            return
        if not self.require_allowed_origin():
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json({"error": "Content-Type harus application/json."}, 415)
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json({"error": "Content-Length tidak valid."}, 400)
            return
        if content_length <= 0 or content_length > 8192:
            self.send_json({"error": "Ukuran request harus antara 1 dan 8192 byte."}, 413)
            return

        try:
            payload = json.loads(self.rfile.read(content_length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_json({"error": "Body request harus berupa JSON yang valid."}, 400)
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("query"), str):
            self.send_json({"error": "Query teks wajib diisi."}, 400)
            return

        query = payload["query"].strip()
        if not 3 <= len(query) <= 500:
            self.send_json({"error": "Query harus berisi 3 sampai 500 karakter."}, 400)
            return
        if not allow_consensus_search():
            self.send_json({"error": "Batas 20 pencarian per menit sudah tercapai."}, 429)
            return

        try:
            self.send_json(search_consensus(query))
        except ConsensusConfigurationError as error:
            self.send_json({"error": str(error)}, 503)
        except ConsensusApiError as error:
            self.send_json({"error": str(error)}, 502)

    def log_message(self, format, *args):
        print("[%s] %s" % (self.log_date_time_string(), format % args))


def main():
    parser = argparse.ArgumentParser(description="Publication dashboard Consensus API")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", default=int(os.environ.get("PORT", "8011")), type=int)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), PublicationApiHandler)
    print("Publication API listening on %s:%d" % (args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
