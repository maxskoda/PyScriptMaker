"""Read-only HTTPS bridge between PyScriptMaker and the local NICOS daemon."""
import argparse
import hmac
import json
import math
import os
import ssl
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import zmq


class NicosError(Exception):
    pass


@contextmanager
def nicos_session(port, user, password):
    with zmq.Context() as context, context.socket(zmq.REQ) as socket:
        socket.linger = 0
        socket.sndtimeo = 1500
        socket.rcvtimeo = 1500
        socket.maxmsgsize = 16 * 1024 * 1024
        socket.connect(f"tcp://127.0.0.1:{port}")

        def request(command, arguments=None):
            payload = [] if arguments is None else arguments
            try:
                socket.send_multipart([command.encode("ascii"), b"", json.dumps(payload).encode("utf-8")])
                frames = socket.recv_multipart()
            except zmq.ZMQError as error:
                raise NicosError(f"NICOS did not answer {command} on NDXINTER loopback.") from error
            if len(frames) != 3 or frames[0] != b"ok":
                raise NicosError(f"NICOS rejected {command} or returned an unexpected reply.")
            try:
                return json.loads(frames[2])
            except (ValueError, UnicodeError) as error:
                raise NicosError("NICOS returned an invalid JSON reply.") from error

        banner = request("getbanner")
        if not isinstance(banner, dict) or banner.get("protocol_version") != 23 or banner.get("serializer") != "json":
            raise NicosError("Expected NICOS protocol 23 with JSON.")
        hashing = banner.get("pw_hashing")
        if hashing not in ("plain", "rsa,plain"):
            raise NicosError("NICOS did not advertise the loopback login method used in the INTER test.")
        login = request("authenticate", [{"login": user, "passwd": password, "display": ""}])
        if not isinstance(login, dict) or type(login.get("user_level")) is not int or login["user_level"] <= 0:
            raise NicosError("NICOS authentication did not return an authenticated user level.")
        try:
            yield request, banner, login
        finally:
            with suppress(NicosError):
                request("quit")


def nicos_status(port, user, password):
    with nicos_session(port, user, password) as (request, banner, login):
        status = request("getstatus")
    if not isinstance(status, dict) or not isinstance(status.get("requests"), list):
        raise NicosError("NICOS returned no queue list.")
    execution = status.get("status")
    if not isinstance(execution, list) or len(execution) != 2 or any(type(value) is not int for value in execution):
        raise NicosError("NICOS returned an unexpected execution status.")
    name = status.get("scriptname")
    mode = status.get("mode")
    return {
        "protocol_version": 23,
        "daemon_version": str(banner.get("daemon_version", "")),
        "user_level": login["user_level"],
        "status": execution,
        "script_name": name if isinstance(name, str) else "",
        "mode": mode if isinstance(mode, str) else "",
        "pending_count": len(status["requests"]),
    }



def nicos_alignment(port, user, password):
    blocks = ("HEIGHT", "PSI", "PHI", "THETA")
    # The browser cannot supply the expression or block names.
    expression = (
        "{block.lower(): __import__('genie_python.genie', fromlist=['cget'])"
        f".cget(block)['value'] for block in {blocks!r}}}"
    )
    with nicos_session(port, user, password) as (request, _, _):
        status = request("getstatus")
        if not isinstance(status, dict) or status.get("status") != [-1, -1] or status.get("requests") != []:
            raise NicosError("Wait until NICOS is idle with an empty queue before reading alignment.")
        result = request("eval", [expression, False])
    if not isinstance(result, dict) or any(
        type(result.get(block.lower())) not in (int, float) or not math.isfinite(result[block.lower()])
        for block in blocks
    ):
        raise NicosError("Could not read finite values for HEIGHT, PSI, PHI and THETA.")
    return result

def queue_print_test(port, user, password):
    label = "PyScriptMaker queue test " + uuid4().hex[:8]
    accepted = []
    with nicos_session(port, user, password) as (request, _, _):
        for index in (1, 2):
            name = f"{label} ({index}/2)"
            try:
                request_id = request("queue", [name, f"print({name!r})\n"])
            except NicosError as error:
                raise NicosError(
                    f"NICOS confirmed {len(accepted)} of 2 requests. "
                    f"Check the queue and output for {label} before retrying. {error}"
                ) from error
            accepted.append({"name": name, "id": request_id})
    return {"requests": accepted}


class BridgeHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        expected = ("Bearer " + self.server.token).encode("utf-8")
        supplied = self.headers.get("Authorization", "").encode("latin-1")
        if self.path != "/status":
            code, data = 404, {"error": "Unknown bridge route."}
        elif not hmac.compare_digest(supplied, expected):
            code, data = 401, {"error": "The bridge token was rejected."}
        else:
            try:
                data = nicos_status(self.server.nicos_port, self.server.nicos_user, self.server.nicos_password)
                code = 200
            except NicosError as error:
                code, data = 502, {"error": str(error)}
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="NDXINTER interface to listen on")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--nicos-port", type=int, default=1301, help="NICOS command port on loopback")
    parser.add_argument("--cert", required=True, help="PEM server certificate, including any intermediate certificates")
    parser.add_argument("--key", required=True, help="PEM private key")
    args = parser.parse_args()
    token = os.environ.get("PYSCRIPTMAKER_BRIDGE_TOKEN", "")
    user = os.environ.get("PYSCRIPTMAKER_NICOS_USER", "")
    password = os.environ.get("PYSCRIPTMAKER_NICOS_PASSWORD")
    if len(token) < 32 or not token.isascii() or any(not ch.isalnum() and ch not in "-_" for ch in token):
        parser.error("Set PYSCRIPTMAKER_BRIDGE_TOKEN to a random URL-safe token of at least 32 characters.")
    if not user or password is None:
        parser.error("Set PYSCRIPTMAKER_NICOS_USER and PYSCRIPTMAKER_NICOS_PASSWORD on NDXINTER.")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(args.cert, args.key)
    with ThreadingHTTPServer((args.host, args.port), BridgeHandler) as server:
        server.token = token
        server.nicos_port = args.nicos_port
        server.nicos_user = user
        server.nicos_password = password
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        print(f"Read-only NICOS bridge listening on https://{args.host}:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
