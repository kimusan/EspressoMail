"""Multi-account IMAP4 client and RFC 5322 MIME parser for EspressoMail."""

from __future__ import annotations

import codecs
import email
import email.header
import email.utils
import imaplib
import logging
import re
import ssl
import types
import uuid
from datetime import datetime, timezone
from email.message import Message
from typing import Any, Sequence

logger = logging.getLogger("espressomail.imap")

from espressomail.models.entities import (
    AccountConfig,
    Attachment,
    EmailMessage,
    Folder,
    FolderType,
    PGPStatus,
    SecurityType,
    classify_folder_type,
    decode_imap_utf7,
    detect_image_mime_type,
    split_folder_hierarchy,
    sanitize_terminal_text,
)
from espressomail.notifications import filter_notifiable_messages
from espressomail.storage.database import LocalStore


def decode_mime_header(raw_val: str | None) -> str:
    """Decode RFC 2047 encoded MIME header values into clean Unicode text."""
    if not raw_val:
        return ""
    try:
        parts = email.header.decode_header(str(raw_val))
        decoded: list[str] = []
        for content, charset in parts:
            if isinstance(content, bytes):
                enc = charset or "utf-8"
                if enc.lower() in ("unknown-8bit", "x-unknown"):
                    enc = "utf-8"
                try:
                    decoded.append(content.decode(enc, errors="replace"))
                except LookupError:
                    decoded.append(content.decode("utf-8", errors="replace"))
            else:
                decoded.append(str(content))
        return "".join(decoded).strip()
    except Exception:
        return str(raw_val).strip()


def parse_address_list(headers: Sequence[str]) -> list[str]:
    """Parse one or more RFC 5322 address header strings into formatted addresses."""
    out: list[str] = []
    try:
        clean_headers = [str(h) for h in headers if h]
        for name, addr in email.utils.getaddresses(clean_headers):
            clean_name = decode_mime_header(name)
            clean_addr = addr.strip()
            if not clean_addr:
                continue
            if clean_name:
                out.append(f"{clean_name} <{clean_addr}>")
            else:
                out.append(clean_addr)
    except Exception:
        pass
    return out


