"""Ask the university's mail server whether an address exists — without sending anything.

Opens one SMTP session to the domain's MX and issues RCPT TO for a list of candidate addresses.
Exchange Online answers ``250`` for a real recipient (including any alias the directory accepts)
and ``550 5.1.10 RESOLVER.ADR.RecipientNotFound`` for one that does not exist. No DATA phase is
ever entered, so no message is delivered.

Usage:
    python tools/probe_rcpt.py --mx sut-edu-eg.mail.protection.outlook.com \
        --from someone@example.com a@sut.edu.eg b@sut.edu.eg
"""

from __future__ import annotations

import argparse
import socket
import ssl
import sys


def read_reply(sock: socket.socket) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = 0
    while True:
        chunk = b""
        while not chunk.endswith(b"\n"):
            piece = sock.recv(1)
            if not piece:
                break
            chunk += piece
        if not chunk:
            break
        line = chunk.decode("utf-8", "replace").rstrip("\r\n")
        lines.append(line)
        if len(line) >= 3 and line[:3].isdigit():
            code = int(line[:3])
            if len(line) == 3 or line[3] == " ":
                break
        if len(lines) > 40:
            break
    return code, lines


def send(sock: socket.socket, text: str) -> None:
    sock.sendall((text + "\r\n").encode())


def probe(mx: str, port: int, sender: str, recipients: list[str], timeout: float = 20.0) -> int:
    raw = socket.create_connection((mx, port), timeout=timeout)
    try:
        try:
            sock = ssl.create_default_context().wrap_socket(raw, server_hostname=mx)
            tls = True
        except ssl.SSLError:
            sock = raw
            tls = False
        code, lines = read_reply(sock)
        print(f"[connect] {code} {'STARTTLS' if tls else 'plaintext'} {lines[-1] if lines else ''}")
        if code != 220:
            return 2
        send(sock, f"EHLO aesp-probe.local")
        code, lines = read_reply(sock)
        print(f"[ehlo] {code} caps={len(lines)}")
        if not tls and any("STARTTLS" in line.upper() for line in lines):
            send(sock, "STARTTLS")
            code, _ = read_reply(sock)
            if code == 220:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=mx)
                send(sock, "EHLO aesp-probe.local")
                code, _ = read_reply(sock)
                print(f"[starttls] {code}")
        send(sock, f"MAIL FROM:<{sender}>")
        code, lines = read_reply(sock)
        print(f"[mail from] {code} {lines[-1] if lines else ''}")
        if code not in (250, 251):
            return 3
        for rcpt in recipients:
            send(sock, f"RCPT TO:<{rcpt}>")
            code, lines = read_reply(sock)
            verdict = "EXISTS" if code in (250, 251) else ("UNKNOWN" if code in (450, 451, 452) else "MISSING")
            reply = lines[-1] if lines else ""
            print(f"[rcpt] {verdict:7s} {code} {rcpt} :: {reply}")
        send(sock, "QUIT")
        read_reply(sock)
        return 0
    finally:
        try:
            raw.close()
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mx", required=True)
    ap.add_argument("--port", type=int, default=25)
    ap.add_argument("--from", dest="sender", default="postmaster@example.com")
    ap.add_argument("recipients", nargs="+")
    args = ap.parse_args()
    try:
        return probe(args.mx, args.port, args.sender, args.recipients)
    except OSError as exc:
        print(f"network failure: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
