"""Fetch the newest verification code from a real inbox (bridge for tools/create_accounts.mjs).

Uses the tested read-only IMAP client. Prints the code on stdout, nothing else, so a caller can
consume it directly. Configuration comes from the environment:

    AESP_MAIL_HOST=imap.gmail.com
    AESP_MAIL_USER=new.isnew55@gmail.com
    AESP_MAIL_PASSWORD=<16-char app password>
    AESP_MAIL_SUBJECT_HINT=verify        # optional
    AESP_MAIL_SENDER_HINT=gmail.com       # optional

Exit codes: 0 code printed · 3 no code within the window · 4 configuration missing.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aesp.core.errors import AespError  # noqa: E402
from aesp.providers.mailbox_imap import ImapConfig, ImapMailbox  # noqa: E402


def main() -> int:
    host = os.environ.get("AESP_MAIL_HOST", "imap.gmail.com")
    user = os.environ.get("AESP_MAIL_USER")
    password = os.environ.get("AESP_MAIL_PASSWORD")
    if not user or not password:
        print("AESP_MAIL_USER and AESP_MAIL_PASSWORD are required", file=sys.stderr)
        return 4

    config = ImapConfig(
        host=host,
        username=user,
        password=password,
        subject_hint=os.environ.get("AESP_MAIL_SUBJECT_HINT") or None,
        sender_hint=os.environ.get("AESP_MAIL_SENDER_HINT") or None,
    )
    mailbox = ImapMailbox(config)
    timeout = float(os.environ.get("AESP_MAIL_TIMEOUT", "90"))
    try:
        code = mailbox.wait_for_code(timeout_s=timeout, poll_s=4.0, attempts=max(1, int(timeout // 4) + 1))
    except AespError as exc:
        print(f"no code: {exc.code}", file=sys.stderr)
        return 3
    print(code)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