def parse_rfc5322_bytes(
    raw_bytes: bytes,
    account_id: str,
    folder: str = "INBOX",
    uid: int = 0,
    imap_flags: Sequence[str] = (),
) -> EmailMessage:
    """Parse raw RFC 5322 email bytes into an EmailMessage domain object.

    Uses the tolerant compat32 policy so real-world emails with non-standard headers
    never raise header-parsing exceptions during mailbox synchronization.
    """
    msg: Message = email.message_from_bytes(raw_bytes)

    msg_id_hdr = str(msg.get("Message-ID", "") or "").strip() or f"<{uuid.uuid4().hex}@local>"
    in_reply_to = str(msg.get("In-Reply-To", "") or "").strip()
    refs_raw = str(msg.get("References", "") or "").strip()
    references = [r for r in re.findall(r"<[^>]+>", refs_raw)] if refs_raw else []

    raw_subj = decode_mime_header(msg.get("Subject")) or "(No Subject)"
    subject = sanitize_terminal_text(raw_subj, multiline=False) or "(No Subject)"
    from_raw = str(msg.get("From", "") or "")
    sender_name, sender_email = email.utils.parseaddr(from_raw)
    sender_name = sanitize_terminal_text(decode_mime_header(sender_name), multiline=False)

    to_headers = msg.get_all("To") or []
    cc_headers = msg.get_all("Cc") or []
    bcc_headers = msg.get_all("Bcc") or []

    date_hdr = str(msg.get("Date", "") or "").strip()
    timestamp = 0.0
    date_iso = ""
    if date_hdr:
        try:
            dt = email.utils.parsedate_to_datetime(date_hdr)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            timestamp = dt.timestamp()
            date_iso = dt.isoformat()
        except Exception:
            pass
    if not date_iso:
        now = datetime.now(tz=timezone.utc)
        timestamp = now.timestamp()
        date_iso = now.isoformat()

    local_id = f"{account_id}:{folder}:{uid or uuid.uuid4().hex[:8]}"
    body_text_parts: list[str] = []
    body_html_parts: list[str] = []
    attachments: list[Attachment] = []
    pgp_status = PGPStatus.NONE
    pgp_raw_payload = ""

    content_type_root = msg.get_content_type().lower()
    protocol_param = str(msg.get_param("protocol", "") or "").lower()
    has_pgp_mime = "pgp" in protocol_param or "pgp" in content_type_root
    if content_type_root == "multipart/signed" and has_pgp_mime:
        pgp_status = PGPStatus.SIGNED_UNVERIFIED
    elif content_type_root == "multipart/encrypted" and has_pgp_mime:
        pgp_status = PGPStatus.ENCRYPTED

    if msg.is_multipart():
        for idx, part in enumerate(msg.walk()):
            if part.is_multipart():
                continue
            ctype = part.get_content_type().lower()
            disp_hdr = str(part.get("Content-Disposition", "") or "").lower()
            disp = "attachment" if "attachment" in disp_hdr else ("inline" if "inline" in disp_hdr else "")
            try:
                raw_filename = part.get_filename()
            except Exception:
                raw_filename = None
            filename = decode_mime_header(raw_filename)

            if ctype == "application/pgp-signature":
                pgp_status = PGPStatus.SIGNED_UNVERIFIED
                payload_bytes = part.get_payload(decode=True) or b""
                pgp_raw_payload = payload_bytes.decode("utf-8", errors="replace")
                continue
            if ctype == "application/pgp-encrypted":
                pgp_status = PGPStatus.ENCRYPTED
                continue

            try:
                payload_bytes = part.get_payload(decode=True)
            except Exception:
                payload_bytes = None
            if payload_bytes is None:
                continue

            cid_val = str(part.get("Content-ID", "") or "").strip().strip("<>")
            sniffed_img_type = detect_image_mime_type(payload_bytes)
            effective_ctype = sniffed_img_type if (ctype == "application/octet-stream" and sniffed_img_type) else ctype

            if disp == "attachment" or filename:
                fname = filename or (
                    f"image_{idx + 1}.{effective_ctype.split('/')[-1]}"
                    if effective_ctype.startswith("image/")
                    else (
                        "invite.ics"
                        if effective_ctype in ("text/calendar", "application/ics")
                        else f"attachment_{idx + 1}.bin"
                    )
                )
                att_id = f"{local_id}:att:{idx}:{fname}"
                attachments.append(
                    Attachment(
                        id=att_id,
                        message_id=local_id,
                        filename=fname,
                        content_type=effective_ctype,
                        size_bytes=len(payload_bytes),
                        content_id=cid_val,
                        is_inline=(disp == "inline" or bool(cid_val)),
                        data=payload_bytes,
                    )
                )
            elif ctype in ("text/calendar", "application/ics") or (payload_bytes and b"BEGIN:VCALENDAR" in payload_bytes):
                fname = filename or "invite.ics"
                att_id = f"{local_id}:att:{idx}:{fname}"
                attachments.append(
                    Attachment(
                        id=att_id,
                        message_id=local_id,
                        filename=fname,
                        content_type=effective_ctype or "text/calendar",
                        size_bytes=len(payload_bytes),
                        content_id=cid_val,
                        is_inline=True,
                        data=payload_bytes,
                    )
                )
            elif ctype == "text/plain":
                charset = part.get_content_charset() or "utf-8"
                if charset.lower() in ("unknown-8bit", "x-unknown"):
                    charset = "utf-8"
                try:
                    text = payload_bytes.decode(charset, errors="replace")
                except LookupError:
                    text = payload_bytes.decode("utf-8", errors="replace")
                body_text_parts.append(text)
            elif ctype == "text/html":
                charset = part.get_content_charset() or "utf-8"
                if charset.lower() in ("unknown-8bit", "x-unknown"):
                    charset = "utf-8"
                try:
                    html_str = payload_bytes.decode(charset, errors="replace")
                except LookupError:
                    html_str = payload_bytes.decode("utf-8", errors="replace")
                body_html_parts.append(html_str)
            elif effective_ctype.startswith("image/") or cid_val:
                ext = effective_ctype.split("/")[-1] if effective_ctype.startswith("image/") else "bin"
                fname = filename or (cid_val.split("@")[0] if cid_val else f"inline_image_{idx + 1}.{ext}")
                if effective_ctype.startswith("image/") and "." not in fname:
                    fname = f"{fname}.{ext}"
                att_id = f"{local_id}:att:{idx}:{fname}"
                attachments.append(
                    Attachment(
                        id=att_id,
                        message_id=local_id,
                        filename=fname,
                        content_type=effective_ctype,
                        size_bytes=len(payload_bytes),
                        content_id=cid_val,
                        is_inline=True,
                        data=payload_bytes,
                    )
                )
    else:
        try:
            payload_bytes = msg.get_payload(decode=True) or b""
        except Exception:
            payload_bytes = b""
        sniffed_root_img = detect_image_mime_type(payload_bytes)
        effective_root_ctype = (
            sniffed_root_img
            if (content_type_root == "application/octet-stream" and sniffed_root_img)
            else content_type_root
        )
        if effective_root_ctype.startswith("image/"):
            ext = effective_root_ctype.split("/")[-1]
            fname = decode_mime_header(msg.get_filename()) or f"image.{ext}"
            attachments.append(
                Attachment(
                    id=f"{local_id}:att:0:{fname}",
                    message_id=local_id,
                    filename=fname,
                    content_type=effective_root_ctype,
                    size_bytes=len(payload_bytes),
                    is_inline=True,
                    data=payload_bytes,
                )
            )
        elif effective_root_ctype in ("text/calendar", "application/ics") or (payload_bytes and b"BEGIN:VCALENDAR" in payload_bytes):
            fname = decode_mime_header(msg.get_filename()) or "invite.ics"
            attachments.append(
                Attachment(
                    id=f"{local_id}:att:0:{fname}",
                    message_id=local_id,
                    filename=fname,
                    content_type=effective_root_ctype or "text/calendar",
                    size_bytes=len(payload_bytes),
                    is_inline=True,
                    data=payload_bytes,
                )
            )
        elif not effective_root_ctype.startswith("text/"):
            raw_fname = msg.get_filename()
            fname = decode_mime_header(raw_fname) if raw_fname else ""
            if not fname:
                if "zip" in effective_root_ctype:
                    fname = "report.zip"
                elif "gzip" in effective_root_ctype or "gzip" in content_type_root:
                    fname = "report.gz"
                elif "pdf" in effective_root_ctype:
                    fname = "document.pdf"
                else:
                    fname = "attachment.bin"
            attachments.append(
                Attachment(
                    id=f"{local_id}:att:0:{fname}",
                    message_id=local_id,
                    filename=fname,
                    content_type=effective_root_ctype,
                    size_bytes=len(payload_bytes),
                    is_inline=False,
                    data=payload_bytes,
                )
            )
            body_text_parts.append(
                f"[Non-text email payload: {effective_root_ctype} attachment '{fname}' ({len(payload_bytes)} bytes)]"
            )
        else:
            charset = msg.get_content_charset() or "utf-8"
            if charset.lower() in ("unknown-8bit", "x-unknown"):
                charset = "utf-8"
            try:
                text = payload_bytes.decode(charset, errors="replace")
            except LookupError:
                text = payload_bytes.decode("utf-8", errors="replace")
            if content_type_root == "text/html":
                body_html_parts.append(text)
            else:
                body_text_parts.append(text)

    body_text = sanitize_terminal_text("\n".join(body_text_parts).strip(), multiline=True)
    body_html = "\n".join(body_html_parts).strip()

    # For multipart/signed, only keep SIGNED_UNVERIFIED if actual PGP signature payload was extracted
    if content_type_root == "multipart/signed" and pgp_status == PGPStatus.SIGNED_UNVERIFIED and not pgp_raw_payload:
        pgp_status = PGPStatus.NONE

    # Check inline OpenPGP armor markers
    if "-----BEGIN PGP SIGNED MESSAGE-----" in body_text:
        pgp_status = PGPStatus.SIGNED_UNVERIFIED
        pgp_raw_payload = body_text
    elif "-----BEGIN PGP MESSAGE-----" in body_text:
        pgp_status = PGPStatus.ENCRYPTED
        pgp_raw_payload = body_text

    flags_upper = {f.upper() for f in imap_flags}
    folder_lower = folder.lower()
    is_read = "\\SEEN" in flags_upper
    is_starred = "\\FLAGGED" in flags_upper
    is_draft = "\\DRAFT" in flags_upper or "draft" in folder_lower
    is_trashed = "\\DELETED" in flags_upper or "trash" in folder_lower or "deleted" in folder_lower
    is_answered = "\\ANSWERED" in flags_upper

    raw_headers: dict[str, str] = {}
    for k, v in msg.items():
        try:
            raw_headers[str(k)] = decode_mime_header(str(v))
        except Exception:
            pass

    thread_id = in_reply_to or (references[0] if references else msg_id_hdr)

    return EmailMessage(
        id=local_id,
        account_id=account_id,
        folder=folder,
        uid=uid,
        message_id=msg_id_hdr,
        in_reply_to=in_reply_to,
        references=references,
        thread_id=thread_id,
        subject=subject,
        sender_name=sender_name,
        sender_email=sender_email,
        recipients_to=parse_address_list(to_headers),
        recipients_cc=parse_address_list(cc_headers),
        recipients_bcc=parse_address_list(bcc_headers),
        date_iso=date_iso,
        timestamp=timestamp,
        body_text=body_text,
        body_html=body_html,
        raw_headers=raw_headers,
        is_read=is_read,
        is_starred=is_starred,
        is_draft=is_draft,
        is_trashed=is_trashed,
        is_answered=is_answered,
        pgp_status=pgp_status,
        pgp_raw_payload=pgp_raw_payload,
        attachments=attachments,
    )


def _decode_imap_wire_bytes(raw: bytes) -> str:
    """Decode raw IMAP wire bytes preferring UTF-8 with CP1252/Latin-1 fallback."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def parse_imap_list_response(item: bytes | tuple[Any, ...]) -> tuple[str, str, str] | None:
    """Parse a single IMAP LIST response line into (flags, delimiter, mailbox_name)."""
    if isinstance(item, tuple):
        if len(item) >= 2 and isinstance(item[0], bytes) and isinstance(item[1], bytes):
            header_line = _decode_imap_wire_bytes(item[0])
            literal_name = _decode_imap_wire_bytes(item[1])
            m_lit = re.match(
                r'^\s*(?:\*\s+(?:LIST|LSUB)\s+)?\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)',
                header_line,
                re.IGNORECASE,
            )
            if m_lit:
                delim = m_lit.group("delim").strip('"')
                if delim.upper() == "NIL":
                    delim = "/"
                return m_lit.group("flags"), delim, literal_name.strip()
        return None

    if not isinstance(item, bytes):
        return None

    line = _decode_imap_wire_bytes(item).strip()
    if not line:
        return None

    pattern = re.compile(
        r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:\\.|[^"\\])*"|NIL)\s+(?P<name>.+)$',
        re.IGNORECASE,
    )
    m = pattern.match(line)
    if not m:
        return None

    flags = m.group("flags").strip()
    delim_raw = m.group("delim").strip()
    delim = "/" if delim_raw.upper() == "NIL" else delim_raw.strip('"')

    name_raw = m.group("name").strip()
    if name_raw.startswith('"') and name_raw.endswith('"') and len(name_raw) >= 2:
        name_raw = name_raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")

    return flags, delim, name_raw


def compress_uid_ranges(uids: Sequence[int]) -> str:
    """Compress sorted positive integer UIDs into compact IMAP sequence sets (e.g. '1:5,10,12:14')."""
    clean = sorted({int(u) for u in uids if int(u) > 0})
    if not clean:
        return ""
    parts: list[str] = []
    start = prev = clean[0]
    for u in clean[1:]:
        if u == prev + 1:
            prev = u
        else:
            parts.append(str(start) if start == prev else f"{start}:{prev}")
            start = prev = u
    parts.append(str(start) if start == prev else f"{start}:{prev}")
    return ",".join(parts)


class IMAPClient:
    """Client for synchronizing folders, messages, and flags with an IMAP4 server."""

    def __init__(self, account: AccountConfig, timeout: float = 20.0) -> None:
        self.account = account
        self.timeout = timeout
        self._conn: imaplib.IMAP4 | None = None
        self.last_newly_arrived: list[EmailMessage] = []
        self.last_flags_updated: int = 0
        self.last_connection_error: bool = False
        self._selected_mailbox: tuple[str, bool] | None = None
        self._selected_info: dict[str, int] = {"exists": -1, "uidnext": 0, "highestmodseq": 0}
        self._folder_sync_cache: dict[str, tuple[int, int, int]] = {}

    def __enter__(self) -> IMAPClient:
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        self.disconnect()

    def connect(self) -> None:
        """Connect and authenticate to the configured IMAP server."""
        if self._conn is not None:
            return
        self.last_connection_error = False
        self._selected_mailbox = None
        self._selected_info = {"exists": -1, "uidnext": 0, "highestmodseq": 0}
        if not self.account.imap_host.strip():
            raise ValueError("IMAP host is required.")
        if not self.account.imap_username.strip() or not self.account.imap_password:
            raise ValueError("IMAP username and password are required.")

        ctx = ssl.create_default_context()
        if self.account.imap_security == SecurityType.SSL_TLS:
            self._conn = imaplib.IMAP4_SSL(
                host=self.account.imap_host,
                port=self.account.imap_port,
                ssl_context=ctx,
                timeout=self.timeout,
            )
        else:
            self._conn = imaplib.IMAP4(
                host=self.account.imap_host,
                port=self.account.imap_port,
                timeout=self.timeout,
            )
            if self.account.imap_security == SecurityType.STARTTLS:
                self._conn.starttls(ssl_context=ctx)

        self._conn.login(self.account.imap_username, self.account.imap_password)

    def verify_credentials(self) -> tuple[bool, str]:
        """Validate IMAP server reachability, TLS handshake, and user credentials."""
        try:
            self.connect()
            self.disconnect()
            return True, f"IMAP login verified ({self.account.imap_host}:{self.account.imap_port})"
        except imaplib.IMAP4.error as exc:
            self.disconnect()
            return False, f"IMAP authentication failed ({self.account.imap_host}:{self.account.imap_port}): {exc}"
        except Exception as exc:
            self.disconnect()
            return False, f"IMAP connection failed ({self.account.imap_host}:{self.account.imap_port}): {exc}"

    def disconnect(self) -> None:
        """Gracefully close and logout from the IMAP connection."""
        self._selected_mailbox = None
        self._selected_info = {"exists": -1, "uidnext": 0, "highestmodseq": 0}
        if self._conn is not None:
            try:
                self._conn.logout()
            except Exception:
                pass
            self._conn = None

    def has_capability(self, capability: str) -> bool:
        """Check if connected server advertises a capability (e.g. 'IDLE', 'MULTISEARCH')."""
        if self._conn is None:
            return False
        caps = getattr(self._conn, "capabilities", ())
        if not caps:
            try:
                status, res = self._conn.capability()
                if status == "OK" and res:
                    raw_str = res[0].decode("ascii", errors="replace") if isinstance(res[0], bytes) else str(res[0])
                    caps = tuple(raw_str.split())
            except Exception:
                caps = ()
        return any(str(c).upper() == capability.upper() for c in caps)

    def idle_listen(self, folder: str = "INBOX", timeout: float = 30.0) -> tuple[bool, str, int]:
        """Listen for real-time IMAP PUSH notifications (RFC 2177 IDLE) on a mailbox.

        Parameters:
            folder: Mailbox to select and monitor (default 'INBOX').
            timeout: Maximum seconds to wait for server untagged responses.

        Returns:
            Tuple of (has_event, event_type, count):
                - (True, "exists", count) when new messages arrive.
                - (True, "expunge", count) when messages are expunged.
                - (False, "timeout", 0) when timeout expires without new events.
                - (False, "not_supported", 0) if server lacks IDLE capability.
        """
        if self._conn is None:
            raise RuntimeError("IMAPClient is not connected")
        if not self.has_capability("IDLE"):
            return False, "not_supported", 0

        if not self._select_mailbox(folder, readonly=True):
            return False, "select_failed", 0

        # 1. Python 3.12+ standard imaplib.IMAP4.idle() context manager
        if hasattr(self._conn, "idle"):
            try:
                with self._conn.idle(duration=timeout) as idler:
                    for typ, data in idler:
                        typ_str = typ.decode("ascii", errors="replace") if isinstance(typ, bytes) else str(typ)
                        typ_upper = typ_str.upper()
                        if typ_upper in ("EXISTS", "RECENT"):
                            count = 1
                            if data and data[0]:
                                try:
                                    raw_cnt = data[0].decode("ascii", errors="replace") if isinstance(data[0], bytes) else str(data[0])
                                    count = int(raw_cnt)
                                except Exception:
                                    count = 1
                            return True, "exists", count
                        elif typ_upper == "EXPUNGE":
                            return True, "expunge", 1
                return False, "timeout", 0
            except Exception as exc:
                logger.debug("IDLE context error: %s", exc)
                return False, f"error: {exc}", 0

        # 2. Raw socket RFC 2177 IDLE fallback
        try:
            import select
            tag = self._conn._command("IDLE")
            while resp := self._conn._get_response():
                if self._conn.tagged_commands.get(tag):
                    return False, "idle_denied", 0

            sock = getattr(self._conn, "sock", None)
            if sock is None:
                self._conn.send(b"DONE\r\n")
                self._conn._command_complete("IDLE", tag)
                return False, "no_socket", 0

            r, _, _ = select.select([sock], [], [], timeout)
            event_found = False
            event_type = "timeout"
            if r:
                line = self._conn._get_line()
                line_str = line.decode("ascii", errors="replace") if isinstance(line, bytes) else str(line)
                if "EXISTS" in line_str.upper() or "RECENT" in line_str.upper():
                    event_found = True
                    event_type = "exists"
                elif "EXPUNGE" in line_str.upper():
                    event_found = True
                    event_type = "expunge"

            try:
                self._conn.send(b"DONE\r\n")
                self._conn._command_complete("IDLE", tag)
            except Exception:
                pass

            return event_found, event_type, 1 if event_found else 0
        except Exception as exc:
            logger.debug("Raw IDLE fallback error: %s", exc)
            return False, f"error: {exc}", 0

    def _record_select_metadata(self, data: Sequence[Any] | None) -> None:
        """Extract EXISTS, UIDNEXT, and HIGHESTMODSEQ from the last SELECT/EXAMINE response."""
        exists = -1
        uidnext = 0
        highestmodseq = 0
        if data:
            first = data[0]
            if isinstance(first, (bytes, bytearray)):
                txt = first.decode("ascii", errors="ignore").strip()
                if txt.isdigit():
                    exists = int(txt)
            elif isinstance(first, str) and first.strip().isdigit():
                exists = int(first.strip())

        ur = getattr(self._conn, "untagged_responses", None)
        if isinstance(ur, dict):
            un_list = ur.get("UIDNEXT")
            if isinstance(un_list, list) and un_list:
                raw_un = un_list[-1]
                s_un = raw_un.decode("ascii", errors="ignore") if isinstance(raw_un, (bytes, bytearray)) else str(raw_un)
                if s_un.strip().isdigit():
                    uidnext = int(s_un.strip())

            hm_list = ur.get("HIGHESTMODSEQ")
            if isinstance(hm_list, list) and hm_list:
                raw_hm = hm_list[-1]
                s_hm = raw_hm.decode("ascii", errors="ignore") if isinstance(raw_hm, (bytes, bytearray)) else str(raw_hm)
                if s_hm.strip().isdigit():
                    highestmodseq = int(s_hm.strip())

            if not uidnext or not highestmodseq:
                for ok_item in ur.get("OK", []) or []:
                    ok_s = ok_item.decode("ascii", errors="ignore") if isinstance(ok_item, (bytes, bytearray)) else str(ok_item)
                    if not uidnext:
                        m_un = re.search(r"\[UIDNEXT\s+(\d+)\]", ok_s, re.IGNORECASE)
                        if m_un:
                            uidnext = int(m_un.group(1))
                    if not highestmodseq:
                        m_hm = re.search(r"\[HIGHESTMODSEQ\s+(\d+)\]", ok_s, re.IGNORECASE)
                        if m_hm:
                            highestmodseq = int(m_hm.group(1))

        self._selected_info = {
            "exists": exists,
            "uidnext": uidnext,
            "highestmodseq": highestmodseq,
        }

    def _select_mailbox(self, folder: str, readonly: bool = True, force: bool = False) -> bool:
        """Select an IMAP mailbox, handling both quoted and unquoted mailbox names across server types."""
        if self._conn is None:
            return False
        if not force and self._selected_mailbox == (folder, readonly):
            return True
        candidates: list[str] = []
        clean = folder.strip()
        if " " in clean or "\t" in clean or "(" in clean or ")" in clean:
            if not (clean.startswith('"') and clean.endswith('"')):
                candidates.append(f'"{clean}"')
            candidates.append(clean)
        else:
            candidates.append(clean)
            if not (clean.startswith('"') and clean.endswith('"')):
                candidates.append(f'"{clean}"')

        for candidate in candidates:
            try:
                status, data = self._conn.select(candidate, readonly=readonly)
                if status == "OK":
                    self._selected_mailbox = (folder, readonly)
                    self._record_select_metadata(data)
                    return True
            except UnicodeEncodeError:
                try:
                    status, data = self._conn.select(candidate.encode("utf-8"), readonly=readonly)  # type: ignore[arg-type]
                    if status == "OK":
                        self._selected_mailbox = (folder, readonly)
                        self._record_select_metadata(data)
                        return True
                except Exception:
                    continue
            except Exception:
                continue
        self._selected_mailbox = None
        return False

    def list_remote_folders(self) -> list[Folder]:
        """Discover all remote IMAP folders on the server."""
        if self._conn is None:
            raise RuntimeError("IMAPClient is not connected")

        data: list[Any] = []
        try:
            status, res = self._conn.list()
            if status == "OK" and res:
                data.extend(res)
        except Exception:
            pass

        # If standard list returned nothing, fallback to explicit directory/pattern queries
        if not data:
            for pattern in ('"" "*"', '"" "%"', '"*"', '"%"'):
                try:
                    status, res = self._conn.list('""', pattern.strip('"'))
                    if status == "OK" and res:
                        data.extend(res)
                        break
                except Exception:
                    continue

        # Also query subscribed folders (lsub) to detect which mailboxes are subscribed on server
        subscribed_names: set[str] = set()
        has_lsub_data = False
        try:
            l_status, l_res = self._conn.lsub()
            if l_status == "OK" and l_res:
                has_lsub_data = True
                data.extend(l_res)
                for item in l_res:
                    parsed_lsub = parse_imap_list_response(item)
                    if parsed_lsub:
                        _, _, raw_lsub_name = parsed_lsub
                        l_clean = "INBOX" if raw_lsub_name.upper() == "INBOX" else raw_lsub_name
                        subscribed_names.add(l_clean)
        except Exception:
            pass

        folders: list[Folder] = []
        seen_names: set[str] = set()

        for item in data:
            parsed = parse_imap_list_response(item)
            if not parsed:
                continue
            flags_raw, delim, raw_name = parsed
            flags_lower = flags_raw.lower()

            is_noselect = "\\noselect" in flags_lower or "\\nonexistent" in flags_lower

            # Normalize INBOX capitalization
            name = "INBOX" if raw_name.upper() == "INBOX" else raw_name
            if name in seen_names:
                continue
            seen_names.add(name)

            parts = split_folder_hierarchy(name, delimiter=delim)
            if len(parts) == 1 and parts[0].upper() == "INBOX":
                display = "Inbox"
            else:
                display = parts[-1] if parts else name

            ftype = classify_folder_type(parts, flags_lower)
            is_std = ftype in (
                FolderType.INBOX,
                FolderType.SENT,
                FolderType.DRAFTS,
                FolderType.TRASH,
                FolderType.SPAM,
                FolderType.ARCHIVE,
            )
            if has_lsub_data and subscribed_names:
                is_sub = (name in subscribed_names) or is_std
            else:
                is_sub = True

            folders.append(
                Folder(
                    id=f"{self.account.id}:{name}",
                    account_id=self.account.id,
                    name=name,
                    display_name=display or name,
                    folder_type=ftype,
                    selectable=not is_noselect,
                    subscribed=is_sub,
                )
            )
        return folders

    def discover_folders(self) -> list[Folder]:
        """Discover all remote IMAP folders on the server (alias for list_remote_folders)."""
        return self.list_remote_folders()

    def fetch_recent_messages(
        self,
        folder: str = "INBOX",
        limit: int = 50,
        before_uid: int | None = None,
        skip_uids: set[int] | None = None,
    ) -> list[EmailMessage]:
        """Fetch and parse messages from an IMAP mailbox folder, optionally older than before_uid."""
        if self._conn is None:
            raise RuntimeError("IMAPClient is not connected")
        if not self._select_mailbox(folder, readonly=True):
            return []

        exists = self._selected_info.get("exists", -1)
        if exists == 0:
            return []

        recent_uids: list[int] = []

        # Fast-path: use sequence number range max(1, exists - limit + 1):exists instead of UID SEARCH ALL
        if before_uid is None and exists > 0 and hasattr(self._conn, "fetch"):
            seq_start = max(1, exists - limit + 1)
            seq_range = f"{seq_start}:{exists}"
            try:
                f_status, f_data = self._conn.fetch(seq_range, "(UID)")
                if f_status == "OK" and f_data:
                    seq_uids: list[int] = []
                    for item in f_data:
                        raw_meta = item[0] if isinstance(item, tuple) and item else item
                        if isinstance(raw_meta, (bytes, bytearray)):
                            line = _decode_imap_wire_bytes(bytes(raw_meta))
                        elif isinstance(raw_meta, str):
                            line = raw_meta
                        else:
                            continue
                        uid_m = re.search(r"UID\s+(\d+)", line, re.IGNORECASE)
                        if uid_m:
                            seq_uids.append(int(uid_m.group(1)))
                    if seq_uids:
                        recent_uids = list(reversed(sorted(set(seq_uids))))
            except Exception:
                recent_uids = []

        if not recent_uids:
            search_query = (
                f"UID 1:{before_uid - 1}"
                if (before_uid is not None and before_uid > 1)
                else "ALL"
            )
            status, search_data = self._conn.uid("SEARCH", search_query)
            if status != "OK" or not search_data:
                status, search_data = self._conn.uid("SEARCH", None, search_query)
            if status != "OK" or not search_data or not search_data[0]:
                return []

            raw_uids = search_data[0]
            if isinstance(raw_uids, bytes):
                uid_tokens = raw_uids.split()
            else:
                uid_tokens = str(raw_uids).encode("ascii", errors="ignore").split()

            uids = [int(u) for u in uid_tokens if u.isdigit()]
            if not uids:
                return []

            if before_uid is not None:
                candidate_uids = [u for u in uids if u < before_uid]
            else:
                candidate_uids = uids

            if not candidate_uids:
                return []

            recent_uids = list(reversed(candidate_uids[-limit:]))

        if skip_uids:
            recent_uids = [u for u in recent_uids if u not in skip_uids]
        if not recent_uids:
            return []

        messages: list[EmailMessage] = []

        # Fetch in batches of 25 UIDs using compressed UID ranges to cut round-trips
        batch_size = 25
        for i in range(0, len(recent_uids), batch_size):
            batch = recent_uids[i : i + batch_size]
            uid_set = compress_uid_ranges(batch)
            try:
                f_status, f_data = self._conn.uid("FETCH", uid_set, "(UID FLAGS BODY.PEEK[])")
            except Exception:
                f_status, f_data = "ERR", []

            if f_status != "OK" or not f_data:
                # Fallback to individual UID fetch if batch fetch was rejected
                for single_uid in batch:
                    try:
                        s_status, s_data = self._conn.uid(
                            "FETCH", str(single_uid), "(UID FLAGS BODY.PEEK[])"
                        )
                        if s_status == "OK" and s_data:
                            self._extract_messages_from_fetch(
                                s_data, folder=folder, fallback_uid=single_uid, out=messages
                            )
                    except Exception:
                        continue
            else:
                self._extract_messages_from_fetch(
                    f_data, folder=folder, fallback_uid=batch[0], out=messages
                )

        return messages

    def fetch_flags_for_uids(
        self, folder: str, uids: Sequence[int]
    ) -> list[tuple[int, bool, bool, bool]]:
        """Fetch lightweight (UID, is_read, is_starred, is_answered) states without downloading bodies."""
        if self._conn is None or not uids:
            return []
        if not self._select_mailbox(folder, readonly=True):
            return []

        clean_uids = sorted({int(u) for u in uids if int(u) > 0})
        if not clean_uids:
            return []

        parsed_flags: list[tuple[int, bool, bool, bool]] = []
        batch_size = 500
        for i in range(0, len(clean_uids), batch_size):
            batch = clean_uids[i : i + batch_size]
            uid_set = compress_uid_ranges(batch)
            try:
                f_status, f_data = self._conn.uid("FETCH", uid_set, "(UID FLAGS)")
            except Exception:
                continue
            if f_status != "OK" or not f_data:
                continue
            for item in f_data:
                raw_meta = item[0] if isinstance(item, tuple) and item else item
                if isinstance(raw_meta, (bytes, bytearray)):
                    line = _decode_imap_wire_bytes(bytes(raw_meta))
                elif isinstance(raw_meta, str):
                    line = raw_meta
                else:
                    continue
                uid_m = re.search(r"UID\s+(\d+)", line, re.IGNORECASE)
                flag_m = re.search(r"FLAGS\s*\(([^)]*)\)", line, re.IGNORECASE)
                if not uid_m or not flag_m:
                    continue
                uid_val = int(uid_m.group(1))
                tokens = {tok.strip().upper() for tok in flag_m.group(1).split() if tok.strip()}
                parsed_flags.append(
                    (
                        uid_val,
                        r"\SEEN" in tokens,
                        r"\FLAGGED" in tokens,
                        r"\ANSWERED" in tokens,
                    )
                )
        return parsed_flags

    def _extract_messages_from_fetch(
        self,
        fetch_data: Sequence[Any],
        folder: str,
        fallback_uid: int,
        out: list[EmailMessage],
    ) -> None:
        """Extract and parse RFC 5322 messages from an imaplib FETCH response list."""
        for part in fetch_data:
            if not (isinstance(part, tuple) and len(part) >= 2):
                continue
            meta_bytes, raw_msg_bytes = part[0], part[1]
            if not isinstance(raw_msg_bytes, (bytes, bytearray)) or not raw_msg_bytes:
                continue
            meta_line = (
                meta_bytes.decode("utf-8", errors="replace")
                if isinstance(meta_bytes, (bytes, bytearray))
                else str(meta_bytes)
            )
            uid_match = re.search(r"UID\s+(\d+)", meta_line, re.IGNORECASE)
            msg_uid = int(uid_match.group(1)) if uid_match else fallback_uid

            flag_match = re.search(r"FLAGS\s*\(([^)]*)\)", meta_line, re.IGNORECASE)
            flags = flag_match.group(1).split() if flag_match else []

            try:
                parsed = parse_rfc5322_bytes(
                    raw_bytes=bytes(raw_msg_bytes),
                    account_id=self.account.id,
                    folder=folder,
                    uid=msg_uid,
                    imap_flags=flags,
                )
                out.append(parsed)
            except Exception:
                continue

    def set_flag(self, folder: str, uid: int, flag: str, enable: bool = True) -> bool:
        """Add or remove an IMAP flag (e.g. \\Seen, \\Flagged, \\Deleted) by message UID."""
        if uid <= 0:
            return False
        if self._conn is None:
            try:
                self.connect()
            except Exception as exc:
                logger.error("Failed to connect to IMAP server to set flag %s: %s", flag, exc)
                return False
        if not self._select_mailbox(folder, readonly=False):
            logger.warning("Failed to select mailbox '%s' to set flag %s for UID %s", folder, flag, uid)
            return False
        cmd = "+FLAGS" if enable else "-FLAGS"
        try:
            res_status, _ = self._conn.uid("STORE", str(uid), cmd, f"({flag})")
            if res_status != "OK":
                logger.warning("IMAP STORE command returned %s for UID %s flag %s", res_status, uid, flag)
            return res_status == "OK"
        except Exception as exc:
            logger.error("Error setting flag %s on UID %s in '%s': %s", flag, uid, folder, exc)
            return False

    def subscribe_folder(self, folder: str) -> bool:
        """Issue IMAP SUBSCRIBE command for the specified mailbox folder."""
        if self._conn is None:
            try:
                self.connect()
            except Exception as exc:
                logger.error("Failed to connect to IMAP to subscribe folder %s: %s", folder, exc)
                return False
        clean = folder.strip()
        quoted = clean if (clean.startswith('"') and clean.endswith('"')) else f'"{clean}"'
        try:
            status, _ = self._conn.subscribe(quoted)
            return status == "OK"
        except Exception as exc:
            logger.warning("Failed to subscribe to IMAP folder %s: %s", folder, exc)
            return False

    def unsubscribe_folder(self, folder: str) -> bool:
        """Issue IMAP UNSUBSCRIBE command for the specified mailbox folder."""
        if self._conn is None:
            try:
                self.connect()
            except Exception as exc:
                logger.error("Failed to connect to IMAP to unsubscribe folder %s: %s", folder, exc)
                return False
        clean = folder.strip()
        quoted = clean if (clean.startswith('"') and clean.endswith('"')) else f'"{clean}"'
        try:
            status, _ = self._conn.unsubscribe(quoted)
            return status == "OK"
        except Exception as exc:
            logger.warning("Failed to unsubscribe from IMAP folder %s: %s", folder, exc)
            return False

    def move_message(self, source_folder: str, uid: int, target_folder: str) -> bool:
        """Move an email UID from source_folder to target_folder using IMAP MOVE (RFC 6851) or COPY+DELETE."""
        if self._conn is None:
            try:
                self.connect()
            except Exception as exc:
                logger.error("Failed to connect to IMAP to move message UID %s: %s", uid, exc)
                return False
        if not self._select_mailbox(source_folder, readonly=False):
            logger.warning("Failed to select source mailbox '%s' to move UID %s", source_folder, uid)
            return False
        clean_target = target_folder.strip()
        quoted_target = clean_target if (clean_target.startswith('"') and clean_target.endswith('"')) else f'"{clean_target}"'
        try:
            # Check RFC 6851 MOVE capability
            if self.has_capability("MOVE"):
                res_status, _ = self._conn.uid("MOVE", str(uid), quoted_target)
                if res_status == "OK":
                    return True
            # Fallback: COPY then mark \Deleted and EXPUNGE
            res_status, _ = self._conn.uid("COPY", str(uid), quoted_target)
            if res_status == "OK":
                self._conn.uid("STORE", str(uid), "+FLAGS", r"(\Deleted)")
                self._conn.expunge()
                return True
            return False
        except Exception as exc:
            logger.error("Error moving UID %s from '%s' to '%s': %s", uid, source_folder, target_folder, exc)
            return False

    def delete_message(self, folder: str, uid: int) -> bool:
        """Mark an email UID as \\Deleted and EXPUNGE from folder."""
        if self._conn is None:
            try:
                self.connect()
            except Exception as exc:
                logger.error("Failed to connect to IMAP to delete message UID %s: %s", uid, exc)
                return False
        if not self._select_mailbox(folder, readonly=False):
            logger.warning("Failed to select mailbox '%s' to delete UID %s", folder, uid)
            return False
        try:
            res_status, _ = self._conn.uid("STORE", str(uid), "+FLAGS", r"(\Deleted)")
            if res_status == "OK":
                self._conn.expunge()
                return True
            return False
        except Exception as exc:
            logger.error("Error deleting UID %s from '%s': %s", uid, folder, exc)
            return False

    def sync_to_store(
        self,
        store: LocalStore,
        folders: Sequence[str] | None = None,
        limit_per_folder: int = 50,
        remote_folders: Sequence[Folder] | None = None,
    ) -> int:
        """Discover remote IMAP folders and synchronize recent messages into LocalStore."""
        if remote_folders is None:
            try:
                discovered = self.list_remote_folders()
            except Exception:
                discovered = []
        else:
            discovered = list(remote_folders)

        if discovered:
            store.sync_remote_folders(self.account.id, discovered)
            store.refresh_folder_counts()

        if folders is not None:
            target_folders = list(folders)
        elif discovered:
            # Sync selectable mailboxes with INBOX prioritized
            selectable_folders = [f for f in discovered if f.selectable]
            inbox_first = sorted(
                selectable_folders,
                key=lambda f: (
                    0 if f.name.upper() == "INBOX" else 1,
                    len(f.path_parts),
                    f.name.lower(),
                ),
            )
            target_folders = [f.name for f in inbox_first]
        else:
            target_folders = ["INBOX", "Sent", "Drafts", "Archive", "Trash"]

        count = 0
        for folder_name in target_folders:
            try:
                count += self.sync_single_folder(
                    store=store,
                    folder_name=folder_name,
                    limit=limit_per_folder,
                )
            except Exception:
                continue

        store.refresh_folder_counts()
        return count

    def sync_single_folder(
        self,
        store: LocalStore,
        folder_name: str,
        limit: int = 50,
    ) -> int:
        """Fetch new messages and sync server flags for previously cached UIDs into LocalStore."""
        count = 0
        self.last_newly_arrived = []
        self.last_flags_updated = 0
        self.last_connection_error = False
        try:
            exists = -1
            uidnext = 0
            highestmodseq = 0
            local_uid_flags: dict[int, tuple[str, bool, bool, bool]] = {}

            if self._conn is not None:
                if not self._select_mailbox(folder_name, readonly=True, force=True):
                    return 0
                exists = self._selected_info.get("exists", -1)
                uidnext = self._selected_info.get("uidnext", 0)
                highestmodseq = self._selected_info.get("highestmodseq", 0)

                if exists == 0:
                    return 0
                if highestmodseq > 0 and self._folder_sync_cache.get(folder_name) == (exists, uidnext, highestmodseq):
                    return 0

                if hasattr(store, "get_folder_uid_flags"):
                    local_uid_flags = store.get_folder_uid_flags(self.account.id, folder_name)
                    if local_uid_flags:
                        remote_flags = self.fetch_flags_for_uids(
                            folder_name, list(local_uid_flags.keys())
                        )
                        if remote_flags and hasattr(store, "sync_uid_flags"):
                            self.last_flags_updated = store.sync_uid_flags(
                                self.account.id, folder_name, remote_flags
                            )

                max_local_uid = max(local_uid_flags.keys()) if local_uid_flags else 0
                skip_body_fetch = bool(
                    local_uid_flags
                    and uidnext > 0
                    and max_local_uid >= (uidnext - 1)
                    and (exists < 0 or len(local_uid_flags) >= min(exists, limit))
                )
                if skip_body_fetch:
                    fetched = []
                elif local_uid_flags:
                    fetched = self.fetch_recent_messages(
                        folder=folder_name,
                        limit=limit,
                        skip_uids=set(local_uid_flags.keys()),
                    )
                else:
                    fetched = self.fetch_recent_messages(folder=folder_name, limit=limit)
            else:
                fetched = self.fetch_recent_messages(folder=folder_name, limit=limit)

            if fetched:
                if hasattr(store, "save_messages_with_new"):
                    _, new_msgs = store.save_messages_with_new(fetched)
                else:
                    store.save_messages(fetched)
                    new_msgs = fetched
                self.last_newly_arrived = filter_notifiable_messages(
                    new_msgs,
                    folder_name=folder_name,
                    account_email=self.account.email,
                )
                count = len(new_msgs)

            if count > 0 or self.last_flags_updated > 0:
                store.refresh_folder_counts(self.account.id, folder_name)
            if highestmodseq > 0 and self._conn is not None:
                self._folder_sync_cache[folder_name] = (exists, uidnext, highestmodseq)
        except (imaplib.IMAP4.abort, OSError, EOFError):
            self.last_connection_error = True
            self._selected_mailbox = None
            self.last_newly_arrived = []
            self.last_flags_updated = 0
        except Exception:
            self.last_newly_arrived = []
            self.last_flags_updated = 0
        return count

    def search_uids_remote(
        self,
        criteria: str | Sequence[str],
        folders: Sequence[str] | None = None,
        limit: int = 50,
    ) -> dict[str, list[int]]:
        """Search remote IMAP server for matching message UIDs by folder.

        Uses RFC 7377 MULTISEARCH when advertised by the server to search multiple
        mailboxes in a single round-trip.
        Falls back to per-mailbox UID SEARCH when MULTISEARCH is not available.

        Returns {folder_name: [uid, ...]}.
        """
        if self._conn is None:
            raise RuntimeError("IMAPClient is not connected")

        if isinstance(criteria, str):
            criteria_tokens = build_imap_search_criteria(criteria)
        else:
            criteria_tokens = list(criteria) if criteria else ["ALL"]

        target_folders = list(folders) if folders else []
        if not target_folders:
            try:
                discovered = self.list_remote_folders()
            except Exception:
                discovered = []
            if discovered:
                target_folders = [f.name for f in discovered if f.selectable]
            else:
                target_folders = ["INBOX"]

        if "INBOX" in target_folders and target_folders[0] != "INBOX":
            target_folders.remove("INBOX")
            target_folders.insert(0, "INBOX")

        results: dict[str, list[int]] = {}

        # 1. Try RFC 7377 MULTISEARCH if advertised by the server
        if self.has_capability("MULTISEARCH") and len(target_folders) > 1:
            try:
                mailbox_spec = " ".join(f'"{f}"' for f in target_folders)
                search_args = [f"IN (mailboxes {mailbox_spec})"] + criteria_tokens
                status, dat = self._conn._simple_command("UID", "SEARCH", *search_args)
                if status == "OK":
                    raw_lines: list[str | bytes] = list(dat) if dat else []
                    untagged_esearch = getattr(self._conn, "untagged_responses", {}).pop("ESEARCH", [])
                    raw_lines.extend(untagged_esearch)
                    parsed_multi = parse_multisearch_response(raw_lines)
                    if parsed_multi:
                        total = 0
                        for f, uids in parsed_multi.items():
                            slice_len = max(0, limit - total)
                            if slice_len <= 0:
                                break
                            trimmed = uids[:slice_len]
                            results[f] = trimmed
                            total += len(trimmed)
                        return results
            except Exception:
                pass

        # 2. Per-folder UID SEARCH fallback
        total_found = 0
        for f_name in target_folders:
            if total_found >= limit:
                break
            if not self._select_mailbox(f_name, readonly=True):
                continue

            try:
                cmd_args = ["CHARSET", "UTF-8"] + criteria_tokens
                status, search_data = self._conn.uid("SEARCH", *cmd_args)
                if status != "OK" or not search_data or not search_data[0]:
                    status, search_data = self._conn.uid("SEARCH", *criteria_tokens)

                if status == "OK" and search_data and search_data[0]:
                    raw_uids = search_data[0]
                    if isinstance(raw_uids, bytes):
                        uid_tokens = raw_uids.split()
                    else:
                        uid_tokens = str(raw_uids).encode("ascii", errors="ignore").split()
                    uids = [int(u) for u in uid_tokens if u.isdigit()]
                    if uids:
                        needed = limit - total_found
                        recent_uids = list(reversed(uids[-needed:]))
                        results[f_name] = recent_uids
                        total_found += len(recent_uids)
            except Exception:
                continue

        return results

    def search_remote_messages(
        self,
        query: Any,
        folders: Sequence[str] | None = None,
        limit: int = 50,
        store: LocalStore | None = None,
    ) -> list[EmailMessage]:
        """Search remote IMAP server and fetch matched EmailMessages.

        Optionally caches fetched messages into store.
        """
        if self._conn is None:
            raise RuntimeError("IMAPClient is not connected")

        criteria = build_imap_search_criteria(query)
        matched_dict = self.search_uids_remote(criteria, folders=folders, limit=limit)
        if not matched_dict:
            return []

        messages: list[EmailMessage] = []
        for f_name, uids in matched_dict.items():
            if not uids:
                continue
            if not self._select_mailbox(f_name, readonly=True):
                continue

            batch_size = 10
            for i in range(0, len(uids), batch_size):
                chunk = uids[i : i + batch_size]
                uid_str = ",".join(str(u) for u in chunk)
                try:
                    fetch_res = self._conn.uid("FETCH", uid_str, "(BODY.PEEK[] FLAGS RFC822.SIZE UID)")
                    if fetch_res[0] != "OK" or not fetch_res[1]:
                        continue
                    self._extract_messages_from_fetch(
                        fetch_res[1], folder=f_name, fallback_uid=chunk[0], out=messages
                    )
                except Exception as exc:
                    logger.debug("Error fetching search messages for %s UIDs %s: %s", f_name, uid_str, exc)
                    continue

        if store is not None and messages:
            store.save_messages(messages)

        return messages


def parse_multisearch_response(lines: list[str | bytes]) -> dict[str, list[int]]:
    """Parse untagged ESEARCH lines returned by RFC 7377 MULTISEARCH into {folder: [uids]}."""
    results: dict[str, list[int]] = {}
    for line in lines:
        s = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
        m_box = re.search(r'MAILBOX\s+(?:"([^"]+)"|(\S+))', s, re.IGNORECASE)
        if not m_box:
            continue
        mailbox = m_box.group(1) or m_box.group(2)
        uid_part = re.search(r'UID\s+([^)\r\n]+)', s, re.IGNORECASE)
        if not uid_part:
            continue
        uids: list[int] = []
        for token in uid_part.group(1).split():
            token = token.strip().rstrip(")]")
            if token.isdigit():
                uids.append(int(token))
            elif ":" in token:
                start_s, end_s = token.split(":", 1)
                if start_s.isdigit() and end_s.isdigit():
                    start_i, end_i = int(start_s), int(end_s)
                    step = 1 if start_i <= end_i else -1
                    uids.extend(range(start_i, end_i + step, step))
        if uids:
            results.setdefault(mailbox, []).extend(uids)
    return results


def build_imap_search_criteria(raw_query: Any) -> list[str]:
    """Convert a query string or SearchQuery into IMAP4rev1 search criteria tokens."""
    from espressomail.search.fuzzy import SearchQuery, parse_search_query

    sq = parse_search_query(raw_query) if isinstance(raw_query, str) else raw_query
    tokens: list[str] = []
    if getattr(sq, "from_filter", ""):
        tokens.extend(["FROM", sq.from_filter])
    if getattr(sq, "to_filter", ""):
        tokens.extend(["TO", sq.to_filter])
    if getattr(sq, "subject_filter", ""):
        tokens.extend(["SUBJECT", sq.subject_filter])
    if getattr(sq, "body_filter", ""):
        tokens.extend(["BODY", sq.body_filter])
    if getattr(sq, "is_unread", None) is True:
        tokens.append("UNSEEN")
    elif getattr(sq, "is_unread", None) is False:
        tokens.append("SEEN")
    if getattr(sq, "is_starred", None) is True:
        tokens.append("FLAGGED")
    if getattr(sq, "terms", None):
        for term in sq.terms:
            tokens.extend(["TEXT", term])
    return tokens if tokens else ["ALL"]
