"""Main 3-pane Espresso TEA application model for EspressoMail."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

logger = logging.getLogger("espressomail.app")

from espresso import (
    Cmd,
    KeyMsg,
    Model,
    MouseAction,
    MouseButton,
    MouseMsg,
    Msg,
    WindowSizeMsg,
    batch,
    quit_app,
    tick,
)
from espresso.beans import (
    DOTS,
    CommandPalette,
    CommandPaletteCloseMsg,
    CommandPaletteSelectMsg,
    PaletteItem,
    Spinner,
    SpinnerTickMsg,
    StatusBar,
    StatusSection,
    ToastDismissMsg,
    ToastLevel,
    ToastManager,
    Tree,
    TreeNode,
    TreeNodeSelectMsg,
    Viewport,
)
from espresso.crema import (
    Align,
    Style,
    join_horizontal,
    join_vertical,
    place_overlay,
    string_width,
    truncate_ansi,
)

from espressomail import __version__
from espressomail.crypto.pgp import PGPManager
from espressomail.i18n import get_language, normalize_language, set_language, tr
from espressomail.keymaps import KeymapManager
from espressomail.models.entities import (
    AccountConfig,
    Contact,
    EmailMessage,
    EmailThread,
    Folder,
    FolderType,
    PGPStatus,
    classify_folder_type,
    format_folder_display,
    split_folder_hierarchy,
)
from espressomail.notifications import (
    filter_notifiable_messages,
    is_notifiable_folder,
    notify_new_messages,
    send_desktop_notification,
)
from espressomail.protocols.icalendar import (
    CalendarEvent,
    build_rsvp_mime_message,
    find_calendar_event,
)
from espressomail.protocols.imap_client import IMAPClient
from espressomail.protocols.markdown_renderer import markdown_to_html_email
from espressomail.protocols.sieve import ManageSieveClient
from espressomail.protocols.smtp_client import (
    SMTPClient,
    build_mime_message,
    validate_account_credentials,
)
from espressomail.protocols.threading import build_threads
from espressomail.storage.database import LocalStore, default_data_dir
from espressomail.themes.engine import Theme, ThemeEngine
from espressomail.ui.formatter import (
    extract_html_images,
    format_message_for_reading_pane,
    sanitize_terminal_text,
)
from espressomail.ui.image_renderer import (
    ImageRenderBackend,
    TerminalImageRenderer,
    _REMOTE_IMAGE_CACHE,
    _fetch_remote_image_bytes,
)
from espressomail.plugins.hooks import PluginActionMsg
from espressomail.plugins.manager import PluginManager
from espressomail.ui.menus import MenuActionMsg, MenuBar, build_menu_categories
from espressomail.ui.modals import (
    AccountSettingsModal,
    AddressBookModal,
    ComposeModal,
    ComposeSubmittedMsg,
    ComposeToContactMsg,
    ConfirmExitModal,
    DownloadAttachmentsModal,
    HelpModal,
    ModalClosedMsg,
    MoveFolderModal,
    MoveFolderSubmittedMsg,
    PGPModal,
    PreferencesModal,
    PreferencesSavedMsg,
    RSVPModal,
    RSVPSubmittedMsg,
    SearchModal,
    SearchRemoteMsg,
    SearchSelectMessageMsg,
    SieveModal,
    UpdateNoticeModal,
)
from espressomail.ui.onboarding import OnboardingCompleteMsg, OnboardingWizard
from espressomail.ui.splash import SplashDoneMsg, SplashScreen
from espressomail.updater import ReleaseInfo, check_github_release, is_newer_version


def _patch_espresso_parser() -> None:
    """Ensure espresso's parse_keys safely consumes APC, OSC, DCS, and PM terminal responses."""
    try:
        import espresso.core.keys as ek
        import espresso.core.program as ep
        from typing import Iterator

        orig_parse = ek.parse_keys

        def safe_parse_keys(raw: str) -> Iterator[KeyMsg]:
            if "\x1b" not in raw:
                yield from orig_parse(raw)
                return

            sanitized: list[str] = []
            i = 0
            n = len(raw)
            while i < n:
                char = raw[i]
                if char == "\x1b" and i + 1 < n and raw[i + 1] in ("_", "]", "P", "^"):
                    end = i + 2
                    while end < n:
                        if raw[end] == "\x07":
                            end += 1
                            break
                        if raw[end : end + 2] == "\x1b\\":
                            end += 2
                            break
                        end += 1
                    i = end
                    continue
                sanitized.append(char)
                i += 1

            clean_raw = "".join(sanitized)
            if clean_raw:
                yield from orig_parse(clean_raw)

        ek.parse_keys = safe_parse_keys
        ep.parse_keys = safe_parse_keys
    except Exception:
        pass


_patch_espresso_parser()


@dataclass(frozen=True)
class RemoteSearchDoneMsg(Msg):
    """Emitted when background remote IMAP search completes."""

    query: str
    found_count: int
    error: str = ""


@dataclass(frozen=True)
class UpdateCheckCompletedMsg(Msg):
    """Emitted when background GitHub release update check completes."""

    release: ReleaseInfo | None
    error: str = ""
    manual: bool = False


@dataclass(frozen=True)
class FolderTreeRow:
    """Represents a navigable row in Pane 1 (Account / Folder Tree)."""

    account_id: str  # "*" for Unified folders
    folder_name: str
    label: str
    icon: str
    unread_count: int = 0
    total_count: int = 0
    is_header: bool = False
    badge_color: str = ""
    depth: int = 0
    has_children: bool = False
    is_expanded: bool = True
    is_last_sibling: bool = False
    tree_key: str = ""
    selectable_mailbox: bool = True
    subscribed: bool = True


@dataclass
class _FolderTreeNode:
    """Internal hierarchy node used to construct collapsible folder trees per account."""

    segment: str
    path_parts: tuple[str, ...]
    folder: Folder | None = None
    children: dict[str, _FolderTreeNode] = field(default_factory=dict)


@dataclass(frozen=True)
class MessageListRow:
    """Represents a navigable row in Pane 2 (Message / Thread List)."""

    message: EmailMessage
    thread: EmailThread
    depth: int = 0
    is_thread_root: bool = True


@dataclass(frozen=True)
class SyncCompletedMsg(Msg):
    """Emitted when background IMAP synchronization completes."""

    synced_count: int
    summary: str


@dataclass(frozen=True)
class MessageImagesLoadedMsg(Msg):
    """Emitted when background remote image downloading completes for a message."""

    message_id: str
    loaded_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncProgressMsg(Msg):
    """Emitted during background IMAP synchronization progress."""

    account_id: str
    account_name: str
    action: str  # "discovered_folders", "synced_folder", "sync_done"
    folder_name: str = ""
    new_messages: int = 0
    newly_arrived_messages: tuple[EmailMessage, ...] | None = None
    flags_updated: int = 0
    total_synced: int = 0
    total_folders: int = 0
    step_index: int = 0
    total_steps: int = 0
    remaining_steps: tuple[tuple[str, str, str], ...] = ()
    errors: tuple[str, ...] = ()
    is_done: bool = False
    summary: str = ""


@dataclass(frozen=True)
class MoreMessagesFetchedMsg(Msg):
    """Emitted when fetching older messages from server completes."""

    account_id: str
    folder: str
    fetched_count: int
    message: str


@dataclass(frozen=True)
class FolderSyncedMsg(Msg):
    """Emitted when single folder synchronization completes."""

    account_id: str
    folder: str
    synced_count: int
    message: str


@dataclass(frozen=True)
class AutoSyncTickMsg(Msg):
    """Periodic auto-sync timer tick."""


@dataclass(frozen=True)
class ImapPushEventMsg(Msg):
    """Emitted when IMAP IDLE receives real-time server push events."""

    account_id: str
    account_name: str
    folder: str
    event_type: str  # "exists", "recent", "expunge", "timeout", "not_supported", "error"
    new_messages: int = 0
    newly_arrived_messages: tuple[EmailMessage, ...] | None = None


@dataclass(frozen=True)
class FlagSyncedMsg(Msg):
    r"""Emitted when an IMAP flag (e.g. \Flagged or \Seen) has been synced to the server."""

    account_id: str
    folder: str
    uid: int
    flag: str
    enabled: bool
    success: bool
    error: str = ""


def _fit_pane_lines(pane_str: str, target_h: int) -> str:
    """Ensure a rendered pane block has strictly target_h lines, neither overflowing nor underflowing."""
    lines = pane_str.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) > target_h:
        lines = lines[:target_h]
    elif len(lines) < target_h:
        w = max((string_width(l) for l in lines), default=0)
        lines = lines + [" " * w] * (target_h - len(lines))
    return "\n".join(lines)


class _TrackingToastManager(ToastManager):
    """ToastManager subclass that caps visible toasts and records auto-dismiss commands."""

    def __init__(self, cmd_sink: list[Cmd]) -> None:
        super().__init__()
        self._cmd_sink = cmd_sink

    def add(
        self,
        message: str,
        level: ToastLevel = ToastLevel.INFO,
        duration: float = 3.0,
    ) -> tuple[Any, Cmd]:
        clean = sanitize_terminal_text(message, multiline=False).strip()
        for prefix in ("✔ ", "⚠ ", "✖ ", "ℹ "):
            if clean.startswith(prefix):
                clean = clean[len(prefix):].strip()
                break
        if len(clean) > 68:
            clean = clean[:67] + "…"
        while len(self.toasts) >= 2:
            self.toasts.pop(0)
        item, dismiss_cmd = super().add(clean, level=level, duration=duration)
        self._cmd_sink.append(dismiss_cmd)
        return item, dismiss_cmd


class EspressoMailApp(Model):
    """Root TEA Model orchestrating the 3-pane layout, splash, onboarding, menus, and modals."""

    def __init__(
        self,
        store: LocalStore | None = None,
        show_splash: bool | None = None,
        initial_theme: str = "",
        download_dir: str | Path | None = None,
        credential_validator: Callable[[AccountConfig], tuple[bool, str]] | None = None,
    ) -> None:
        self.store = store if store is not None else LocalStore()
        self.credential_validator = credential_validator or validate_account_credentials

        saved_theme = initial_theme or self.store.get_setting("theme", "espresso")
        self.theme_engine = ThemeEngine(saved_theme)

        saved_img_mode = self.store.get_setting("image_backend", "auto")
        self.image_renderer = TerminalImageRenderer(saved_img_mode)

        self.icon_mode = self.store.get_setting("icon_mode", "emoji")
        self.language = set_language(self.store.get_setting("language", "en"))
        self.pgp = PGPManager()
        self._pending_toast_cmds: list[Cmd] = []
        self.toasts = _TrackingToastManager(self._pending_toast_cmds)
        self.plugin_manager = PluginManager(self.store)
        self.menu_bar = MenuBar(
            categories=build_menu_categories(self.plugin_manager),
            icon_mode=self.icon_mode,
        )
        self.keymap = KeymapManager.load_from_store(self.store)

        self.width = 120
        self.height = 34
        self.download_dir = (
            Path(download_dir).expanduser().resolve()
            if download_dir
            else (default_data_dir() / "downloads")
        )

        # Startup & Onboarding state
        self.show_splash_startup: bool = self.store.get_setting("show_splash_startup", "1") == "1"
        self.show_splash = self.show_splash_startup if show_splash is None else show_splash
        self.splash = SplashScreen(self.theme)
        self.show_onboarding = False
        self.onboarding_skipped = False
        self.onboarding = OnboardingWizard(
            self.theme,
            allow_cancel=True,
            credential_validator=self.credential_validator,
            store=self.store,
        )

        # Active 3-pane state
        self.focused_pane = "messages"  # "folders", "messages", "reader"
        self.threading_enabled = self.store.get_setting("threading", "1") == "1"
        self.show_raw_headers = False
        self.status_message = "Ready. Press ? for shortcuts, / to search, c to compose."

        self.folder_tree: Tree = Tree(nodes=[])
        self.folder_scroll = 0
        self.expanded_folders: set[str] = self._load_expanded_folders()
        self.active_account_id = "*"
        self.active_folder = "INBOX"
        self.unread_only_filter: bool = False

        self.message_rows: list[MessageListRow] = []
        self.message_cursor = 0
        self.message_scroll = 0
        self.selected_message_ids: set[str] = set()

        self.reader_viewport = Viewport(width=50, height=24)
        self._last_rendered_msg_key = ""
        self._accounts_cache: dict[str, AccountConfig] = {}

        # Splitter resize state
        saved_folder_w = self.store.get_setting("custom_folder_w", "")
        self.custom_folder_w: int | None = int(saved_folder_w) if saved_folder_w.isdigit() else None
        saved_list_w = self.store.get_setting("custom_list_w", "")
        self.custom_list_w: int | None = int(saved_list_w) if saved_list_w.isdigit() else None
        self.splitter_dragging: int = 0  # 0=none, 1=folder/list splitter, 2=list/reader splitter

        # Account collapsing and folder display preferences
        self.collapsed_accounts: set[str] = self._load_collapsed_accounts()
        self.folder_count_mode: str = self.store.get_setting("folder_count_mode", "unread_only")
        cur_batch = self.store.get_setting("fetch_batch_size", "50")
        self.fetch_batch_size: int = int(cur_batch) if cur_batch.isdigit() else 50
        self.desktop_notifications: bool = self.store.get_setting("desktop_notifications", "1") == "1"
        self.notification_sound: bool = self.store.get_setting("notification_sound", "0") == "1"
        cur_sync_int = self.store.get_setting("auto_sync_interval", "300")
        self.auto_sync_interval: int = int(cur_sync_int) if cur_sync_int.isdigit() else 300
        self.imap_push_enabled: bool = self.store.get_setting("imap_push_enabled", "1") == "1"
        self.external_editor: str = self.store.get_setting("external_editor", "auto")

        # Active modal overlay
        self.active_modal: Model | None = None

        # Background sync state
        self.is_syncing: bool = False
        self.sync_progress_text: str = ""
        self.sync_spinner = Spinner(
            frames=DOTS,
            fps=10.0,
            style=Style(),
            tag="sync_spinner",
        )
        self._sync_spinner_active: bool = False
        self._pending_bg_cmds: list[Cmd] = []
        self._sync_clients: dict[str, IMAPClient] = {}
        self._sync_clients_lock = threading.Lock()
        self._last_folder_sync: dict[tuple[str, str], float] = {}
        self.sync_queue: list[tuple[str, str, str]] = []
        self._sync_in_flight: tuple[str, str, str] | None = None
        self._sync_prioritized: set[tuple[str, str, str]] = set()
        self._sync_completed_steps: set[tuple[str, str, str]] = set()
        self._sync_queue_active: bool = False

        # Command Palette (Ctrl+P)
        self.command_palette = self._build_command_palette()

        # Update checker preferences and state
        self.check_updates_startup: bool = self.store.get_setting("check_updates_startup", "1") == "1"
        self.update_notice_mode: str = self.store.get_setting("update_notice_mode", "toast")
        self.pending_update_release: ReleaseInfo | None = None
        self.latest_checked_release: ReleaseInfo | None = None

        self.refresh_data()
        if not self.show_splash and not self.store.list_accounts():
            self.show_onboarding = True

    @property
    def folder_rows(self) -> list[FolderTreeRow]:
        visible = self.folder_tree._flatten_visible()
        rows: list[FolderTreeRow] = []
        for node, depth, prefix, parent in visible:
            r: FolderTreeRow | None = node.value
            if r is None:
                continue
            if r.is_header or r.account_id == "*":
                row_depth = 0
            else:
                row_depth = max(0, depth - 1)

            rows.append(
                FolderTreeRow(
                    account_id=r.account_id,
                    folder_name=r.folder_name,
                    label=r.label,
                    icon=r.icon,
                    unread_count=r.unread_count,
                    total_count=r.total_count,
                    is_header=r.is_header,
                    badge_color=r.badge_color,
                    depth=row_depth,
                    has_children=not node.is_leaf,
                    is_expanded=node.expanded,
                    is_last_sibling=False,
                    tree_key=r.tree_key,
                    selectable_mailbox=r.selectable_mailbox,
                    subscribed=getattr(r, "subscribed", True),
                )
            )
        return rows

    @folder_rows.setter
    def folder_rows(self, value: list[FolderTreeRow]) -> None:
        pass

    @property
    def folder_cursor(self) -> int:
        return self.folder_tree.cursor

    @folder_cursor.setter
    def folder_cursor(self, val: int) -> None:
        self.folder_tree.cursor = max(0, val)

    def _load_expanded_folders(self) -> set[str]:
        """Load persisted expanded folder tree keys from the SQLite settings table."""
        raw = self.store.get_setting("expanded_folders", "[]")
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return {str(k) for k in parsed if k}
        except Exception:
            pass
        return set()

    def _save_expanded_folders(self) -> None:
        """Persist expanded folder tree keys to the SQLite settings table across sessions."""
        expanded: set[str] = set()

        def _collect(nodes: list[TreeNode]) -> None:
            for n in nodes:
                r: FolderTreeRow | None = n.value
                if n.expanded and r is not None and r.tree_key:
                    expanded.add(r.tree_key)
                if n.children:
                    _collect(n.children)

        _collect(self.folder_tree.nodes)
        self.expanded_folders = expanded
        try:
            self.store.set_setting(
                "expanded_folders",
                json.dumps(sorted(self.expanded_folders)),
            )
        except Exception:
            pass

    def _load_collapsed_accounts(self) -> set[str]:
        """Load persisted collapsed account IDs from SQLite settings table."""
        raw = self.store.get_setting("collapsed_accounts", "[]")
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return {str(k) for k in parsed if k}
        except Exception:
            pass
        return set()

    def _save_collapsed_accounts(self) -> None:
        """Persist collapsed account IDs to the SQLite settings table."""
        try:
            self.store.set_setting(
                "collapsed_accounts",
                json.dumps(sorted(self.collapsed_accounts)),
            )
        except Exception:
            pass

    def _toggle_account_collapse(self, acc_id: str) -> None:
        """Toggle collapsed/expanded state of an account header and persist across sessions."""
        if acc_id in self.collapsed_accounts:
            self.collapsed_accounts.remove(acc_id)
            action = "Expanded"
        else:
            self.collapsed_accounts.add(acc_id)
            action = "Collapsed"
        self._save_collapsed_accounts()
        self.refresh_data()
        acc = self._accounts_cache.get(acc_id)
        name = acc.name if acc else ("Unified Mailboxes" if acc_id == "*" else acc_id)
        self.status_message = f"{action} account '{name}'."

    @property
    def theme(self) -> Theme:
        return self.theme_engine.current

    def _build_command_palette(self) -> CommandPalette:
        items = [
            PaletteItem("compose", "Mail: Compose New Message", "Open email composer", "c", "Mail"),
            PaletteItem("archive_msg", "Mail: Archive Message", "Archive message and advance to next", "e / y", "Mail"),
            PaletteItem("trash_msg", "Mail: Move to Trash", "Move message to trash (or delete permanently)", "d / #", "Mail"),
            PaletteItem("spam_msg", "Mail: Mark as Spam / Junk", "Move message to Spam folder", "J", "Mail"),
            PaletteItem("move_to_folder", "Mail: Move to Folder...", "Select mailbox folder to move email into", "v", "Mail"),
            PaletteItem("toggle_star", "Mail: Star / Unstar Message", "Toggle star/flag on selected email", "s", "Mail"),
            PaletteItem("toggle_read", "Mail: Mark Read / Unread", "Toggle read status on selected email", "u", "Mail"),
            PaletteItem("reply", "Mail: Reply to Sender", "Reply to selected message", "r", "Mail"),
            PaletteItem("reply_all", "Mail: Reply All", "Reply to all recipients", "R", "Mail"),
            PaletteItem("forward", "Mail: Forward Message", "Forward selected message", "f", "Mail"),
            PaletteItem("rsvp_calendar", "Mail: RSVP to Calendar Invitation", "Respond to invitation (Accept, Tentative, Decline)", "1/2/3", "Mail"),
            PaletteItem("fuzzy_search", "Search: Fuzzy Search Local Store", "Instant search across all emails", "/", "Search"),
            PaletteItem("remote_search", "Search: Remote IMAP Search (MULTISEARCH)", "Search remote servers across all mailboxes using MULTISEARCH/ESEARCH", "Ctrl+R", "Search"),
            PaletteItem("unified_inbox", "View: Unified Inbox", "Aggregate Inbox across all accounts", "U", "View"),
            PaletteItem("toggle_unread_filter", "View: Toggle Unread Only Filter", "Show only unread emails in current folder", "Ctrl+U", "View"),
            PaletteItem("toggle_threading", "View: Toggle Message Threading", "Group conversations into threads", "t", "View"),
            PaletteItem("cycle_image_mode", "View: Cycle Image Renderer", "Switch Chafa / Sixel / Kitty / Half-Block", "i", "View"),
            PaletteItem("expand_reader", "View: Widen Reading Pane", "Move splitter left to widen reading pane", "[", "View"),
            PaletteItem("expand_list", "View: Widen Message List", "Move splitter right to widen message list", "]", "View"),
            PaletteItem("widen_folder_list", "View: Widen Folder List", "Expand folder list width (+2 cols)", "}", "View"),
            PaletteItem("narrow_folder_list", "View: Narrow Folder List", "Narrow folder list width (-2 cols)", "{", "View"),
            PaletteItem("reset_splitter", "View: Reset Splitters", "Reset all pane widths to responsive defaults", "", "View"),
            PaletteItem("save_attachments", "Mail: Download Attachments", "Save attachments to downloads directory", "w", "Mail"),
            PaletteItem("fetch_more", "Mail: Fetch Older Messages", "Download earlier emails from IMAP folder", "M", "Mail"),
            PaletteItem("address_book", "Tools: Local Address Book", "Manage contacts and PGP fingerprints", "B", "Tools"),
            PaletteItem("test_notification", "Tools: Test Desktop Notification", "Send a test desktop notification to verify system daemon", "", "Tools"),
            PaletteItem("sieve_filters", "Tools: ManageSieve Filter Rules", "Configure RFC 5228 Sieve scripts", "F", "Tools"),
            PaletteItem("pgp_manager", "Security: GPG/PGP Keyring Manager", "Inspect keys, sign, verify, and decrypt", "Ctrl+G", "Security"),
            PaletteItem("account_settings", "Accounts: Edit Account Settings", "Update password, IMAP/SMTP hosts, ports, and TLS", "A", "Accounts"),
            PaletteItem("preferences", "Settings: General Preferences", "Configure download folder, image renderer, theme, threading", "p", "Settings"),
            PaletteItem("new_account", "Accounts: Add New Account", "Launch onboarding wizard for a new account", "O", "Accounts"),
            PaletteItem("sync_folder", "Accounts: Sync Current Folder", "Synchronize only the active mailbox / folder with IMAP server", "Ctrl+R", "Accounts"),
            PaletteItem("sync_all", "Accounts: Sync IMAP Mailboxes", "Synchronize all enabled accounts", "S", "Accounts"),
            PaletteItem("toggle_auto_sync", "Accounts: Toggle Auto-Sync Timer", "Toggle periodic background email sync on or off", "", "Accounts"),
            PaletteItem("toggle_imap_push", "Accounts: Toggle IMAP Push (IDLE)", "Enable or disable instant real-time IMAP push notifications", "", "Accounts"),
            PaletteItem("empty_trash", "Mail: Empty Trash", "Permanently delete trashed messages", "X", "Mail"),
            PaletteItem("check_updates", "Help: Check for Updates", "Check GitHub for newer releases of EspressoMail", "", "Help"),
            PaletteItem("show_shortcuts", "Help: Keyboard & Mouse Shortcuts", "Display full hotkey guide", "?", "Help"),
            PaletteItem("quit_app", "Application: Quit EspressoMail", "Exit cleanly", "q", "Application"),
        ]
        if hasattr(self, "plugin_manager") and self.plugin_manager:
            for p_cmd in self.plugin_manager.get_commands():
                items.append(
                    PaletteItem(
                        id=p_cmd.action_id,
                        title=p_cmd.title,
                        description=p_cmd.description,
                        shortcut=p_cmd.default_key,
                        category=p_cmd.category,
                    )
                )
        return CommandPalette(
            items=items,
            width=68,
            max_height=14,
            placeholder="Type a command or action...",
            is_open=False,
            toggle_key="ctrl+p",
        )

    def init(self) -> Cmd | None:
        cmds: list[Cmd] = []
        if self.check_updates_startup:
            cmds.append(self._make_check_update_cmd(manual=False))

        if self.show_splash:
            splash_cmd = self.splash.init()
            if splash_cmd:
                cmds.insert(0, splash_cmd)
            return batch(*cmds) if cmds else None

        if any(acc.imap_password for acc in self.store.list_accounts(enabled_only=True)):
            self._start_full_sync_state(
                progress_text="Starting sync...",
                status_text="Synchronizing IMAP accounts...",
            )
            self._pending_bg_cmds.clear()
            cmds.append(self._sync_accounts_cmd)
            self._sync_spinner_active = True
            spin_cmd = self.sync_spinner.init()
            if spin_cmd:
                cmds.append(spin_cmd)
        elif self.auto_sync_interval > 0:
            cmds.append(tick(float(self.auto_sync_interval), AutoSyncTickMsg()))
        if self.imap_push_enabled and any(acc.imap_password for acc in self.store.list_accounts(enabled_only=True)):
            cmds.append(self._make_idle_push_cmd())
        return batch(*cmds) if cmds else None

    # ------------------------------------------------------------------
    # Data Refresh & Layout Calculations
    # ------------------------------------------------------------------

    def refresh_data(self) -> None:
        """Rebuild folder tree rows, message/thread rows, and reading pane content."""
        self._rebuild_folder_rows()
        self._rebuild_message_rows()
        self._update_reader_viewport(force=True)

    def _build_account_folder_tree_nodes(
        self, account_id: str, folders: list[Folder]
    ) -> list[TreeNode]:
        """Build a hierarchical, collapsible tree of TreeNodes for a single account."""
        roots: dict[str, _FolderTreeNode] = {}

        for f in folders:
            parts = tuple(split_folder_hierarchy(f.name))
            if not parts:
                continue
            curr_map = roots
            curr_node: _FolderTreeNode | None = None
            for idx, seg in enumerate(parts):
                key = seg.lower()
                prefix = parts[: idx + 1]
                if key not in curr_map:
                    curr_map[key] = _FolderTreeNode(segment=seg, path_parts=prefix)
                curr_node = curr_map[key]
                curr_map = curr_node.children

            if curr_node is not None:
                if curr_node.folder is None or f.total_count > curr_node.folder.total_count:
                    curr_node.folder = f

        def _subtree_counts(node: _FolderTreeNode) -> tuple[int, int]:
            u = node.folder.unread_count if node.folder else 0
            t = node.folder.total_count if node.folder else 0
            for child in node.children.values():
                cu, ct = _subtree_counts(child)
                u += cu
                t += ct
            return u, t

        def _node_folder_type(node: _FolderTreeNode, depth: int) -> FolderType:
            if depth > 0:
                return FolderType.CUSTOM
            if node.folder is not None:
                return node.folder.folder_type
            return classify_folder_type(node.path_parts)

        type_order = {
            FolderType.INBOX: 0,
            FolderType.STARRED: 1,
            FolderType.SENT: 2,
            FolderType.DRAFTS: 3,
            FolderType.ARCHIVE: 4,
            FolderType.SPAM: 5,
            FolderType.TRASH: 6,
            FolderType.CUSTOM: 7,
        }

        def _child_sort_key(node: _FolderTreeNode) -> tuple[int, int, str]:
            seg = node.segment.strip()
            if seg.isdigit():
                return (0, -int(seg), "")
            if seg.lower() == "inbox":
                return (1, 0, "inbox")
            return (2, 0, seg.lower())

        def _to_tree_node(node: _FolderTreeNode, depth: int) -> TreeNode:
            tree_key = f"{account_id}:{'/'.join(node.path_parts)}"
            has_children = bool(node.children)
            is_expanded = tree_key in self.expanded_folders
            sub_u, sub_t = _subtree_counts(node)

            if (
                node.folder is not None
                and is_expanded
                and (node.folder.unread_count > 0 or node.folder.total_count > 0 or not has_children)
            ):
                u_cnt, t_cnt = node.folder.unread_count, node.folder.total_count
            else:
                u_cnt, t_cnt = sub_u, sub_t

            if depth == 0:
                ftype = _node_folder_type(node, 0)
                if node.folder is not None:
                    label = node.folder.display_name
                    icon = node.folder.get_icon(self.icon_mode, is_expanded=is_expanded, has_children=has_children)
                else:
                    label = "Inbox" if ftype == FolderType.INBOX else node.segment
                    icon = Folder(
                        id="",
                        account_id=account_id,
                        name=node.segment,
                        display_name=label,
                        folder_type=ftype,
                    ).get_icon(self.icon_mode, is_expanded=is_expanded, has_children=has_children)
            else:
                label = node.segment
                from espressomail.ui.icons import get_folder_icon
                icon = get_folder_icon("CUSTOM", mode=self.icon_mode, is_expanded=is_expanded, has_children=has_children)

            folder_name = node.folder.name if node.folder is not None else "/".join(node.path_parts)
            selectable_mailbox = node.folder is not None and node.folder.selectable

            child_nodes: list[TreeNode] = []
            if has_children:
                sorted_children = sorted(node.children.values(), key=_child_sort_key)
                for child in sorted_children:
                    child_nodes.append(_to_tree_node(child, depth + 1))

            subscribed = node.folder.subscribed if node.folder is not None else True

            row = FolderTreeRow(
                account_id=account_id,
                folder_name=folder_name,
                label=label,
                icon=icon,
                unread_count=u_cnt,
                total_count=t_cnt,
                depth=depth,
                has_children=has_children,
                is_expanded=is_expanded,
                is_last_sibling=False,
                tree_key=tree_key,
                selectable_mailbox=selectable_mailbox,
                subscribed=subscribed,
            )

            return TreeNode(
                label=label,
                value=row,
                children=child_nodes,
                expanded=is_expanded,
            )

        sorted_roots = sorted(
            roots.values(),
            key=lambda n: (type_order.get(_node_folder_type(n, 0), 7), n.segment.lower()),
        )
        return [_to_tree_node(r, 0) for r in sorted_roots]

    def _rebuild_folder_rows(self) -> None:
        from espressomail.ui.icons import get_folder_icon

        top_nodes: list[TreeNode] = []
        unified_counts = self.store.get_unified_counts()

        unified_defs = [
            ("INBOX", tr("Unified Inbox"), get_folder_icon("UNIFIED_INBOX", mode=self.icon_mode)),
            ("All Unread", tr("All Unread"), get_folder_icon("ALL_UNREAD", mode=self.icon_mode)),
            ("Starred", tr("All Starred"), get_folder_icon("STARRED", mode=self.icon_mode)),
            ("Drafts", tr("All Drafts"), get_folder_icon("DRAFTS", mode=self.icon_mode)),
            ("Sent", tr("All Sent"), get_folder_icon("SENT", mode=self.icon_mode)),
            ("Archive", tr("All Archive"), get_folder_icon("ARCHIVE", mode=self.icon_mode)),
            ("Trash", tr("All Trash"), get_folder_icon("TRASH", mode=self.icon_mode)),
        ]
        unified_children: list[TreeNode] = []
        for fname, label, icon in unified_defs:
            u_cnt, t_cnt = unified_counts.get(fname, (0, 0))
            unified_children.append(
                TreeNode(
                    label=label,
                    value=FolderTreeRow(
                        account_id="*",
                        folder_name=fname,
                        label=label,
                        icon=icon,
                        unread_count=u_cnt,
                        total_count=t_cnt,
                        depth=0,
                        has_children=False,
                        is_expanded=False,
                        selectable_mailbox=True,
                    ),
                    children=[],
                    expanded=False,
                )
            )
        is_unified_expanded = "*" not in self.collapsed_accounts
        unified_header_icon = (
            "🌐\ufe0f" if self.icon_mode == "emoji" else ("▪ " if self.icon_mode == "unicode" else "")
        )
        unified_header_label = tr("UNIFIED MAILBOXES")
        top_nodes.append(
            TreeNode(
                label=unified_header_label,
                value=FolderTreeRow(
                    account_id="*",
                    folder_name="",
                    label=unified_header_label,
                    icon=unified_header_icon,
                    is_header=True,
                    has_children=True,
                    is_expanded=is_unified_expanded,
                    tree_key="acc:*",
                ),
                children=unified_children,
                expanded=is_unified_expanded,
            )
        )

        accounts = self.store.list_accounts()
        self._accounts_cache = {acc.id: acc for acc in accounts}
        for acc in accounts:
            acc_folders = self.store.list_folders(acc.id)
            acc_tree_children = self._build_account_folder_tree_nodes(acc.id, acc_folders)
            is_acc_expanded = acc.id not in self.collapsed_accounts
            acc_header_icon = get_folder_icon("ACCOUNT", mode=self.icon_mode)
            top_nodes.append(
                TreeNode(
                    label=acc.name.upper(),
                    value=FolderTreeRow(
                        account_id=acc.id,
                        folder_name="",
                        label=acc.name.upper(),
                        icon=acc_header_icon,
                        is_header=True,
                        badge_color=acc.color_badge,
                        has_children=bool(acc_tree_children),
                        is_expanded=is_acc_expanded,
                        tree_key=f"acc:{acc.id}",
                    ),
                    children=acc_tree_children,
                    expanded=is_acc_expanded,
                )
            )

        prev_row: FolderTreeRow | None = None
        if hasattr(self, "folder_tree"):
            visible_before = self.folder_tree._flatten_visible()
            if 0 <= self.folder_tree.cursor < len(visible_before):
                cand = visible_before[self.folder_tree.cursor][0].value
                if cand:
                    prev_row = cand

        self.folder_tree = Tree(nodes=top_nodes)

        visible_after = self.folder_tree._flatten_visible()
        # 1. If cursor was already on a row (including headers), keep it on that row
        if prev_row is not None:
            for idx, (node, _, _, _) in enumerate(visible_after):
                r = node.value
                if (
                    r
                    and r.account_id == prev_row.account_id
                    and (
                        (r.is_header and prev_row.is_header)
                        or (prev_row.tree_key and r.tree_key == prev_row.tree_key)
                        or (not prev_row.tree_key and r.folder_name == prev_row.folder_name)
                    )
                ):
                    self.folder_tree.cursor = idx
                    return
            # If previous folder became hidden under a collapsed account, land on the account header
            for idx, (node, _, _, _) in enumerate(visible_after):
                r = node.value
                if r and r.is_header and r.account_id == prev_row.account_id:
                    self.folder_tree.cursor = idx
                    return

        # 2. Otherwise align cursor with active_account_id / active_folder
        for idx, (node, _, _, _) in enumerate(visible_after):
            r = node.value
            if r and not r.is_header and r.account_id == self.active_account_id and r.folder_name == self.active_folder:
                self.folder_tree.cursor = idx
                return

        # 3. Fallback to first selectable mailbox row
        for idx, (node, _, _, _) in enumerate(visible_after):
            r = node.value
            if r and not r.is_header and r.selectable_mailbox:
                self.folder_tree.cursor = idx
                self.active_account_id = r.account_id
                self.active_folder = r.folder_name
                break

    def _rebuild_message_rows(self, preserve_cursor: bool = True) -> None:
        cur_id = self.selected_message.id if (preserve_cursor and self.selected_message) else None
        raw_msgs = self.store.list_messages(
            account_id=self.active_account_id,
            folder=self.active_folder,
        )
        if self.unread_only_filter:
            raw_msgs = [m for m in raw_msgs if not m.is_read]
        rows: list[MessageListRow] = []
        if self.threading_enabled:
            threads = build_threads(raw_msgs)
            for th in threads:
                for idx, node in enumerate(th.nodes):
                    rows.append(
                        MessageListRow(
                            message=node.message,
                            thread=th,
                            depth=node.depth,
                            is_thread_root=(idx == 0),
                        )
                    )
        else:
            for m in raw_msgs:
                single_thread = EmailThread(
                    thread_id=m.thread_id or m.id,
                    subject=m.subject,
                    messages=[m],
                )
                rows.append(
                    MessageListRow(
                        message=m,
                        thread=single_thread,
                        depth=0,
                        is_thread_root=True,
                    )
                )

        self.message_rows = rows
        if hasattr(self, "selected_message_ids") and self.selected_message_ids:
            valid_ids = {r.message.id for r in rows}
            self.selected_message_ids &= valid_ids
        if self.message_rows:
            if cur_id:
                for idx, r in enumerate(self.message_rows):
                    if r.message.id == cur_id:
                        self.message_cursor = idx
                        return
            self.message_cursor = min(self.message_cursor, len(self.message_rows) - 1) if preserve_cursor else 0
        else:
            self.message_cursor = 0

    @property
    def selected_message_row(self) -> MessageListRow | None:
        if 0 <= self.message_cursor < len(self.message_rows):
            return self.message_rows[self.message_cursor]
        return None

    @property
    def selected_message(self) -> EmailMessage | None:
        row = self.selected_message_row
        return row.message if row else None

    def _pane_widths(self) -> tuple[int, int, int]:
        """Compute responsive widths for (folder_pane, list_pane, reader_pane)."""
        total_w = max(80, self.width)
        min_folder_w = 16
        min_list_w = 24
        min_reader_w = 26

        default_folder_w = max(22, min(30, int(total_w * 0.21)))
        folder_w = self.custom_folder_w if self.custom_folder_w is not None else default_folder_w

        default_list_w = max(32, min(46, int(total_w * 0.34)))
        list_w = self.custom_list_w if self.custom_list_w is not None else default_list_w

        folder_w = max(min_folder_w, min(total_w - min_list_w - min_reader_w, folder_w))
        max_list_w = max(min_list_w, total_w - folder_w - min_reader_w)
        list_w = max(min_list_w, min(max_list_w, list_w))
        reader_w = max(min_reader_w, total_w - folder_w - list_w)
        return folder_w, list_w, reader_w

    def _apply_folder_splitter_move(self, mouse_x: int) -> None:
        """Apply dynamic splitter movement to adjust folder list width against reader pane (list width unchanged)."""
        total_w = max(80, self.width)
        min_folder_w = 16
        min_reader_w = 26
        _, current_list_w, _ = self._pane_widths()
        max_folder_w = max(min_folder_w, total_w - current_list_w - min_reader_w)
        desired_folder_w = mouse_x
        self.custom_folder_w = max(min_folder_w, min(max_folder_w, desired_folder_w))
        self._update_reader_viewport(force=True)
        current_folder_w, _, current_reader_w = self._pane_widths()
        self.status_message = (
            f"Resizing folder pane: folders = {current_folder_w} cols, reader = {current_reader_w} cols (list unchanged = {current_list_w})"
        )

    def _apply_splitter_move(self, mouse_x: int) -> None:
        """Apply dynamic splitter movement to adjust list and reader pane widths."""
        total_w = max(80, self.width)
        folder_w, _, _ = self._pane_widths()
        min_list_w = 24
        min_reader_w = 26
        max_list_w = max(min_list_w, total_w - folder_w - min_reader_w)
        desired_list_w = mouse_x - folder_w
        self.custom_list_w = max(min_list_w, min(max_list_w, desired_list_w))
        self._update_reader_viewport(force=True)
        _, current_list_w, current_reader_w = self._pane_widths()
        self.status_message = (
            f"Resizing pane: list = {current_list_w} cols, reader = {current_reader_w} cols"
        )


    def _pane_height(self) -> int:
        # Top menu bar (1 line) + Bottom status bar (1 line)
        return max(10, self.height - 2)

    def _update_reader_viewport(self, force: bool = False) -> None:
        _, _, reader_w = self._pane_widths()
        pane_h = self._pane_height()
        self.reader_viewport.width = max(20, reader_w - 4)
        self.reader_viewport.height = max(6, pane_h - 2)
        self.reader_viewport.style = (
            Style().background(self.theme.bg_primary).foreground(self.theme.fg_primary)
        )

        row = self.selected_message_row
        if row is None:
            self._last_rendered_msg_key = ""
            self.reader_viewport.set_content(
                Style()
                .italic(True)
                .foreground(self.theme.fg_muted)
                .background(self.theme.bg_primary)
                .render(tr("  No email selected in this folder."))
            )
            return

        m = row.message
        prev_msg_id = self._last_rendered_msg_key.split("|", 1)[0] if self._last_rendered_msg_key else ""
        cache_key = (
            f"{m.id}|{m.is_read}:{m.is_starred}:{m.pgp_status.value}:"
            f"{self.theme.id}:{self.image_renderer.backend.value}:"
            f"{self.show_raw_headers}:{self.icon_mode}:{self.language}:{reader_w}"
        )
        if not force and cache_key == self._last_rendered_msg_key:
            return

        prev_y = self.reader_viewport.y_offset
        self._last_rendered_msg_key = cache_key
        acc = self._accounts_cache.get(m.account_id)
        rendered = format_message_for_reading_pane(
            msg=m,
            theme=self.theme,
            width=reader_w - 2,
            image_renderer=self.image_renderer,
            thread=row.thread if self.threading_enabled else None,
            show_raw_headers=self.show_raw_headers,
            account=acc,
            icon_mode=self.icon_mode,
        )
        if hasattr(self, "plugin_manager") and self.plugin_manager:
            rendered = self.plugin_manager.transform_reader_content(
                m, rendered, {"theme": self.theme, "width": reader_w - 2}
            )
        self.reader_viewport.set_content(rendered)
        if prev_msg_id == m.id:
            self.reader_viewport.y_offset = min(prev_y, self.reader_viewport.max_offset)
        else:
            self.reader_viewport.y_offset = 0

    def _notify_toast(
        self,
        message: str,
        level: ToastLevel = ToastLevel.INFO,
        duration: float = 3.0,
    ) -> Cmd:
        """Display a transient toast notification and schedule its auto-dismiss timer."""
        clean = sanitize_terminal_text(message, multiline=False).strip()
        for prefix in ("✔ ", "⚠ ", "✖ ", "ℹ "):
            if clean.startswith(prefix):
                clean = clean[len(prefix):].strip()
                break
        if len(clean) > 68:
            clean = clean[:67] + "…"
        while len(self.toasts.toasts) >= 2:
            self.toasts.toasts.pop(0)
        _, dismiss_cmd = self.toasts.add(clean, level=level, duration=duration)
        self._pending_toast_cmds.append(dismiss_cmd)
        return dismiss_cmd

    # ------------------------------------------------------------------
    # TEA Update Loop
    # ------------------------------------------------------------------

    def update(self, msg: Msg) -> tuple[EspressoMailApp, Cmd | None]:
        """Process all TEA messages deterministically."""
        self._pending_toast_cmds.clear()
        self._pending_bg_cmds.clear()
        orig_update = self._update_inner
        model, cmd = orig_update(msg)
        bg_cmds = list(self._pending_bg_cmds)
        self._pending_bg_cmds.clear()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and bg_cmds:
            if cmd is None:
                cmd = batch(*bg_cmds) if len(bg_cmds) > 1 else bg_cmds[0]
            else:
                cmd = batch(cmd, *bg_cmds)
        if self._pending_toast_cmds:
            t_cmds = list(self._pending_toast_cmds)
            self._pending_toast_cmds.clear()
            if loop is not None:
                if cmd is None:
                    return model, batch(*t_cmds) if len(t_cmds) > 1 else t_cmds[0]
                if not inspect.iscoroutinefunction(cmd) and callable(cmd):
                    for tc in t_cmds:
                        if callable(tc):
                            loop.create_task(self._schedule_bg_toast_dismiss(tc))
                    return model, cmd
                return model, batch(cmd, *t_cmds)
        return model, cmd

    async def _schedule_bg_toast_dismiss(self, dismiss_cmd: Cmd) -> None:
        try:
            if callable(dismiss_cmd):
                res = dismiss_cmd()
                if inspect.isawaitable(res):
                    msg = await res
                    if isinstance(msg, ToastDismissMsg):
                        self.toasts.dismiss(msg.toast_id)
        except Exception:
            pass

    def _update_inner(self, msg: Msg) -> tuple[EspressoMailApp, Cmd | None]:
        # 1. Window Resize
        if isinstance(msg, WindowSizeMsg):
            self.width = max(80, msg.width)
            self.height = max(22, msg.height)
            self._update_reader_viewport(force=True)
            return self, None

        # 1b. Active sync spinner animation tick
        if isinstance(msg, SpinnerTickMsg) and msg.tag == "sync_spinner":
            if self.is_syncing:
                self.sync_spinner, spin_cmd = self.sync_spinner.update(msg)
                return self, spin_cmd
            self._sync_spinner_active = False
            return self, None

        # 2. Toast notifications auto-dismiss
        if isinstance(msg, ToastDismissMsg):
            self.toasts, _ = self.toasts.update(msg)
            return self, None
        self.toasts, _ = self.toasts.update(msg)

        # 3. Plugin messages & TEA background command completions
        if hasattr(self, "plugin_manager") and self.plugin_manager:
            self, plugin_cmd = self.plugin_manager.on_message(msg, self)
            if plugin_cmd is not None:
                return self, plugin_cmd

        # Update check completions from background command
        if isinstance(msg, UpdateCheckCompletedMsg):
            if msg.release:
                self.latest_checked_release = msg.release
            if msg.release and msg.release.is_newer:
                if self.show_splash or self.show_onboarding or self.active_modal is not None:
                    self.pending_update_release = msg.release
                    if self.update_notice_mode in ("toast", "both") and not self.show_splash:
                        self.toasts.add(
                            f"New version {msg.release.tag_name} available! (current: v{__version__})",
                            level=ToastLevel.INFO,
                        )
                else:
                    return self._trigger_update_notice(
                        msg.release,
                        force_dialog=msg.manual and (self.update_notice_mode == "dialog"),
                    )
            elif msg.manual:
                if msg.error:
                    self.status_message = f"⚠ Update check failed: {msg.error}"
                    self.toasts.add(f"Update check failed: {msg.error}", level=ToastLevel.WARNING)
                else:
                    cur_ver = f"v{__version__}"
                    self.status_message = f"✔ EspressoMail is up to date ({cur_ver})."
                    self.toasts.add(f"EspressoMail is up to date ({cur_ver})", level=ToastLevel.INFO)
            return self, None

        # 3. Splash screen lifecycle
        if self.show_splash:
            if isinstance(msg, SplashDoneMsg):
                self.show_splash = False
                cmds: list[Cmd] = []
                if self.pending_update_release and self.pending_update_release.is_newer:
                    rel = self.pending_update_release
                    self.pending_update_release = None
                    _, u_cmd = self._trigger_update_notice(rel)
                    if u_cmd:
                        cmds.append(u_cmd)
                if not self.store.list_accounts():
                    self.show_onboarding = True
                    self.onboarding = OnboardingWizard(
                        self.theme,
                        allow_cancel=True,
                        credential_validator=self.credential_validator,
                        store=self.store,
                    )
                    return self, batch(*cmds) if cmds else None
                if any(acc.imap_password for acc in self.store.list_accounts(enabled_only=True)):
                    self._start_full_sync_state(
                        progress_text="Starting sync...",
                        status_text="⟳ Synchronizing IMAP accounts in background...",
                    )
                    cmds.append(self._sync_accounts_cmd)
                return self, batch(*cmds) if cmds else None
            self.splash, cmd = self.splash.update(msg)
            return self, cmd

        # 4. Onboarding wizard lifecycle
        if self.show_onboarding:
            if isinstance(msg, OnboardingCompleteMsg):
                self.show_onboarding = False
                if msg.account is not None:
                    self.onboarding_skipped = False
                    if msg.generate_pgp:
                        k_info = self.pgp.generate_key(msg.account.full_name, msg.account.email)
                        msg.account.pgp_key_id = k_info.key_id
                    self.store.save_account(msg.account)
                    self.active_account_id = msg.account.id
                    self.active_folder = "INBOX"
                    if msg.account.sieve_host:
                        try:
                            sieve_client = ManageSieveClient(msg.account, timeout=3.0)
                            sieve_client.connect()
                            sieve_client.sync_script_with_server(self.store)
                            sieve_client.close()
                        except Exception:
                            pass
                    self._start_full_sync_state(
                        progress_text="Starting sync...",
                        status_text=f"✔ Verified and configured account {msg.account.email}! ⟳ Synchronizing in background...",
                    )
                    self.refresh_data()
                    return self, self._sync_accounts_cmd
                else:
                    self.onboarding_skipped = True
                    if not self.store.list_accounts():
                        self.status_message = "Onboarding skipped. Press 'O' to add an account, or 'q' to quit."
                    else:
                        self.status_message = "Onboarding cancelled."
                self.refresh_data()
                return self, None
            self.onboarding, cmd = self.onboarding.update(msg)
            if cmd is quit_app:
                return self, quit_app
            if cmd is not None and callable(cmd):
                emitted = cmd()
                if cmd is quit_app or (hasattr(emitted, "__class__") and emitted.__class__.__name__ == "QuitMsg"):
                    return self, quit_app
                if isinstance(emitted, OnboardingCompleteMsg):
                    return self.update(emitted)
            return self, cmd

        # 5. Command Palette (Ctrl+P)
        if self.command_palette.is_open or (isinstance(msg, KeyMsg) and str(msg.key) == "ctrl+p"):
            self.command_palette, cmd = self.command_palette.update(msg)
            if cmd is not None:
                res = cmd() if callable(cmd) else None
                if isinstance(res, CommandPaletteSelectMsg):
                    self.command_palette.is_open = False
                    return self._execute_action(res.item.id)
                if isinstance(res, CommandPaletteCloseMsg):
                    self.command_palette.is_open = False
                    return self, None
            if isinstance(msg, CommandPaletteSelectMsg):
                self.command_palette.is_open = False
                return self._execute_action(msg.item.id)
            return self, cmd

        if isinstance(msg, PreferencesSavedMsg):
            self.active_modal = None
            self.download_dir = Path(msg.download_dir).expanduser().resolve()
            self.theme_engine.set_theme(msg.theme)
            self.image_renderer.set_backend(ImageRenderBackend(msg.image_backend))
            self.threading_enabled = msg.threading
            self.show_raw_headers = msg.show_raw_headers
            self.folder_count_mode = msg.folder_count_mode
            self.fetch_batch_size = msg.fetch_batch_size
            self.desktop_notifications = msg.desktop_notifications
            self.notification_sound = msg.notification_sound
            self.check_updates_startup = getattr(msg, "check_updates_startup", True)
            self.show_splash_startup = getattr(msg, "show_splash_startup", True)
            self.update_notice_mode = getattr(msg, "update_notice_mode", "toast")
            old_sync_interval = self.auto_sync_interval
            self.auto_sync_interval = msg.auto_sync_interval
            old_push = self.imap_push_enabled
            self.imap_push_enabled = msg.imap_push_enabled
            if getattr(msg, "keymap_preset", None):
                self.keymap.set_preset(msg.keymap_preset)
                self.keymap.save_to_store(self.store)
            if getattr(msg, "external_editor", None):
                self.external_editor = msg.external_editor
            if getattr(msg, "icon_mode", None):
                self.icon_mode = msg.icon_mode
                self.menu_bar.set_icon_mode(self.icon_mode)
            if getattr(msg, "language", None):
                self.language = set_language(msg.language)
                self.menu_bar._compute_bounds()
            if hasattr(self, "plugin_manager") and self.plugin_manager:
                self.menu_bar.reload_categories(build_menu_categories(self.plugin_manager))
                self.command_palette = self._build_command_palette()
                self._update_reader_viewport(force=True)
            self.refresh_data()
            self.status_message = (
                f"✔ Saved preferences: theme={msg.theme}, renderer={msg.image_backend}, "
                f"batch={msg.fetch_batch_size}, auto-sync={msg.auto_sync_interval}s, push={msg.imap_push_enabled}, keymap={getattr(msg, 'keymap_preset', 'default')}, lang={self.language}"
            )
            self._notify_toast(tr("Saved preferences"), level=ToastLevel.SUCCESS)
            cmds: list[Cmd] = []
            if self.auto_sync_interval > 0 and (old_sync_interval != self.auto_sync_interval or not self.is_syncing):
                cmds.append(tick(float(self.auto_sync_interval), AutoSyncTickMsg()))
            if self.imap_push_enabled and not old_push:
                cmds.append(self._make_idle_push_cmd())
            return self, batch(*cmds) if cmds else None

        # Remote IMAP search commands & completions
        if isinstance(msg, SearchRemoteMsg):
            return self._start_remote_search(msg.query, msg.account_id)

        if isinstance(msg, RemoteSearchDoneMsg):
            self.refresh_data()
            if msg.error and msg.found_count == 0:
                self.status_message = f"⚠ Remote search error: {msg.error}"
                self._notify_toast(f"Remote search error: {msg.error}", level=ToastLevel.WARNING)
                if isinstance(self.active_modal, SearchModal):
                    self.active_modal.status_msg = f"⚠ Remote search failed: {msg.error}"
            else:
                self.status_message = f"✔ Remote search completed: {msg.found_count} messages synced."
                self._notify_toast(f"Remote search completed: {msg.found_count} messages synced", level=ToastLevel.SUCCESS)
                if isinstance(self.active_modal, SearchModal):
                    self.active_modal.status_msg = f"✔ Remote search returned {msg.found_count} messages."
                    self.active_modal._refresh_results()
            return self, None

        # 6. Active Modal Dialogs
        if self.active_modal is not None:
            if isinstance(msg, ModalClosedMsg):
                set_language(self.language)
                self.menu_bar.close()
                self.menu_bar._compute_bounds()
                self.active_modal = None
                if msg.status_note:
                    self.status_message = msg.status_note
                    note_lower = msg.status_note.lower()
                    if not note_lower.startswith(("closed ", "update notice dismissed")):
                        lvl = ToastLevel.SUCCESS if msg.status_note.startswith("✔") else (ToastLevel.WARNING if msg.status_note.startswith("⚠") else ToastLevel.INFO)
                        self._notify_toast(msg.status_note, level=lvl)
                self.refresh_data()
                if self.pending_update_release and self.pending_update_release.is_newer:
                    rel = self.pending_update_release
                    self.pending_update_release = None
                    return self._trigger_update_notice(rel)
                if not self.onboarding_skipped and not self.store.list_accounts():
                    self.show_onboarding = True
                    self.onboarding = OnboardingWizard(
                        self.theme,
                        allow_cancel=True,
                        credential_validator=self.credential_validator,
                        store=self.store,
                    )
                    return self, None
                if msg.trigger_sync:
                    self._start_full_sync_state(
                        progress_text="Starting sync...",
                        status_text="⟳ Synchronizing IMAP accounts in background...",
                    )
                    return self, self._sync_accounts_cmd
                return self, None
            if isinstance(msg, MoveFolderSubmittedMsg):
                self.active_modal = None
                self.store.move_to_folder(msg.message_id, msg.target_folder)
                self.refresh_data()
                remaining = len(self.message_rows)
                self.status_message = f"Moved message to '{msg.target_folder}' ({remaining} remaining)."
                self._notify_toast(self.status_message, level=ToastLevel.INFO)
                adv_cmd = self._on_message_selection_changed(mark_read=True)
                sync_cmd = self._make_move_msg_cmd(msg.account_id, msg.source_folder, msg.uid, msg.target_folder)
                cmds = [c for c in (adv_cmd, sync_cmd) if c is not None]
                return self, batch(*cmds) if cmds else None
            if isinstance(msg, ComposeSubmittedMsg):
                return self._handle_compose_submitted(msg)
            if isinstance(msg, RSVPSubmittedMsg):
                return self._handle_rsvp_submitted(msg)
            if isinstance(msg, SearchSelectMessageMsg):
                self.active_modal = None
                return self._jump_to_message(msg.message)
            if isinstance(msg, ComposeToContactMsg):
                self.active_modal = ComposeModal(
                    accounts=self.store.list_accounts(),
                    contacts=self.store.list_contacts(),
                    theme=self.theme,
                    active_account_id=self.active_account_id,
                    to_initial=msg.recipient,
                    external_editor=self.external_editor,
                    plugin_manager=self.plugin_manager,
                )
                return self, None

            self.active_modal, cmd = self.active_modal.update(msg)
            if cmd is not None and callable(cmd):
                emitted = cmd()
                if isinstance(emitted, (ModalClosedMsg, ComposeSubmittedMsg, SearchSelectMessageMsg, SearchRemoteMsg, ComposeToContactMsg, PreferencesSavedMsg, RSVPSubmittedMsg, MoveFolderSubmittedMsg, PluginActionMsg)):
                    return self.update(emitted)
                if cmd is quit_app or (hasattr(emitted, "__class__") and emitted.__class__.__name__ == "QuitMsg"):
                    return self, quit_app
            return self, cmd

        # Message background remote images loaded
        if isinstance(msg, MessageImagesLoadedMsg):
            if (
                self.selected_message
                and self.selected_message.id == msg.message_id
                and msg.loaded_urls
            ):
                self._update_reader_viewport(force=True)
            return self, None

        if isinstance(msg, FlagSyncedMsg):
            if not msg.success and msg.error:
                self.status_message = f"Warning: could not sync flag to server: {msg.error}"
                self._notify_toast(self.status_message, level=ToastLevel.WARNING)
            return self, None

        # 7. Background Sync progress & steps
        if isinstance(msg, SyncProgressMsg):
            if msg.action == "synced_folder" and msg.account_id and msg.folder_name:
                done_key = (msg.account_id, "sync_folder", msg.folder_name)
                self._sync_completed_steps.add(done_key)
                self._sync_prioritized.discard(done_key)
                self._last_folder_sync[(msg.account_id, msg.folder_name)] = time.time()
                self.sync_queue = [s for s in self.sync_queue if s != done_key]
            self._sync_in_flight = None

            # Trigger desktop notification ONLY for newly arrived messages in incoming/notifiable folders
            if (
                self.desktop_notifications
                and is_notifiable_folder(msg.folder_name)
                and (msg.newly_arrived_messages or msg.new_messages > 0)
            ):
                acc_obj = self.store.get_account(msg.account_id) if msg.account_id else None
                acc_email = acc_obj.email if acc_obj else ""
                if msg.newly_arrived_messages is not None:
                    raw_candidates = list(msg.newly_arrived_messages)
                else:
                    # Fallback for manual/mocked SyncProgressMsg where newly_arrived_messages was omitted
                    raw_candidates = self.store.list_messages(
                        account_id=msg.account_id,
                        folder=msg.folder_name,
                        limit=min(5, msg.new_messages),
                    )
                to_notify = filter_notifiable_messages(
                    raw_candidates,
                    folder_name=msg.folder_name,
                    account_email=acc_email,
                )[:5]
                if to_notify:
                    notify_new_messages(
                        to_notify,
                        account_name=msg.account_name,
                        folder_name=msg.folder_name,
                        sound=self.notification_sound,
                    )

            # Only rebuild message rows and reader viewport if this synced folder affects the current view
            folder_affects_view = False
            if msg.new_messages > 0 or msg.newly_arrived_messages or msg.flags_updated > 0:
                if self.active_account_id == "*":
                    if self.active_folder == "INBOX" and msg.folder_name.upper() == "INBOX":
                        folder_affects_view = True
                    elif self.active_folder == "All Unread":
                        folder_affects_view = True
                    elif self.active_folder == msg.folder_name:
                        folder_affects_view = True
                elif self.active_account_id == msg.account_id and self.active_folder == msg.folder_name:
                    folder_affects_view = True

            if folder_affects_view:
                cur_msg_id = self.selected_message.id if self.selected_message else None
                self._rebuild_message_rows()
                if cur_msg_id:
                    for idx, r in enumerate(self.message_rows):
                        if r.message.id == cur_msg_id:
                            self.message_cursor = idx
                            break
                self._update_reader_viewport(force=False)

            if msg.action != "synced_folder" or msg.new_messages > 0 or msg.flags_updated > 0:
                self._rebuild_folder_rows()

            if msg.action == "discovered_folders" or not self._sync_queue_active:
                self._merge_discovered_into_queue(msg.remaining_steps)
                if self.sync_queue:
                    self._sync_queue_active = True

            if not self.sync_queue:
                self._reset_sync_queue()
                self.is_syncing = False
                self._sync_spinner_active = False
                self.sync_progress_text = ""
                err_suffix = f" (Warnings: {'; '.join(msg.errors)})" if msg.errors else ""
                summary = (
                    msg.summary
                    or f"✔ Synchronized {msg.total_synced} message(s) across {msg.total_folders} folder(s).{err_suffix}"
                )
                self.status_message = summary
                self.refresh_data()
                if self.auto_sync_interval > 0:
                    return self, tick(float(self.auto_sync_interval), AutoSyncTickMsg())
                return self, None

            return self._schedule_next_sync_step(
                total_synced=msg.total_synced,
                total_folders=msg.total_folders,
                errors=msg.errors,
                step_index=msg.step_index + 1,
                total_steps=max(msg.total_steps, msg.step_index + 1 + len(self.sync_queue)),
                fallback_account_name=msg.account_name,
            )

        # 7b. Background Sync completion
        if isinstance(msg, SyncCompletedMsg):
            self._sync_in_flight = None
            self.status_message = msg.summary
            self.refresh_data()
            if self.sync_queue:
                return self._schedule_next_sync_step(
                    total_synced=msg.synced_count,
                    step_index=1,
                    total_steps=len(self.sync_queue),
                )
            self._reset_sync_queue()
            self.is_syncing = False
            self._sync_spinner_active = False
            self.sync_progress_text = ""
            if self.auto_sync_interval > 0:
                return self, tick(float(self.auto_sync_interval), AutoSyncTickMsg())
            return self, None

        # 7c. Auto-sync periodic tick
        if isinstance(msg, AutoSyncTickMsg):
            if self.auto_sync_interval <= 0:
                return self, None
            if (
                not self.is_syncing
                and not self.show_splash
                and not self.show_onboarding
                and any(acc.imap_password for acc in self.store.list_accounts(enabled_only=True))
            ):
                self._start_full_sync_state(
                    progress_text="Background auto-sync...",
                    status_text="⟳ Background auto-sync started...",
                )
                return self, self._sync_accounts_cmd
            return self, tick(float(self.auto_sync_interval), AutoSyncTickMsg())

        # Single folder sync completion
        if isinstance(msg, FolderSyncedMsg):
            done_key = (msg.account_id, "sync_folder", msg.folder)
            self._sync_completed_steps.add(done_key)
            self._sync_prioritized.discard(done_key)
            self._sync_in_flight = None
            self._last_folder_sync[(msg.account_id, msg.folder)] = time.time()
            self.sync_queue = [s for s in self.sync_queue if s != done_key]
            self.status_message = msg.message
            lvl = ToastLevel.WARNING if msg.message.startswith(("⚠", "Could not")) else ToastLevel.SUCCESS
            self._notify_toast(msg.message, level=lvl)
            self.refresh_data()
            if self.sync_queue:
                return self._schedule_next_sync_step(
                    total_synced=msg.synced_count,
                    total_folders=1 + len(self.sync_queue),
                    step_index=2,
                    total_steps=1 + len(self.sync_queue),
                )
            self._reset_sync_queue()
            self.is_syncing = False
            self._sync_spinner_active = False
            self.sync_progress_text = ""
            return self, None

        # 7b. More messages fetched
        if isinstance(msg, MoreMessagesFetchedMsg):
            self._sync_in_flight = None
            self.status_message = msg.message
            lvl = ToastLevel.WARNING if msg.message.startswith(("⚠", "Could not")) else ToastLevel.INFO
            self._notify_toast(msg.message, level=lvl)
            self.refresh_data()
            if self.sync_queue:
                return self._schedule_next_sync_step(step_index=1, total_steps=len(self.sync_queue))
            self._reset_sync_queue()
            self.is_syncing = False
            self._sync_spinner_active = False
            self.sync_progress_text = ""
            return self, None

        # 7d. Real-time IMAP PUSH event (RFC 2177 IDLE)
        if isinstance(msg, ImapPushEventMsg):
            if msg.new_messages > 0:
                self.status_message = f"⚡ Instant Push: {msg.new_messages} new message(s) in {msg.account_name}/{msg.folder}"
                self._notify_toast(self.status_message, level=ToastLevel.INFO)
                if self.desktop_notifications and is_notifiable_folder(msg.folder):
                    acc_obj = self.store.get_account(msg.account_id) if msg.account_id else None
                    acc_email = acc_obj.email if acc_obj else ""
                    if msg.newly_arrived_messages is not None:
                        raw_candidates = list(msg.newly_arrived_messages)
                    else:
                        raw_candidates = self.store.list_messages(
                            account_id=msg.account_id,
                            folder=msg.folder,
                            limit=min(5, msg.new_messages),
                        )
                    to_notify = filter_notifiable_messages(
                        raw_candidates,
                        folder_name=msg.folder,
                        account_email=acc_email,
                    )[:5]
                    if to_notify:
                        notify_new_messages(
                            to_notify,
                            account_name=msg.account_name,
                            folder_name=msg.folder,
                            sound=self.notification_sound,
                        )
                self.refresh_data()
            elif msg.event_type == "expunge":
                self.refresh_data()

            if self.imap_push_enabled:
                if msg.event_type == "not_supported":
                    return self, tick(120.0, AutoSyncTickMsg())
                return self, self._make_idle_push_cmd(account_id=msg.account_id if msg.account_id else None)
            return self, None

        # 8. Menu Bar Action Dispatch
        if isinstance(msg, MenuActionMsg):
            return self._execute_action(msg.action_id)

        # If menu bar dropdown is open, route keys & mouse to menu bar first
        if self.menu_bar.is_open:
            self.menu_bar, cmd = self.menu_bar.update(msg)
            if cmd is not None and callable(cmd):
                emitted = cmd()
                if isinstance(emitted, MenuActionMsg):
                    return self._execute_action(emitted.action_id)
            return self, None

        # 9. Mouse Interaction across Menu Bar & 3 Panes
        if isinstance(msg, MouseMsg):
            return self._handle_mouse(msg)

        # 10. Keyboard Shortcuts in 3-Pane Workspace
        if isinstance(msg, KeyMsg):
            return self._handle_key(msg)

        return self, None

    # ------------------------------------------------------------------
    # Keyboard & Mouse Handlers
    # ------------------------------------------------------------------

    def _handle_key(self, msg: KeyMsg) -> tuple[EspressoMailApp, Cmd | None]:
        k = str(msg.key)

        # Ignore any terminal APC/OSC/DCS control sequence remnants (e.g. alt+_, alt+\, alt+])
        if k in ("alt+_", "alt+\\", "alt+]"):
            return self, None

        # 1. Calendar RSVP shortcuts 1, 2, 3
        if k in ("1", "2", "3") and self.selected_message and self.active_modal is None:
            ev = find_calendar_event(self.selected_message)
            if ev and ev.method in ("REQUEST", "PUBLISH"):
                resp = {"1": "ACCEPTED", "2": "TENTATIVE", "3": "DECLINED"}[k]
                acc = self.store.get_account(self.selected_message.account_id) or (
                    self.store.list_accounts()[0] if self.store.list_accounts() else None
                )
                if acc:
                    self.active_modal = RSVPModal(
                        account=acc,
                        orig_message=self.selected_message,
                        event=ev,
                        theme=self.theme,
                        initial_response=resp,
                    )
                    return self, None

        # Reader pane inline PGP actions: [v] verify, [x] decrypt
        if self.focused_pane == "reader" and self.selected_message and self.active_modal is None:
            if k == "v" and self.selected_message.pgp_status in (PGPStatus.SIGNED_UNVERIFIED, PGPStatus.SIGNED_INVALID):
                if self.selected_message.pgp_raw_payload:
                    res = self.pgp.verify_message(self.selected_message.pgp_raw_payload)
                    self.selected_message.pgp_status = res.status
                    self.selected_message.pgp_signer = res.signer
                    self.selected_message.pgp_key_fingerprint = res.fingerprint
                    self.store.save_message(self.selected_message)
                    self.status_message = res.summary
                    lvl = ToastLevel.SUCCESS if res.ok else ToastLevel.WARNING
                    self._notify_toast(res.summary, level=lvl)
                    self._update_reader_viewport(force=True)
                    return self, None
                else:
                    self.status_message = tr("Active message does not contain an OpenPGP signature.")
                    self._notify_toast(self.status_message, level=ToastLevel.WARNING)
                    return self, None
            if k == "x" and self.selected_message.pgp_status == PGPStatus.ENCRYPTED:
                if self.selected_message.pgp_raw_payload and "BEGIN PGP MESSAGE" in self.selected_message.pgp_raw_payload:
                    res = self.pgp.decrypt_message(self.selected_message.pgp_raw_payload)
                    if res.ok:
                        self.selected_message.body_text = res.payload
                        self.selected_message.pgp_status = res.status
                        self.store.save_message(self.selected_message)
                        self.status_message = res.summary
                        self._notify_toast(res.summary, level=ToastLevel.SUCCESS)
                        self._update_reader_viewport(force=True)
                        return self, None
                    else:
                        self.status_message = res.summary
                        self._notify_toast(res.summary, level=ToastLevel.ERROR)
                        return self, None

        # 2. Configurable keymap resolution
        mapped_action = self.keymap.resolve_key(k, pane=self.focused_pane)
        if mapped_action:
            if mapped_action == "quit_app":
                self.active_modal = ConfirmExitModal(self.theme)
                return self, None
            if mapped_action == "open_menu":
                self.menu_bar.open_category(0)
                return self, None
            if mapped_action == "next_pane":
                panes = ["folders", "messages", "reader"]
                idx = panes.index(self.focused_pane)
                self.focused_pane = panes[(idx + 1) % len(panes)]
                return self, None
            if mapped_action == "prev_pane":
                panes = ["folders", "messages", "reader"]
                idx = panes.index(self.focused_pane)
                self.focused_pane = panes[(idx - 1) % len(panes)]
                return self, None
            return self._execute_action(mapped_action)

        # Pane focus cycling
        panes = ["folders", "messages", "reader"]
        if k == "tab":
            idx = panes.index(self.focused_pane)
            self.focused_pane = panes[(idx + 1) % len(panes)]
            return self, None
        if k == "shift+tab":
            idx = panes.index(self.focused_pane)
            self.focused_pane = panes[(idx - 1) % len(panes)]
            return self, None
        if k in ("left", "h") and self.focused_pane != "folders":
            idx = panes.index(self.focused_pane)
            self.focused_pane = panes[max(0, idx - 1)]
            return self, None

        if k == "T":
            nxt_theme = self.theme_engine.next_theme()
            self.store.set_setting("theme", nxt_theme.id)
            self._update_reader_viewport(force=True)
            self.status_message = f"Theme switched to {nxt_theme.name}."
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, None

        # Plugin global hotkeys (e.g. Ctrl+T for translation on selected email)
        if hasattr(self, "plugin_manager") and self.plugin_manager:
            plugin_keys = self.plugin_manager.get_keybindings()
            if k.lower() in plugin_keys:
                p_id, a_id = plugin_keys[k.lower()]
                return self._execute_action(a_id)

        # Pane-specific navigation
        if self.focused_pane == "folders":
            visible = self.folder_tree._flatten_visible()
            if 0 <= self.folder_cursor < len(visible):
                node, _, _, parent = visible[self.folder_cursor]
                row: FolderTreeRow | None = node.value
            else:
                node, parent, row = None, None, None

            if k in ("home", "g") and visible:
                self.folder_cursor = 0
                return self, None
            if k in ("end", "G") and visible:
                self.folder_cursor = len(visible) - 1
                return self, None
            if k in ("down", "j"):
                cmd = self._step_folder_cursor(1)
                return self, cmd
            if k in ("up", "k"):
                cmd = self._step_folder_cursor(-1)
                return self, cmd
            if k in ("left", "h"):
                if node is not None and row is not None:
                    if row.is_header:
                        if node.expanded:
                            self._toggle_account_collapse(row.account_id)
                        return self, None
                    if not node.is_leaf and node.expanded:
                        node.expanded = False
                        self._save_expanded_folders()
                        self.status_message = f"Collapsed '{row.label}'."
                    elif parent is not None:
                        for p_idx, (vis_node, _, _, _) in enumerate(visible):
                            if vis_node is parent:
                                self.folder_cursor = p_idx
                                break
                return self, None
            if k in ("right", "l"):
                if node is not None and row is not None:
                    if row.is_header:
                        if not node.expanded:
                            self._toggle_account_collapse(row.account_id)
                        return self, None
                    if not node.is_leaf and not node.expanded:
                        node.expanded = True
                        self._save_expanded_folders()
                        self.status_message = f"Expanded '{row.label}'."
                        return self, None
                self.focused_pane = "messages"
                return self, None
            if k in (" ", "space"):
                if node is not None and row is not None:
                    if row.is_header:
                        self._toggle_account_collapse(row.account_id)
                        return self, None
                    if not node.is_leaf:
                        node.expanded = not node.expanded
                        self._save_expanded_folders()
                        action_str = "Expanded" if node.expanded else "Collapsed"
                        self.status_message = f"{action_str} '{row.label}'."
                        return self, None
                cmd = self._activate_selected_folder()
                return self, cmd
            if k == "enter":
                if node is not None and row is not None:
                    if row.is_header:
                        self._toggle_account_collapse(row.account_id)
                        return self, None
                    if not node.is_leaf and not row.selectable_mailbox:
                        node.expanded = not node.expanded
                        self._save_expanded_folders()
                        action_str = "Expanded" if node.expanded else "Collapsed"
                        self.status_message = f"{action_str} '{row.label}'."
                        return self, None
                    if not node.is_leaf and not node.expanded:
                        node.expanded = True
                        self._save_expanded_folders()
                cmd = self._activate_selected_folder()
                self.focused_pane = "messages"
                return self, cmd
            return self, None

        if self.focused_pane == "messages":
            if k in ("down", "j") and self.message_rows:
                if self.message_cursor >= len(self.message_rows) - 1:
                    self.status_message = "Reached end of messages. Press 'M' to fetch older messages from server."
                    return self, None
                else:
                    self.message_cursor += 1
                    cmd = self._on_message_selection_changed()
                    return self, cmd
            elif k in ("up", "k") and self.message_rows:
                self.message_cursor = max(0, self.message_cursor - 1)
                cmd = self._on_message_selection_changed()
                return self, cmd
            elif k in ("home", "g") and self.message_rows:
                self.message_cursor = 0
                cmd = self._on_message_selection_changed()
                return self, cmd
            elif k in ("end", "G") and self.message_rows:
                self.message_cursor = len(self.message_rows) - 1
                cmd = self._on_message_selection_changed()
                return self, cmd
            elif k == "x" and self.message_rows:
                m = self.selected_message
                if m:
                    if m.id in self.selected_message_ids:
                        self.selected_message_ids.remove(m.id)
                        self.status_message = f"Deselected '{m.subject[:30]}' ({len(self.selected_message_ids)} selected)."
                    else:
                        self.selected_message_ids.add(m.id)
                        self.status_message = f"Selected '{m.subject[:30]}' ({len(self.selected_message_ids)} selected). Press 'e' to archive or 'd' to trash."
                    if self.message_cursor < len(self.message_rows) - 1:
                        self.message_cursor += 1
                        cmd = self._on_message_selection_changed(mark_read=False)
                        return self, cmd
                return self, None
            elif k in ("enter", " ", "space", "l", "right"):
                m = self.selected_message
                if m and m.is_draft:
                    return self._open_draft_in_composer(m)
                cmd = self._on_message_selection_changed(mark_read=True)
                self.focused_pane = "reader"
                return self, cmd
            return self, None

        if self.focused_pane == "reader":
            if k in ("y", "Y"):
                return self._execute_action("copy_message")
            if hasattr(self, "plugin_manager") and self.plugin_manager:
                plugin_keys = self.plugin_manager.get_keybindings()
                if k.lower() in plugin_keys:
                    p_id, a_id = plugin_keys[k.lower()]
                    return self._execute_action(a_id)
                for pill in self.plugin_manager.get_reader_actions(self.selected_message):
                    if pill.shortcut and pill.shortcut.lower() == k.lower():
                        return self._execute_action(pill.action_id)
            self.reader_viewport, cmd = self.reader_viewport.update(msg)
            return self, cmd

        return self, None

    def _toggle_folder_expand(self, row: FolderTreeRow) -> None:
        if not row.tree_key:
            return
        visible = self.folder_tree._flatten_visible()
        for node, _, _, _ in visible:
            r = node.value
            if r is not None and r.tree_key and r.tree_key == row.tree_key:
                node.expanded = not node.expanded
                self._save_expanded_folders()
                action_str = "Expanded" if node.expanded else "Collapsed"
                self.status_message = f"{action_str} '{row.label}'."
                return

    def _handle_mouse(self, msg: MouseMsg) -> tuple[EspressoMailApp, Cmd | None]:
        # Top menu bar row (y == 0)
        if msg.y == 0 and msg.action == MouseAction.PRESS and msg.button == MouseButton.LEFT:
            self.menu_bar, cmd = self.menu_bar.update(msg)
            return self, cmd

        folder_w, list_w, _ = self._pane_widths()
        split_x_1 = folder_w
        split_x_2 = folder_w + list_w
        body_y = msg.y - 2  # Account for menu bar (1) + top pane border (1)

        # 1. Splitter Drag & Double-Click interactions
        if (
            msg.action == MouseAction.PRESS
            and msg.button == MouseButton.LEFT
            and 1 <= msg.y < self.height - 1
        ):
            if abs(msg.x - split_x_1) <= 1:
                self.splitter_dragging = 1
                self._apply_folder_splitter_move(msg.x)
                return self, None
            if abs(msg.x - split_x_2) <= 1:
                self.splitter_dragging = 2
                self._apply_splitter_move(msg.x)
                return self, None

        if msg.action == MouseAction.MOTION:
            if self.splitter_dragging == 1:
                self._apply_folder_splitter_move(msg.x)
                return self, None
            if self.splitter_dragging == 2:
                self._apply_splitter_move(msg.x)
                return self, None
            return self, None

        if msg.action == MouseAction.RELEASE:
            if self.splitter_dragging == 1:
                self.splitter_dragging = 0
                if self.custom_folder_w is not None:
                    self.store.set_setting("custom_folder_w", str(self.custom_folder_w))
                    self.status_message = (
                        f"Splitter resized: folder list width = {self.custom_folder_w} cols."
                    )
                return self, None
            if self.splitter_dragging == 2:
                self.splitter_dragging = 0
                if self.custom_list_w is not None:
                    self.store.set_setting("custom_list_w", str(self.custom_list_w))
                    self.status_message = (
                        f"Splitter resized: message list width = {self.custom_list_w} cols."
                    )
                return self, None
            return self, None

        if (
            msg.action == MouseAction.DOUBLE_CLICK
            and 1 <= msg.y < self.height - 1
        ):
            if abs(msg.x - split_x_1) <= 1:
                self.splitter_dragging = 0
                self.custom_folder_w = None
                self.store.set_setting("custom_folder_w", "")
                self._update_reader_viewport(force=True)
                self.status_message = "Folder list splitter reset to default responsive width."
                return self, None
            if abs(msg.x - split_x_2) <= 1:
                self.splitter_dragging = 0
                self.custom_list_w = None
                self.store.set_setting("custom_list_w", "")
                self._update_reader_viewport(force=True)
                self.status_message = "Message list splitter reset to default responsive width."
                return self, None

        if msg.action == MouseAction.PRESS and msg.button == MouseButton.LEFT:
            self.splitter_dragging = 0

        # Determine which pane the mouse is over
        if msg.x < folder_w:
            target_pane = "folders"
        elif msg.x < folder_w + list_w:
            target_pane = "messages"
        else:
            target_pane = "reader"

        if msg.button in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN):
            delta = -1 if msg.button == MouseButton.WHEEL_UP else 1
            if target_pane == "folders":
                cmd = self._step_folder_cursor(delta)
                return self, cmd
            elif target_pane == "messages" and self.message_rows:
                self.message_cursor = max(0, min(len(self.message_rows) - 1, self.message_cursor + delta))
                cmd = self._on_message_selection_changed()
                return self, cmd
            else:
                self.reader_viewport, _ = self.reader_viewport.update(msg)
            return self, None

        if msg.action in (MouseAction.PRESS, MouseAction.DOUBLE_CLICK) and msg.button == MouseButton.LEFT:
            self.focused_pane = target_pane
            if target_pane == "folders":
                clicked_idx = self.folder_scroll + body_y
                visible = self.folder_tree._flatten_visible()
                if 0 <= clicked_idx < len(visible):
                    self.folder_cursor = clicked_idx
                    node = visible[clicked_idx][0]
                    clicked_row: FolderTreeRow | None = node.value
                    if clicked_row is not None:
                        if clicked_row.is_header:
                            if msg.action == MouseAction.PRESS:
                                self._toggle_account_collapse(clicked_row.account_id)
                        elif not node.is_leaf and (
                            not clicked_row.selectable_mailbox or msg.x <= 8 + clicked_row.depth * 4
                        ):
                            if msg.action == MouseAction.PRESS:
                                self._toggle_folder_expand(clicked_row)
                        else:
                            cmd = self._activate_selected_folder()
                            if msg.action == MouseAction.DOUBLE_CLICK:
                                self.focused_pane = "messages"
                            return self, cmd
            elif target_pane == "messages":
                if body_y >= 0:
                    clicked_idx = self.message_scroll + (body_y // 2)
                    if 0 <= clicked_idx < len(self.message_rows):
                        self.message_cursor = clicked_idx
                        cmd = self._on_message_selection_changed()
                        return self, cmd
            elif target_pane == "reader":
                if body_y >= 0:
                    line_idx = self.reader_viewport.y_offset + body_y
                    all_lines = self.reader_viewport.lines
                    if 0 <= line_idx < len(all_lines):
                        clicked_line = all_lines[line_idx]
                        if "[1] Accept" in clicked_line and self.selected_message:
                            ev = find_calendar_event(self.selected_message)
                            if ev:
                                acc = self.store.get_account(self.selected_message.account_id) or (
                                    self.store.list_accounts()[0] if self.store.list_accounts() else None
                                )
                                if acc:
                                    reader_x = msg.x - (folder_w + list_w)
                                    if reader_x < 22:
                                        resp = "ACCEPTED"
                                    elif reader_x < 38:
                                        resp = "TENTATIVE"
                                    else:
                                        resp = "DECLINED"
                                    self.active_modal = RSVPModal(
                                        account=acc,
                                        orig_message=self.selected_message,
                                        event=ev,
                                        theme=self.theme,
                                        initial_response=resp,
                                    )
                                    return self, None
                        osc_match = re.search(r"\x1b\]8;;(https?://[^\x1b]+|mailto:[^\x1b]+)\x1b\\", clicked_line)
                        raw_match = re.search(r"(https?://[^\s<>\"']+|mailto:[^\s<>\"']+)", clicked_line)
                        url_to_open = osc_match.group(1) if osc_match else (raw_match.group(1) if raw_match else None)
                        if url_to_open:
                            try:
                                import webbrowser
                                webbrowser.open(url_to_open)
                                self.status_message = f"Opening link: {url_to_open}"
                            except Exception as exc:
                                self.status_message = f"Failed to open link: {exc}"
                            return self, None
            return self, None

        return self, None

    def _step_folder_cursor(self, direction: int) -> Cmd | None:
        visible = self.folder_tree._flatten_visible()
        if not visible:
            return None
        self.folder_cursor = (self.folder_cursor + direction) % len(visible)
        node = visible[self.folder_cursor][0]
        row: FolderTreeRow | None = node.value
        if row:
            if row.is_header:
                state_str = "unfolded" if node.expanded else "folded"
                self.status_message = f"Account '{row.label}' ({state_str} — Space/Enter to toggle)"
                return None
            elif row.selectable_mailbox:
                return self._activate_selected_folder()
            else:
                self.status_message = (
                    f"Folder group '{row.label}' ({row.total_count} messages — Space/Enter to toggle)"
                )
        return None

    def _make_single_folder_sync_cmd(self, acc: AccountConfig, folder_name: str) -> Cmd:
        folder_display = format_folder_display(folder_name) or folder_name

        def _runner() -> Msg:
            try:
                client = IMAPClient(acc, timeout=20.0)
                client.connect()
                try:
                    count = client.sync_single_folder(
                        self.store,
                        folder_name=folder_name,
                        limit=self.fetch_batch_size,
                    )
                    return MoreMessagesFetchedMsg(
                        account_id=acc.id,
                        folder=folder_name,
                        fetched_count=count,
                        message=f"Synced folder {folder_display} ({count} new messages)",
                    )
                finally:
                    client.disconnect()
            except Exception as exc:
                return MoreMessagesFetchedMsg(
                    account_id=acc.id,
                    folder=folder_name,
                    fetched_count=0,
                    message=f"Could not sync {folder_display}: {exc}",
                )

        return _runner

    def _activate_selected_folder(self) -> Cmd | None:
        if 0 <= self.folder_cursor < len(self.folder_rows):
            row = self.folder_rows[self.folder_cursor]
            if not row.is_header and row.selectable_mailbox:
                self.unread_only_filter = False
                self.active_account_id = row.account_id
                self.active_folder = row.folder_name
                self.message_cursor = 0
                self.message_scroll = 0
                self._rebuild_message_rows(preserve_cursor=False)
                cmd = self._on_message_selection_changed()
                path_label = (
                    row.label
                    if row.account_id == "*"
                    else " / ".join(split_folder_hierarchy(row.folder_name))
                )
                self.status_message = f"Opened {path_label} ({len(self.message_rows)} items)"
                if self.is_syncing:
                    if self._prioritize_folder_sync(row.account_id, row.folder_name):
                        self.status_message = (
                            f"Opened {path_label} ({len(self.message_rows)} items) — prioritized in sync queue"
                        )
                    return cmd
                if row.account_id != "*" and not row.subscribed:
                    acc = self.store.get_account(row.account_id)
                    if acc and acc.imap_password:
                        now = time.time()
                        last_sync = self._last_folder_sync.get((row.account_id, row.folder_name), 0.0)
                        if now - last_sync > 60.0:
                            self._last_folder_sync[(row.account_id, row.folder_name)] = now
                            self.status_message = f"Opened {path_label} (unsubscribed — syncing now...)"
                            logger.info("Triggering on-demand sync for unsubscribed folder: %s/%s", row.account_id, row.folder_name)
                            sync_cmd = self._make_single_folder_sync_cmd(acc, row.folder_name)
                            if cmd is not None:
                                def _combined_cmd() -> Msg:
                                    c_res = cmd() if callable(cmd) else None
                                    s_res = sync_cmd() if callable(sync_cmd) else None
                                    return s_res or c_res

                                return _combined_cmd
                            return sync_cmd
                        else:
                            self.status_message = f"Opened {path_label} (unsubscribed — cached)"
                return cmd
        return None

    def _get_pending_image_urls(self, msg: EmailMessage | None) -> list[str]:
        """Extract remote image URLs from message HTML body that are not yet cached in memory."""
        if not msg or not msg.body_html or self.image_renderer.backend == ImageRenderBackend.OFF:
            return []
        images = extract_html_images(msg.body_html)
        urls: list[str] = []
        for src, _ in images:
            clean = re.sub(r"[\r\n\t]+", "", (src or "").strip())
            if clean.startswith("//"):
                clean = "https:" + clean
            if clean.lower().startswith(("http://", "https://")):
                if clean not in _REMOTE_IMAGE_CACHE:
                    urls.append(clean)
        return urls

    def _load_message_images_cmd(self, message_id: str, urls: list[str]) -> Cmd:
        """Create a background TEA command to download remote image bytes into _REMOTE_IMAGE_CACHE."""
        def _worker() -> Msg:
            loaded: list[str] = []
            for u in urls:
                if u not in _REMOTE_IMAGE_CACHE:
                    data = _fetch_remote_image_bytes(u)
                    _REMOTE_IMAGE_CACHE[u] = data
                    if data:
                        loaded.append(u)
            return MessageImagesLoadedMsg(message_id=message_id, loaded_urls=tuple(loaded))

        return _worker

    def _make_flag_sync_cmd(
        self, account_id: str, folder: str, uid: int, flag: str, enable: bool
    ) -> Cmd | None:
        r"""Create a background TEA command to sync an IMAP flag (\Seen or \Flagged) to the remote server."""
        if not account_id or account_id == "*" or uid <= 0:
            return None
        acc = self.store.get_account(account_id)
        if not acc or not acc.imap_password:
            return None

        def _runner() -> Msg:
            try:
                ok = False
                with IMAPClient(acc, timeout=15.0) as client:
                    ok = client.set_flag(folder, uid, flag, enable)
                    if not ok:
                        logger.warning("IMAP server did not confirm flag %s for UID %s in '%s'", flag, uid, folder)
                return FlagSyncedMsg(
                    account_id=account_id,
                    folder=folder,
                    uid=uid,
                    flag=flag,
                    enabled=enable,
                    success=bool(ok),
                    error="" if ok else f"Server rejected flag update ({flag})",
                )
            except Exception as exc:
                logger.error(
                    "Failed to sync flag %s (enable=%s) for %s/%s UID %s: %s",
                    flag, enable, account_id, folder, uid, exc, exc_info=True,
                )
                return FlagSyncedMsg(
                    account_id=account_id,
                    folder=folder,
                    uid=uid,
                    flag=flag,
                    enabled=enable,
                    success=False,
                    error=str(exc),
                )

        return _runner

    def _make_move_msg_cmd(
        self, account_id: str, source_folder: str, uid: int, target_folder: str
    ) -> Cmd | None:
        """Create a background TEA command to move an email UID on the remote IMAP server."""
        if not account_id or account_id == "*" or uid <= 0 or not source_folder:
            return None
        acc = self.store.get_account(account_id)
        if not acc or not acc.imap_password:
            return None

        def _runner() -> Msg | None:
            try:
                with IMAPClient(acc, timeout=15.0) as client:
                    client.move_message(source_folder, uid, target_folder)
            except Exception as exc:
                logger.error("Failed to move remote IMAP message %s to %s: %s", uid, target_folder, exc)
            return None

        return _runner

    def _make_delete_msg_cmd(
        self, account_id: str, folder: str, uid: int
    ) -> Cmd | None:
        """Create a background TEA command to delete an email UID on the remote IMAP server."""
        if not account_id or account_id == "*" or uid <= 0 or not folder:
            return None
        acc = self.store.get_account(account_id)
        if not acc or not acc.imap_password:
            return None

        def _runner() -> Msg | None:
            try:
                with IMAPClient(acc, timeout=15.0) as client:
                    client.delete_message(folder, uid)
            except Exception as exc:
                logger.error("Failed to delete remote IMAP message %s from %s: %s", uid, folder, exc)
            return None

        return _runner

    def _decrement_folder_unread(self, account_id: str, folder_name: str, is_starred: bool = False) -> None:
        """Fast in-memory decrement of folder and unified unread counts when a message is read."""
        if not hasattr(self, "folder_tree"):
            return

        def _update_node(node: TreeNode) -> None:
            r = node.value
            if r and isinstance(r, FolderTreeRow):
                if r.account_id == account_id and r.folder_name == folder_name:
                    node.value = replace(r, unread_count=max(0, r.unread_count - 1))
                elif r.account_id == "*":
                    if r.folder_name == "All Unread":
                        node.value = replace(
                            r,
                            unread_count=max(0, r.unread_count - 1),
                            total_count=max(0, r.total_count - 1),
                        )
                    elif r.folder_name == "INBOX" and folder_name.upper() == "INBOX":
                        node.value = replace(r, unread_count=max(0, r.unread_count - 1))
                    elif r.folder_name == "Starred" and is_starred:
                        node.value = replace(r, unread_count=max(0, r.unread_count - 1))
            for child in node.children:
                _update_node(child)

        for top in self.folder_tree.nodes:
            _update_node(top)

    def _on_message_selection_changed(self, mark_read: bool = True) -> Cmd | None:
        m = self.selected_message
        sync_cmd = None
        if mark_read and m and not m.is_read:
            self.store.mark_read(m.id, True)
            m.is_read = True
            self._decrement_folder_unread(m.account_id, m.folder, m.is_starred)
            sync_cmd = self._make_flag_sync_cmd(m.account_id, m.folder, m.uid, r"\Seen", True)
        self._update_reader_viewport(force=False)
        if m:
            pending = self._get_pending_image_urls(m)
            if pending:
                img_cmd = self._load_message_images_cmd(m.id, pending)
                if sync_cmd is not None:
                    def _combined() -> Msg:
                        sync_cmd()
                        return img_cmd()
                    return _combined
                return img_cmd
        return sync_cmd

    # ------------------------------------------------------------------
    # Application Actions
    # ------------------------------------------------------------------

    def _execute_action(self, action_id: str) -> tuple[EspressoMailApp, Cmd | None]:
        if action_id == "quit_app":
            self.active_modal = ConfirmExitModal(self.theme)
            return self, None

        if action_id == "replay_splash":
            self.show_splash = True
            self.splash = SplashScreen(self.theme)
            return self, self.splash.init()

        if action_id == "show_shortcuts":
            self.active_modal = HelpModal(self.theme, keymap=self.keymap)
            return self, None

        if action_id == "select_message_toggle":
            if self.message_rows:
                m = self.selected_message
                if m:
                    if m.id in self.selected_message_ids:
                        self.selected_message_ids.remove(m.id)
                        self.status_message = f"Deselected '{m.subject[:30]}' ({len(self.selected_message_ids)} selected)."
                    else:
                        self.selected_message_ids.add(m.id)
                        self.status_message = f"Selected '{m.subject[:30]}' ({len(self.selected_message_ids)} selected). Press 'e' to archive or 'd' to trash."
                    if self.message_cursor < len(self.message_rows) - 1:
                        self.message_cursor += 1
                        cmd = self._on_message_selection_changed(mark_read=False)
                        return self, cmd
            return self, None

        if action_id == "command_palette":
            self.command_palette.is_open = True
            return self, None

        if action_id in ("fuzzy_search", "remote_search"):
            self.active_modal = SearchModal(self.store, self.theme)
            return self, None

        if action_id == "address_book":
            self.active_modal = AddressBookModal(self.store, self.theme)
            return self, None

        if action_id == "copy_message":
            m = self.selected_message
            if m:
                from espresso.utils import copy_to_clipboard

                text_to_copy = m.body_text or m.snippet or m.subject
                copied = copy_to_clipboard(text_to_copy)
                msg_str = (
                    tr("Message body copied to clipboard.")
                    if copied
                    else tr("Failed to copy to clipboard.")
                )
                self.status_message = msg_str
                self._notify_toast(
                    msg_str,
                    level=ToastLevel.SUCCESS if copied else ToastLevel.WARNING,
                )
            else:
                self.status_message = tr("No message selected to copy.")
            return self, None

        if action_id == "test_notification":
            sent = send_desktop_notification(
                title="EspressoMail Test Notification",
                body="Desktop notifications are configured and functioning correctly!",
                sound=self.notification_sound,
            )
            if sent:
                self.status_message = "✔ Test desktop notification dispatched."
                self._notify_toast("Test desktop notification dispatched", level=ToastLevel.SUCCESS)
            else:
                self.status_message = "⚠ Could not send desktop notification (daemon or tool not found)."
                self._notify_toast("Could not send desktop notification", level=ToastLevel.WARNING)
            return self, None

        if action_id == "sieve_filters":
            self.active_modal = SieveModal(self.store, self.theme, self.active_account_id)
            return self, None

        if action_id == "pgp_manager":
            self.active_modal = PGPModal(
                self.pgp,
                self.store,
                self.theme,
                active_message=self.selected_message,
            )
            return self, None

        if action_id == "account_settings":
            self.active_modal = AccountSettingsModal(
                store=self.store,
                theme=self.theme,
                active_account_id=self.active_account_id,
                credential_validator=self.credential_validator,
            )
            return self, None

        if action_id == "preferences":
            self.active_modal = PreferencesModal(
                store=self.store,
                current_theme=self.theme,
                download_dir=self.download_dir,
                current_image_backend=self.image_renderer.backend.value,
                threading_enabled=self.threading_enabled,
                show_raw_headers=self.show_raw_headers,
                icon_mode=self.icon_mode,
                language=self.language,
                plugin_manager=self.plugin_manager,
            )
            return self, None

        if action_id == "new_account":
            self.show_onboarding = True
            self.onboarding_skipped = False
            self.onboarding = OnboardingWizard(
                self.theme,
                allow_cancel=True,
                credential_validator=self.credential_validator,
                store=self.store,
            )
            return self, None

        if action_id == "unified_inbox":
            self.unread_only_filter = False
            self.active_account_id = "*"
            self.active_folder = "INBOX"
            self.message_cursor = 0
            self.refresh_data()
            self.status_message = "Switched to Unified Inbox (all accounts)."
            self._notify_toast("Switched to Unified Inbox", level=ToastLevel.INFO)
            return self, None

        if action_id == "toggle_unread_filter":
            self.unread_only_filter = not self.unread_only_filter
            self._rebuild_message_rows()
            self.message_cursor = 0
            self.message_scroll = 0
            cmd = self._on_message_selection_changed(mark_read=False)
            folder_label = format_folder_display(self.active_folder) or "current folder"
            if self.unread_only_filter:
                self.status_message = f"Showing unread only in '{folder_label}' ({len(self.message_rows)} unread — Ctrl+U to clear)"
            else:
                self.status_message = f"Showing all messages in '{folder_label}' ({len(self.message_rows)} total)"
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, cmd

        if action_id == "toggle_threading":
            self.threading_enabled = not self.threading_enabled
            self.store.set_setting("threading", "1" if self.threading_enabled else "0")
            self.refresh_data()
            state_str = "enabled" if self.threading_enabled else "disabled"
            self.status_message = f"Conversation threading {state_str}."
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, None

        if action_id == "cycle_image_mode":
            new_mode = self.image_renderer.cycle_backend()
            self.store.set_setting("image_backend", new_mode.value)
            self._update_reader_viewport(force=True)
            self.status_message = f"Terminal image renderer set to: {self.image_renderer.label}"
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, None

        if action_id == "toggle_headers":
            self.show_raw_headers = not self.show_raw_headers
            self._update_reader_viewport(force=True)
            self.status_message = (
                "Showing raw RFC 5322 headers." if self.show_raw_headers else "Hiding raw RFC 5322 headers."
            )
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, None

        if action_id == "widen_folder_list":
            total_w = max(80, self.width)
            folder_w, list_w, _ = self._pane_widths()
            min_reader_w = 26
            max_folder_w = max(16, total_w - list_w - min_reader_w)
            new_folder_w = min(max_folder_w, folder_w + 2)
            self.custom_folder_w = new_folder_w
            self.store.set_setting("custom_folder_w", str(self.custom_folder_w))
            self._update_reader_viewport(force=True)
            self.status_message = f"Splitter moved: folder list widened to {new_folder_w} cols (space taken from reader)."
            return self, None

        if action_id == "narrow_folder_list":
            folder_w, _, _ = self._pane_widths()
            min_folder_w = 16
            new_folder_w = max(min_folder_w, folder_w - 2)
            self.custom_folder_w = new_folder_w
            self.store.set_setting("custom_folder_w", str(self.custom_folder_w))
            self._update_reader_viewport(force=True)
            self.status_message = f"Splitter moved: folder list narrowed to {new_folder_w} cols (space given to reader)."
            return self, None

        if action_id == "expand_reader":
            folder_w, list_w, _ = self._pane_widths()
            min_list_w = 24
            new_list_w = max(min_list_w, list_w - 3)
            self.custom_list_w = new_list_w
            self.store.set_setting("custom_list_w", str(self.custom_list_w))
            self._update_reader_viewport(force=True)
            _, _, new_reader_w = self._pane_widths()
            self.status_message = f"Splitter moved: reading pane expanded to {new_reader_w} cols ([ / ] to adjust)."
            return self, None

        if action_id == "expand_list":
            total_w = max(80, self.width)
            folder_w, list_w, _ = self._pane_widths()
            min_list_w = 24
            min_reader_w = 24
            max_list_w = max(min_list_w, total_w - folder_w - min_reader_w)
            new_list_w = min(max_list_w, list_w + 3)
            self.custom_list_w = new_list_w
            self.store.set_setting("custom_list_w", str(self.custom_list_w))
            self._update_reader_viewport(force=True)
            self.status_message = f"Splitter moved: message list expanded to {new_list_w} cols ([ / ] to adjust)."
            return self, None

        if action_id == "reset_splitter":
            self.custom_list_w = None
            self.custom_folder_w = None
            self.store.set_setting("custom_list_w", "")
            self.store.set_setting("custom_folder_w", "")
            self._update_reader_viewport(force=True)
            self.status_message = "Splitters reset to default responsive widths."
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, None

        if action_id == "compose":
            self.active_modal = ComposeModal(
                accounts=self.store.list_accounts(),
                contacts=self.store.list_contacts(),
                theme=self.theme,
                active_account_id=self.active_account_id,
                external_editor=self.external_editor,
                plugin_manager=self.plugin_manager,
            )
            return self, None

        if action_id in ("reply", "reply_all", "forward"):
            m = self.selected_message
            if not m:
                self.status_message = "No message selected."
                self._notify_toast("No message selected", level=ToastLevel.WARNING)
                return self, None
            return self._open_reply_or_forward(m, mode=action_id)

        if action_id == "rsvp_calendar":
            m = self.selected_message
            if not m:
                self.status_message = "No message selected."
                self._notify_toast("No message selected", level=ToastLevel.WARNING)
                return self, None
            ev = find_calendar_event(m)
            if not ev:
                self.status_message = "Selected message does not contain a calendar invitation."
                self._notify_toast(self.status_message, level=ToastLevel.WARNING)
                return self, None
            acc = self.store.get_account(m.account_id) or (
                self.store.list_accounts()[0] if self.store.list_accounts() else None
            )
            if not acc:
                self.status_message = "No configured account found."
                self._notify_toast(self.status_message, level=ToastLevel.WARNING)
                return self, None
            self.active_modal = RSVPModal(
                account=acc,
                orig_message=m,
                event=ev,
                theme=self.theme,
                initial_response="ACCEPTED",
            )
            return self, None

        if action_id == "toggle_star":
            m = self.selected_message
            if m:
                new_star = self.store.toggle_star(m.id)
                m.is_starred = new_star
                self.refresh_data()
                self.status_message = "★ Starred message." if new_star else "Removed star."
                self._notify_toast(self.status_message, level=ToastLevel.INFO)
                cmd = self._make_flag_sync_cmd(m.account_id, m.folder, m.uid, r"\Flagged", new_star)
                return self, cmd
            return self, None

        if action_id == "add_sender_contact":
            m = self.selected_message
            if not m or not m.sender_email:
                self.status_message = "No message selected or sender has no email."
                self._notify_toast(self.status_message, level=ToastLevel.WARNING)
                return self, None
            existing = self.store.get_contact_by_email(m.sender_email)
            if existing:
                if m.sender_name and not existing.name:
                    existing.name = m.sender_name
                existing.frequency += 1
                self.store.save_contact(existing)
                self.status_message = f"Updated contact: {existing.formatted}"
                self._notify_toast(self.status_message, level=ToastLevel.SUCCESS)
            else:
                new_contact = Contact(
                    id=f"contact:{uuid.uuid4().hex[:10]}",
                    name=m.sender_name or m.sender_email.split("@")[0],
                    email=m.sender_email,
                    frequency=1,
                )
                self.store.save_contact(new_contact)
                self.status_message = f"Added contact: {new_contact.formatted}"
                self._notify_toast(self.status_message, level=ToastLevel.SUCCESS)
            return self, None

        if action_id == "toggle_folder_subscription":
            if 0 <= self.folder_cursor < len(self.folder_rows):
                row = self.folder_rows[self.folder_cursor]
                if row.account_id != "*" and not row.is_header:
                    new_sub = self.store.toggle_folder_subscription(row.account_id, row.folder_name)
                    self.refresh_data()
                    state_str = "Subscribed to" if new_sub else "Unsubscribed from"
                    self.status_message = f"{state_str} '{row.label}'"
                    self._notify_toast(self.status_message, level=ToastLevel.INFO)
                    acc = self.store.get_account(row.account_id)
                    if acc and acc.imap_password:
                        target_folder = row.folder_name
                        def _sync_sub_remote() -> Msg | None:
                            try:
                                with IMAPClient(acc, timeout=15.0) as client:
                                    if new_sub:
                                        client.subscribe_folder(target_folder)
                                    else:
                                        client.unsubscribe_folder(target_folder)
                                logger.info(
                                    "Synced IMAP %s for %s/%s",
                                    "SUBSCRIBE" if new_sub else "UNSUBSCRIBE",
                                    acc.id, target_folder,
                                )
                            except Exception as exc:
                                logger.warning("Could not sync subscription state to IMAP: %s", exc)
                            return None
                        return self, _sync_sub_remote
                    return self, None
                else:
                    self.status_message = "Cannot toggle subscription for this item."
                    self._notify_toast(self.status_message, level=ToastLevel.WARNING)
            return self, None

        if action_id == "toggle_read":
            if self.selected_message_ids:
                targets = [self.store.get_message(mid) for mid in list(self.selected_message_ids)]
                valid_targets = [t for t in targets if t is not None]
                self.selected_message_ids.clear()
            else:
                m = self.selected_message
                valid_targets = [m] if m else []

            if valid_targets:
                new_read = any(not t.is_read for t in valid_targets)
                cmds: list[Cmd] = []
                for t in valid_targets:
                    self.store.mark_read(t.id, new_read)
                    t.is_read = new_read
                    cmd = self._make_flag_sync_cmd(t.account_id, t.folder, t.uid, r"\Seen", new_read)
                    if cmd is not None:
                        cmds.append(cmd)
                self.refresh_data()
                if len(valid_targets) == 1:
                    self.status_message = "Marked as read." if new_read else "Marked as unread."
                else:
                    state_txt = "read" if new_read else "unread"
                    self.status_message = f"Marked {len(valid_targets)} messages as {state_txt}."
                self._notify_toast(self.status_message, level=ToastLevel.INFO)
                return self, batch(*cmds) if cmds else None
            return self, None

        if action_id == "archive_msg":
            if self.selected_message_ids:
                targets = [self.store.get_message(mid) for mid in list(self.selected_message_ids)]
                valid_targets = [m for m in targets if m is not None]
                self.selected_message_ids.clear()
            else:
                m = self.selected_message
                valid_targets = [m] if m else []

            if valid_targets:
                cmds: list[Cmd] = []
                for m in valid_targets:
                    src = m.folder
                    tgt = self.store.archive_message(m.id)
                    cmd = self._make_move_msg_cmd(m.account_id, src, m.uid, tgt)
                    if cmd is not None:
                        cmds.append(cmd)
                self.refresh_data()
                remaining = len(self.message_rows)
                if len(valid_targets) == 1:
                    m = valid_targets[0]
                    subj = m.subject[:32] if m.subject else "(no subject)"
                    msg_text = f"Archived '{subj}'. Inbox zero!" if remaining == 0 else f"Archived '{subj}' ({remaining} remaining)."
                else:
                    msg_text = f"Archived {len(valid_targets)} messages. Inbox zero!" if remaining == 0 else f"Archived {len(valid_targets)} messages ({remaining} remaining)."
                self.status_message = msg_text
                self._notify_toast(msg_text, level=ToastLevel.INFO)
                adv_cmd = self._on_message_selection_changed(mark_read=True)
                if adv_cmd is not None:
                    cmds.append(adv_cmd)
                return self, batch(*cmds) if cmds else None
            return self, None

        if action_id == "trash_msg":
            if self.selected_message_ids:
                targets = [self.store.get_message(mid) for mid in list(self.selected_message_ids)]
                valid_targets = [m for m in targets if m is not None]
                self.selected_message_ids.clear()
            else:
                m = self.selected_message
                valid_targets = [m] if m else []

            if valid_targets:
                cmds: list[Cmd] = []
                for m in valid_targets:
                    src = m.folder
                    if m.is_trashed or m.folder.lower() == "trash":
                        self.store.delete_message_permanently(m.id)
                        cmd = self._make_delete_msg_cmd(m.account_id, src, m.uid)
                    else:
                        self.store.move_to_trash(m.id)
                        cmd = self._make_move_msg_cmd(m.account_id, src, m.uid, "Trash")
                    if cmd is not None:
                        cmds.append(cmd)
                self.refresh_data()
                remaining = len(self.message_rows)
                if len(valid_targets) == 1:
                    m = valid_targets[0]
                    subj = m.subject[:32] if m.subject else "(no subject)"
                    msg_text = f"Moved '{subj}' to Trash. Inbox zero!" if remaining == 0 else f"Moved '{subj}' to Trash ({remaining} remaining)."
                else:
                    msg_text = f"Moved {len(valid_targets)} messages to Trash. Inbox zero!" if remaining == 0 else f"Moved {len(valid_targets)} messages to Trash ({remaining} remaining)."
                self.status_message = msg_text
                self._notify_toast(msg_text, level=ToastLevel.INFO)
                adv_cmd = self._on_message_selection_changed(mark_read=True)
                if adv_cmd is not None:
                    cmds.append(adv_cmd)
                return self, batch(*cmds) if cmds else None
            return self, None

        if action_id == "spam_msg":
            if self.selected_message_ids:
                targets = [self.store.get_message(mid) for mid in list(self.selected_message_ids)]
                valid_targets = [m for m in targets if m is not None]
                self.selected_message_ids.clear()
            else:
                m = self.selected_message
                valid_targets = [m] if m else []

            if valid_targets:
                cmds: list[Cmd] = []
                for m in valid_targets:
                    src = m.folder
                    tgt = self.store.move_to_spam(m.id)
                    cmd = self._make_move_msg_cmd(m.account_id, src, m.uid, tgt)
                    if cmd is not None:
                        cmds.append(cmd)
                self.refresh_data()
                remaining = len(self.message_rows)
                if len(valid_targets) == 1:
                    m = valid_targets[0]
                    subj = m.subject[:32] if m.subject else "(no subject)"
                    msg_text = f"Marked as Spam: '{subj}'. Inbox zero!" if remaining == 0 else f"Marked as Spam: '{subj}' ({remaining} remaining)."
                else:
                    msg_text = f"Marked {len(valid_targets)} messages as Spam. Inbox zero!" if remaining == 0 else f"Marked {len(valid_targets)} messages as Spam ({remaining} remaining)."
                self.status_message = msg_text
                self._notify_toast(msg_text, level=ToastLevel.INFO)
                adv_cmd = self._on_message_selection_changed(mark_read=True)
                if adv_cmd is not None:
                    cmds.append(adv_cmd)
                return self, batch(*cmds) if cmds else None
            return self, None

        if action_id == "move_to_folder":
            m = self.selected_message
            if not m:
                self.status_message = "No message selected to move."
                self._notify_toast(self.status_message, level=ToastLevel.WARNING)
                return self, None
            acc = self.store.get_account(m.account_id) or (
                self.store.list_accounts()[0] if self.store.list_accounts() else None
            )
            folders = self.store.list_folders(m.account_id) if m.account_id != "*" else self.store.list_folders()
            selectable = [f for f in folders if f.name]
            self.active_modal = MoveFolderModal(
                account=acc,
                folders=selectable,
                message=m,
                theme=self.theme,
            )
            return self, None

        if action_id == "empty_trash":
            deleted_cnt = self.store.empty_trash(self.active_account_id)
            self.refresh_data()
            self.status_message = f"Emptied Trash ({deleted_cnt} messages permanently removed)."
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, None

        if action_id == "save_attachments":
            m = self.selected_message
            if not m or not m.attachments:
                self.status_message = "Selected message has no attachments to download."
                self._notify_toast(self.status_message, level=ToastLevel.WARNING)
                return self, None
            self.active_modal = DownloadAttachmentsModal(
                attachments=m.attachments,
                download_dir=self.download_dir,
                theme=self.theme,
                store=self.store,
            )
            return self, None

        if action_id == "fetch_more":
            self.status_message = "Fetching older messages from server..."
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, self._fetch_more_messages_cmd

        if action_id == "sync_folder":
            return self._sync_current_folder()

        if action_id == "sync_all":
            if self.is_syncing:
                self.status_message = "⟳ Synchronization already in progress in background."
                self._notify_toast("Synchronization already in progress", level=ToastLevel.INFO)
                return self, None
            self._start_full_sync_state(
                progress_text="Starting sync...",
                status_text="⟳ Synchronizing IMAP accounts in background...",
            )
            return self, self._sync_accounts_cmd

        if action_id == "toggle_auto_sync":
            if self.auto_sync_interval > 0:
                self.auto_sync_interval = 0
                self.store.set_setting("auto_sync_interval", "0")
                self.status_message = "Auto-sync disabled (manual sync only via 'S')."
                self._notify_toast(self.status_message, level=ToastLevel.INFO)
                return self, None
            else:
                self.auto_sync_interval = 300
                self.store.set_setting("auto_sync_interval", "300")
                self.status_message = "Auto-sync enabled (interval: 5 minutes)."
                self._notify_toast(self.status_message, level=ToastLevel.INFO)
                return self, tick(float(self.auto_sync_interval), AutoSyncTickMsg())

        if action_id == "toggle_imap_push":
            self.imap_push_enabled = not self.imap_push_enabled
            self.store.set_setting("imap_push_enabled", "1" if self.imap_push_enabled else "0")
            if self.imap_push_enabled:
                self.status_message = "⚡ IMAP Push (IDLE) enabled: incoming messages arrive instantly."
                self._notify_toast("IMAP Push (IDLE) enabled", level=ToastLevel.INFO)
                return self, self._make_idle_push_cmd()
            else:
                self.status_message = "IMAP Push (IDLE) disabled: relying on periodic auto-sync timer."
                self._notify_toast("IMAP Push (IDLE) disabled", level=ToastLevel.INFO)
                return self, None

        if action_id == "check_updates":
            self.status_message = "Checking GitHub for newer releases..."
            self._notify_toast(self.status_message, level=ToastLevel.INFO)
            return self, self._make_check_update_cmd(manual=True)

        if hasattr(self, "plugin_manager") and self.plugin_manager:
            self, plugin_cmd = self.plugin_manager.dispatch_action(action_id, self)
            if plugin_cmd is not None:
                return self, plugin_cmd

        return self, None

    def _make_check_update_cmd(self, manual: bool = False) -> Cmd:
        def _check() -> Msg:
            try:
                rel = check_github_release(current_version=__version__)
                if rel is None:
                    return UpdateCheckCompletedMsg(release=None, error="Unable to contact GitHub releases server", manual=manual)
                return UpdateCheckCompletedMsg(release=rel, manual=manual)
            except Exception as e:
                logger.warning("Failed to check for updates: %s", e)
                return UpdateCheckCompletedMsg(release=None, error=str(e), manual=manual)

        return _check

    def _trigger_update_notice(
        self, release: ReleaseInfo, force_dialog: bool = False
    ) -> tuple[EspressoMailApp, Cmd | None]:
        show_dialog = force_dialog or (self.update_notice_mode in ("dialog", "both"))
        show_toast = (self.update_notice_mode in ("toast", "both"))

        if show_toast:
            self.toasts.add(
                f"New version {release.tag_name} available! (current: v{__version__})",
                level=ToastLevel.INFO,
            )
        self.status_message = (
            f"Notice: EspressoMail {release.tag_name} is available (installed: v{__version__})."
        )
        if show_dialog:
            self.active_modal = UpdateNoticeModal(
                theme=self.theme,
                release=release,
                installed_version=__version__,
            )
        return self, None

    def _open_reply_or_forward(
        self, msg: EmailMessage, mode: str
    ) -> tuple[EspressoMailApp, Cmd | None]:
        quoted_lines = "\n".join(f"> {line}" for line in msg.body_text.splitlines())
        header_intro = f"\n\nOn {msg.date_iso or msg.short_date}, {msg.sender_display} wrote:\n{quoted_lines}"

        acc = self.store.get_account(msg.account_id)
        sig = f"\n\n-- \n{acc.signature}" if acc and acc.signature else ""
        body_init = f"\n{sig}\n{header_intro}" if sig else header_intro

        if mode == "forward":
            subj = msg.subject if msg.subject.lower().startswith("fwd:") else f"Fwd: {msg.subject}"
            to_init = ""
            cc_init = ""
        else:
            subj = msg.subject if msg.subject.lower().startswith("re:") else f"Re: {msg.subject}"
            to_init = msg.sender_display
            cc_init = ", ".join(msg.recipients_cc) if mode == "reply_all" else ""

        refs = list(msg.references)
        if msg.message_id and msg.message_id not in refs:
            refs.append(msg.message_id)

        self.active_modal = ComposeModal(
            accounts=self.store.list_accounts(),
            contacts=self.store.list_contacts(),
            theme=self.theme,
            active_account_id=msg.account_id,
            to_initial=to_init,
            cc_initial=cc_init,
            subject_initial=subj,
            body_initial=body_init,
            in_reply_to=msg.message_id,
            references=refs,
            external_editor=self.external_editor,
            plugin_manager=self.plugin_manager,
        )
        return self, None

    def _open_draft_in_composer(self, draft: EmailMessage) -> tuple[EspressoMailApp, Cmd | None]:
        self.active_modal = ComposeModal(
            accounts=self.store.list_accounts(),
            contacts=self.store.list_contacts(),
            theme=self.theme,
            active_account_id=draft.account_id,
            to_initial=", ".join(draft.recipients_to),
            cc_initial=", ".join(draft.recipients_cc),
            subject_initial=draft.subject,
            body_initial=draft.body_text,
            in_reply_to=draft.in_reply_to,
            references=draft.references,
            draft_id=draft.id,
            external_editor=self.external_editor,
            plugin_manager=self.plugin_manager,
        )
        return self, None

    def _handle_compose_submitted(
        self, msg: ComposeSubmittedMsg
    ) -> tuple[EspressoMailApp, Cmd | None]:
        body_payload = msg.body_text
        pgp_status = PGPStatus.NONE
        pgp_fp = ""

        if not msg.is_draft:
            if msg.pgp_encrypt:
                enc_res = self.pgp.encrypt_message(
                    body_payload,
                    recipients=msg.to_addrs,
                    sign=msg.pgp_sign,
                    signer_email=msg.account.email,
                )
                body_payload = enc_res.payload
                pgp_status = PGPStatus.ENCRYPTED
                pgp_fp = enc_res.fingerprint
            elif msg.pgp_sign:
                sig_res = self.pgp.clearsign_message(
                    body_payload,
                    signer_email=msg.account.email,
                )
                body_payload = sig_res.payload
                pgp_status = PGPStatus.SIGNED_VERIFIED
                pgp_fp = sig_res.fingerprint

        body_html = ""
        if getattr(msg, "render_markdown", True) and not msg.pgp_encrypt:
            body_html = markdown_to_html_email(msg.body_text, title=msg.subject)

        mime_msg, domain_msg = build_mime_message(
            account=msg.account,
            recipients_to=msg.to_addrs,
            subject=msg.subject,
            body_text=body_payload,
            recipients_cc=msg.cc_addrs,
            in_reply_to=msg.in_reply_to,
            references=msg.references,
            attachment_paths=msg.attachments,
            body_html=body_html,
        )

        if msg.is_draft:
            domain_msg.id = msg.draft_id or f"{msg.account.id}:Drafts:{uuid.uuid4().hex[:8]}"
            domain_msg.folder = "Drafts"
            domain_msg.is_draft = True
            self.store.save_message(domain_msg)
            self.active_modal = None
            self.refresh_data()
            self.status_message = f"📝 Saved draft '{msg.subject}'."
            self._notify_toast(f"Saved draft '{msg.subject}'", level=ToastLevel.SUCCESS)
            return self, None

        # Remove draft if this message was previously saved as a draft
        if msg.draft_id:
            self.store.delete_message_permanently(msg.draft_id)

        domain_msg.pgp_status = pgp_status
        domain_msg.pgp_key_fingerprint = pgp_fp
        domain_msg.pgp_signer = f"{msg.account.full_name} <{msg.account.email}>" if pgp_status != PGPStatus.NONE else ""

        # Attempt SMTP transmission if credentials are provided; always store in Sent
        smtp_note = "Saved to Sent"
        if msg.account.smtp_host and msg.account.smtp_password:
            try:
                client = SMTPClient(msg.account, timeout=5.0)
                client.send_mime_message(mime_msg)
                smtp_note = f"Sent via {msg.account.smtp_host}"
            except Exception as exc:
                smtp_note = f"Queued locally in Sent (SMTP offline: {type(exc).__name__})"

        self.store.save_message(domain_msg)
        self.active_modal = None
        self.refresh_data()
        self.status_message = f"📤 {smtp_note}: '{msg.subject}' to {', '.join(msg.to_addrs) or '(no recipient)'}"
        self._notify_toast(self.status_message, level=ToastLevel.SUCCESS)
        return self, None

    def _handle_rsvp_submitted(
        self, msg: RSVPSubmittedMsg
    ) -> tuple[EspressoMailApp, Cmd | None]:
        self.active_modal = None
        mime_msg, domain_msg = build_rsvp_mime_message(
            account=msg.account,
            orig_msg=msg.orig_message,
            event=msg.event,
            partstat=msg.partstat,
            comment=msg.comment,
        )
        smtp_note = "Saved to Sent"
        if msg.account.smtp_host and msg.account.smtp_password:
            try:
                client = SMTPClient(msg.account, timeout=5.0)
                client.send_mime_message(mime_msg)
                smtp_note = f"Sent via {msg.account.smtp_host}"
            except Exception as exc:
                smtp_note = f"Queued locally in Sent (SMTP offline: {type(exc).__name__})"

        self.store.save_message(domain_msg)
        self.refresh_data()
        status_label = {
            "ACCEPTED": "Accepted",
            "DECLINED": "Declined",
            "TENTATIVE": "Tentative",
        }.get(msg.partstat, "Accepted")
        dest = msg.event.organizer_email or msg.orig_message.sender_email or "organizer"
        self.status_message = f"📅 RSVP {status_label} ({smtp_note}) to {dest}"
        self._notify_toast(self.status_message, level=ToastLevel.SUCCESS)
        return self, None

    def _jump_to_message(self, target: EmailMessage) -> tuple[EspressoMailApp, Cmd | None]:
        self.unread_only_filter = False
        self.active_account_id = target.account_id
        self.active_folder = target.folder
        self.refresh_data()
        for idx, row in enumerate(self.message_rows):
            if row.message.id == target.id:
                self.message_cursor = idx
                break
        cmd = self._on_message_selection_changed()
        self.focused_pane = "reader"
        self.status_message = f"Jumped to '{target.subject[:40]}'"
        return self, cmd

    def _fetch_more_messages_cmd(self) -> Msg:
        accounts = self.store.list_accounts(enabled_only=True)
        if self.active_account_id == "*":
            target_accounts = [acc for acc in accounts if acc.imap_password]
            target_folder = "INBOX"
        else:
            acc = self.store.get_account(self.active_account_id)
            target_accounts = [acc] if acc and acc.imap_password else []
            target_folder = self.active_folder

        if not target_accounts:
            return MoreMessagesFetchedMsg(
                account_id=self.active_account_id,
                folder=self.active_folder,
                fetched_count=0,
                message="⚠ Cannot fetch messages: account has no IMAP password configured.",
            )

        total_fetched = 0
        errors: list[str] = []
        for acc in target_accounts:
            try:
                min_uid = self.store.get_folder_min_uid(acc.id, target_folder)
                client = IMAPClient(acc, timeout=20.0)
                client.connect()
                try:
                    fetched = client.fetch_recent_messages(
                        folder=target_folder,
                        limit=self.fetch_batch_size,
                        before_uid=min_uid if min_uid > 0 else None,
                    )
                    if fetched:
                        self.store.save_messages(fetched)
                        self.store.refresh_folder_counts(acc.id, target_folder)
                        total_fetched += len(fetched)
                finally:
                    client.disconnect()
            except Exception as exc:
                errors.append(f"{acc.email}: {exc}")

        err_suffix = f" (Errors: {'; '.join(errors)})" if errors else ""
        if total_fetched > 0:
            return MoreMessagesFetchedMsg(
                account_id=self.active_account_id,
                folder=self.active_folder,
                fetched_count=total_fetched,
                message=f"✔ Fetched {total_fetched} older message(s) from server.{err_suffix}",
            )
        folder_display = format_folder_display(target_folder) or target_folder
        return MoreMessagesFetchedMsg(
            account_id=self.active_account_id,
            folder=self.active_folder,
            fetched_count=0,
            message=f"No older messages found on server for {folder_display}.{err_suffix}",
        )

    def _queue_sync_spinner_if_needed(self) -> None:
        if self.is_syncing and not self._sync_spinner_active:
            self._sync_spinner_active = True
            spin_cmd = self.sync_spinner.init()
            if spin_cmd:
                self._pending_bg_cmds.append(spin_cmd)

    def _get_sync_spinner_char(self) -> str:
        frames = ("|", "/", "-", "\\") if self.icon_mode == "none" else self.sync_spinner.frames
        return frames[self.sync_spinner.frame_idx % len(frames)]

    def _acquire_sync_client(self, account: AccountConfig) -> IMAPClient:
        with self._sync_clients_lock:
            existing = self._sync_clients.get(account.id)
            if existing is not None and getattr(existing, "_conn", None) is not None:
                return existing
        client = IMAPClient(account, timeout=20.0)
        client.connect()
        with self._sync_clients_lock:
            self._sync_clients[account.id] = client
        return client

    def _drop_sync_client(self, account_id: str) -> None:
        with self._sync_clients_lock:
            client = self._sync_clients.pop(account_id, None)
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass

    def _close_sync_clients(self) -> None:
        with self._sync_clients_lock:
            clients = list(self._sync_clients.values())
            self._sync_clients.clear()
        if not clients:
            return

        def _disconnect_all() -> None:
            for c in clients:
                try:
                    c.disconnect()
                except Exception:
                    pass

        try:
            asyncio.get_running_loop()
            threading.Thread(
                target=_disconnect_all,
                name="EspressoMail-IMAPClose",
                daemon=True,
            ).start()
        except RuntimeError:
            _disconnect_all()

    def _reset_sync_queue(self) -> None:
        self.sync_queue.clear()
        self._sync_in_flight = None
        self._sync_prioritized.clear()
        self._sync_completed_steps.clear()
        self._sync_queue_active = False
        self._close_sync_clients()

    def _start_full_sync_state(self, progress_text: str, status_text: str) -> None:
        self._reset_sync_queue()
        self.is_syncing = True
        self._sync_queue_active = True
        self.sync_progress_text = progress_text
        self.status_message = status_text
        self._queue_sync_spinner_if_needed()
        if self.active_account_id != "*" and self.active_folder:
            acc = self.store.get_account(self.active_account_id)
            if acc and acc.imap_password:
                self._sync_prioritized.add((self.active_account_id, "sync_folder", self.active_folder))

    def _merge_discovered_into_queue(self, steps: Sequence[tuple[str, str, str]]) -> None:
        existing_set = set(self.sync_queue)
        prioritized_front: list[tuple[str, str, str]] = []
        regular_tail: list[tuple[str, str, str]] = []

        for s in self.sync_queue:
            if s in self._sync_prioritized:
                prioritized_front.append(s)
            else:
                regular_tail.append(s)

        for s in steps:
            if s in existing_set or s == self._sync_in_flight or s in self._sync_completed_steps:
                continue
            existing_set.add(s)
            if s in self._sync_prioritized:
                prioritized_front.append(s)
            else:
                regular_tail.append(s)

        self.sync_queue = prioritized_front + regular_tail

    def _resolve_folder_sync_steps(
        self, account_id: str, folder_name: str
    ) -> list[tuple[str, str, str]]:
        raw_folder = folder_name or "INBOX"
        if account_id == "*":
            accounts = [a for a in self.store.list_accounts(enabled_only=True) if a.imap_password]
            target = "INBOX" if raw_folder in ("INBOX", "All Unread", "") else raw_folder
            return [(acc.id, "sync_folder", target) for acc in accounts]
        acc = self.store.get_account(account_id)
        if acc and acc.imap_password and raw_folder not in ("All Unread", "Starred"):
            return [(acc.id, "sync_folder", raw_folder)]
        return []

    def _is_step_in_flight(self, account_id: str, folder_name: str) -> bool:
        if self._sync_in_flight is None:
            return False
        targets = self._resolve_folder_sync_steps(account_id, folder_name)
        if not targets:
            return False
        if account_id == "*" and self._sync_in_flight[0] == "*":
            return self._sync_in_flight[2] == targets[0][2]
        return self._sync_in_flight in targets

    def _prioritize_folder_sync(
        self,
        account_id: str,
        folder_name: str,
        force_resync: bool = False,
    ) -> bool:
        """Promote entered folder(s) to the front of self.sync_queue."""
        targets = self._resolve_folder_sync_steps(account_id, folder_name)
        if not targets:
            return False

        changed = False
        for idx, step in enumerate(targets):
            if step == self._sync_in_flight:
                continue
            if force_resync:
                self._sync_completed_steps.discard(step)
            elif step in self._sync_completed_steps:
                continue
            self._sync_prioritized.add(step)
            if step in self.sync_queue:
                cur_pos = self.sync_queue.index(step)
                if cur_pos != idx:
                    self.sync_queue.remove(step)
                    self.sync_queue.insert(min(idx, len(self.sync_queue)), step)
                    changed = True
            else:
                self.sync_queue.insert(min(idx, len(self.sync_queue)), step)
                changed = True
        return changed

    def _schedule_next_sync_step(
        self,
        *,
        total_synced: int = 0,
        total_folders: int = 0,
        errors: tuple[str, ...] = (),
        step_index: int = 1,
        total_steps: int | None = None,
        fallback_account_name: str = "",
    ) -> tuple[EspressoMailApp, Cmd | None]:
        if not self.sync_queue:
            return self, None
        next_step = self.sync_queue.pop(0)
        self._sync_in_flight = next_step
        self._sync_prioritized.discard(next_step)
        self._sync_queue_active = True
        self.is_syncing = True
        self._queue_sync_spinner_if_needed()

        acc_id, _, raw_folder = next_step
        acc = self.store.get_account(acc_id)
        acc_label = acc.name if acc else (fallback_account_name or acc_id)
        folder_display = format_folder_display(raw_folder) or tr("folders")
        syncing_label = tr("Syncing")
        eff_total = total_steps if total_steps is not None else (step_index + len(self.sync_queue))
        self.sync_progress_text = f"{syncing_label} {acc_label} / {folder_display}"
        self.status_message = (
            f"⟳ [{step_index}/{eff_total}] {syncing_label} {acc_label} "
            f"({folder_display})..."
        )
        cmd = self._make_sync_step_cmd(
            next_step=next_step,
            remaining_steps=tuple(self.sync_queue),
            total_synced=total_synced,
            total_folders=total_folders,
            errors=errors,
            step_index=step_index,
            total_steps=eff_total,
        )
        return self, cmd

    def _make_sync_step_cmd(
        self,
        next_step: tuple[str, str, str],
        remaining_steps: tuple[tuple[str, str, str], ...],
        total_synced: int,
        total_folders: int,
        errors: tuple[str, ...],
        step_index: int,
        total_steps: int,
    ) -> Cmd:
        def _sync_step_runner() -> Msg:
            try:
                acc_id, action, folder_name = next_step
                acc = self.store.get_account(acc_id)
                if not acc or not acc.imap_password:
                    if remaining_steps:
                        next_s = remaining_steps[0]
                        rem_s = remaining_steps[1:]
                        return self._make_sync_step_cmd(
                            next_step=next_s,
                            remaining_steps=rem_s,
                            total_synced=total_synced,
                            total_folders=total_folders,
                            errors=errors,
                            step_index=step_index + 1,
                            total_steps=total_steps,
                        )()
                    return SyncProgressMsg(
                        account_id=acc_id,
                        account_name=acc.name if acc else acc_id,
                        action=action,
                        folder_name=folder_name,
                        new_messages=0,
                        total_synced=total_synced,
                        total_folders=total_folders,
                        step_index=step_index,
                        total_steps=total_steps,
                        remaining_steps=(),
                        errors=errors,
                        is_done=True,
                    )

                new_errors = list(errors)
                step_synced = 0
                discovered_count = 0
                new_remaining = list(remaining_steps)
                new_total_steps = total_steps

                if action == "discover":
                    try:
                        try:
                            client = self._acquire_sync_client(acc)
                            remote_folders = client.list_remote_folders()
                        except Exception:
                            self._drop_sync_client(acc.id)
                            client = self._acquire_sync_client(acc)
                            remote_folders = client.list_remote_folders()

                        if remote_folders:
                            self.store.sync_remote_folders(acc.id, remote_folders)
                            discovered_count = len(remote_folders)
                        if remote_folders:
                            local_map = {f.name: f for f in self.store.list_folders(acc.id)}
                            cand_folders = [local_map.get(f.name, f) for f in remote_folders]
                        else:
                            cand_folders = self.store.list_folders(acc.id)
                        selectable = [f for f in cand_folders if f.selectable and f.subscribed]
                        active_pref = (
                            self.active_folder
                            if self.active_account_id in (acc.id, "*") and self.active_folder
                            else ""
                        )
                        sorted_folders = sorted(
                            selectable,
                            key=lambda f: (
                                0 if active_pref and f.name == active_pref else 1,
                                0 if f.name.upper() == "INBOX" else 1,
                                len(f.path_parts),
                                f.name.lower(),
                            ),
                        )
                        folder_steps = [(acc.id, "sync_folder", f.name) for f in sorted_folders]
                        new_remaining = folder_steps + new_remaining
                        new_total_steps = total_steps + len(folder_steps)
                    except Exception as exc:
                        self._drop_sync_client(acc.id)
                        new_errors.append(f"{acc.email}: {exc}")

                    return SyncProgressMsg(
                        account_id=acc.id,
                        account_name=acc.name,
                        action="discovered_folders",
                        folder_name="",
                        new_messages=0,
                        total_synced=total_synced,
                        total_folders=total_folders + discovered_count,
                        step_index=step_index,
                        total_steps=new_total_steps,
                        remaining_steps=tuple(new_remaining),
                        errors=tuple(new_errors),
                    )

                elif action == "sync_folder":
                    newly_arrived: tuple[EmailMessage, ...] = ()
                    flags_updated = 0
                    try:
                        client = self._acquire_sync_client(acc)
                        step_synced = client.sync_single_folder(
                            self.store,
                            folder_name=folder_name,
                            limit=self.fetch_batch_size,
                        )
                        if getattr(client, "last_connection_error", False) is True:
                            self._drop_sync_client(acc.id)
                            client = self._acquire_sync_client(acc)
                            step_synced = client.sync_single_folder(
                                self.store,
                                folder_name=folder_name,
                                limit=self.fetch_batch_size,
                            )
                        newly_arrived = tuple(getattr(client, "last_newly_arrived", []))
                        flags_updated = int(getattr(client, "last_flags_updated", 0) or 0)
                    except Exception as exc:
                        self._drop_sync_client(acc.id)
                        new_errors.append(f"{acc.email} [{format_folder_display(folder_name) or folder_name}]: {exc}")

                    return SyncProgressMsg(
                        account_id=acc.id,
                        account_name=acc.name,
                        action="synced_folder",
                        folder_name=folder_name,
                        new_messages=step_synced,
                        newly_arrived_messages=newly_arrived,
                        flags_updated=flags_updated,
                        total_synced=total_synced + step_synced,
                        total_folders=total_folders,
                        step_index=step_index,
                        total_steps=total_steps,
                        remaining_steps=tuple(new_remaining),
                        errors=tuple(new_errors),
                    )

                return SyncProgressMsg(
                    account_id=acc.id,
                    account_name=acc.name,
                    action="done",
                    remaining_steps=(),
                    total_synced=total_synced,
                    total_folders=total_folders,
                    errors=tuple(new_errors),
                    is_done=True,
                )
            except Exception as exc:
                return SyncCompletedMsg(
                    synced_count=total_synced,
                    summary=f"Sync finished with notice: {exc}",
                )

        return _sync_step_runner

    def _sync_accounts_cmd(self) -> Msg:
        try:
            accounts = [acc for acc in self.store.list_accounts(enabled_only=True) if acc.imap_password]
            if not accounts:
                return SyncCompletedMsg(
                    synced_count=0,
                    summary=f"✔ Local SQLite store up to date ({len(self.store.list_accounts())} accounts cached for offline access).",
                )

            steps = tuple((acc.id, "discover", "") for acc in accounts)
            first_step = steps[0]
            remaining = steps[1:]
            step_cmd = self._make_sync_step_cmd(
                next_step=first_step,
                remaining_steps=remaining,
                total_synced=0,
                total_folders=0,
                errors=(),
                step_index=1,
                total_steps=len(steps),
            )
            return step_cmd()
        except Exception as exc:
            return SyncCompletedMsg(
                synced_count=0,
                summary=f"Sync finished: {exc}",
            )

    def _start_remote_search(
        self, query: str, account_id: str = "*"
    ) -> tuple[EspressoMailApp, Cmd | None]:
        self.status_message = f"⟳ Searching remote IMAP servers for '{query}'..."

        def _search_cmd() -> Msg:
            total_found = 0
            err_msg = ""
            accounts = [acc for acc in self.store.list_accounts(enabled_only=True) if acc.imap_password]
            if account_id and account_id != "*":
                accounts = [a for a in accounts if a.id == account_id]
            for acc in accounts:
                try:
                    client = IMAPClient(acc)
                    client.connect()
                    msgs = client.search_remote_messages(query, store=self.store, limit=50)
                    total_found += len(msgs)
                    client.disconnect()
                except Exception as exc:
                    err_msg = str(exc)
            return RemoteSearchDoneMsg(query=query, found_count=total_found, error=err_msg)

        return self, _search_cmd

    def _make_idle_push_cmd(self, account_id: str | None = None) -> Cmd:
        """Create a non-blocking TEA command that listens for real-time IMAP push events (RFC 2177 IDLE)."""
        def _push_runner() -> Msg:
            if not self.imap_push_enabled:
                return ImapPushEventMsg("", "", "", "disabled")

            accounts = [acc for acc in self.store.list_accounts(enabled_only=True) if acc.imap_password]
            if not accounts:
                return ImapPushEventMsg("", "", "", "no_accounts")

            target_acc: AccountConfig | None = None
            if account_id:
                target_acc = next((a for a in accounts if a.id == account_id), None)
            if target_acc is None:
                if self.active_account_id != "*":
                    target_acc = next((a for a in accounts if a.id == self.active_account_id), accounts[0])
                else:
                    target_acc = accounts[0]

            folder_to_watch = "INBOX"
            client = IMAPClient(target_acc, timeout=35.0)
            try:
                client.connect()
                if not client.has_capability("IDLE"):
                    return ImapPushEventMsg(
                        target_acc.id, target_acc.name, folder_to_watch, "not_supported"
                    )

                has_event, event_type, count = client.idle_listen(
                    folder=folder_to_watch,
                    timeout=25.0,
                )
                new_synced = 0
                newly_arrived: tuple[EmailMessage, ...] = ()
                if has_event and event_type in ("exists", "recent"):
                    new_synced = client.sync_single_folder(
                        self.store,
                        folder_name=folder_to_watch,
                        limit=self.fetch_batch_size,
                    )
                    newly_arrived = tuple(getattr(client, "last_newly_arrived", []))
                return ImapPushEventMsg(
                    account_id=target_acc.id,
                    account_name=target_acc.name,
                    folder=folder_to_watch,
                    event_type=event_type,
                    new_messages=new_synced,
                    newly_arrived_messages=newly_arrived,
                )
            except Exception as exc:
                logger.debug("IMAP push error for %s: %s", target_acc.email, exc)
                return ImapPushEventMsg(
                    account_id=target_acc.id,
                    account_name=target_acc.name,
                    folder=folder_to_watch,
                    event_type=f"error: {exc}",
                )
            finally:
                client.disconnect()

        return _push_runner

    def _sync_current_folder(self) -> tuple[EspressoMailApp, Cmd | None]:
        target_acc_id = self.active_account_id
        target_folder = self.active_folder or "INBOX"
        target_label = format_folder_display(target_folder) or target_folder

        if self.focused_pane == "folders" and 0 <= self.folder_cursor < len(self.folder_rows):
            row = self.folder_rows[self.folder_cursor]
            if row.selectable_mailbox:
                target_acc_id = row.account_id
                target_folder = row.folder_name
                target_label = row.label or format_folder_display(target_folder) or target_folder

        if target_acc_id == "*":
            accounts = [a for a in self.store.list_accounts(enabled_only=True) if a.imap_password]
            folder_to_sync = "INBOX" if target_folder in ("INBOX", "All Unread", "") else target_folder
            folder_display = (
                tr("Unified Inbox")
                if folder_to_sync == "INBOX"
                else (format_folder_display(folder_to_sync) or folder_to_sync)
            )
        else:
            acc = self.store.get_account(target_acc_id)
            accounts = [acc] if acc and acc.imap_password else []
            folder_to_sync = target_folder
            folder_display = target_label

        if self.is_syncing:
            if self._is_step_in_flight(target_acc_id, folder_to_sync):
                self.status_message = "⟳ Synchronization already in progress in background."
                return self, None
            if accounts and self._prioritize_folder_sync(target_acc_id, folder_to_sync, force_resync=True):
                self.status_message = f"⟳ Prioritized '{folder_display}' next in sync queue..."
                self._notify_toast(self.status_message, level=ToastLevel.INFO)
                return self, None
            self.status_message = "⟳ Synchronization already in progress in background."
            return self, None

        if not accounts:
            self.status_message = "⚠ Cannot sync: account has no configured IMAP password."
            return self, None

        self._reset_sync_queue()
        self.is_syncing = True
        self._queue_sync_spinner_if_needed()
        self._sync_in_flight = (target_acc_id, "sync_folder", folder_to_sync)
        self.sync_progress_text = f"{tr('Syncing')} {folder_display}..."
        self.status_message = f"⟳ Synchronizing '{folder_display}' in background..."

        def _runner() -> Msg:
            total_synced = 0
            errors: list[str] = []
            newly_arrived: list[EmailMessage] = []
            for account in accounts:
                try:
                    client = IMAPClient(account, timeout=20.0)
                    client.connect()
                    try:
                        synced = client.sync_single_folder(
                            self.store,
                            folder_name=folder_to_sync,
                            limit=self.fetch_batch_size,
                        )
                        total_synced += synced
                        if getattr(client, "last_newly_arrived", None):
                            newly_arrived.extend(client.last_newly_arrived)
                    finally:
                        client.disconnect()
                except Exception as exc:
                    errors.append(f"{account.email}: {exc}")

            if newly_arrived and self.desktop_notifications and is_notifiable_folder(folder_to_sync):
                acc_email = accounts[0].email if len(accounts) == 1 else ""
                to_notify = filter_notifiable_messages(
                    newly_arrived,
                    folder_name=folder_to_sync,
                    account_email=acc_email,
                )[:5]
                if to_notify:
                    notify_new_messages(
                        to_notify,
                        account_name=accounts[0].name if len(accounts) == 1 else "Unified",
                        folder_name=folder_to_sync,
                        sound=self.notification_sound,
                    )

            err_suffix = f" (Errors: {'; '.join(errors)})" if errors else ""
            if total_synced > 0:
                status_txt = f"✔ Synchronized '{folder_display}' ({total_synced} new message(s)).{err_suffix}"
            else:
                status_txt = f"✔ Folder '{folder_display}' is up to date.{err_suffix}"

            return FolderSyncedMsg(
                account_id=target_acc_id,
                folder=folder_to_sync,
                synced_count=total_synced,
                message=status_txt,
            )

        return self, _runner

    # ------------------------------------------------------------------
    # Pure View Rendering
    # ------------------------------------------------------------------

    def view(self) -> str:
        """Render the complete EspressoMail screen."""
        if self.show_splash:
            return f"\x0f\x1b(B{self.splash.view(self.width, self.height)}"

        if self.show_onboarding:
            return f"\x0f\x1b(B{self.onboarding.view(self.width, self.height)}"

        folder_w, list_w, reader_w = self._pane_widths()
        pane_h = self._pane_height()

        # 1. Top Menu Bar
        right_info = f"🖼️ {self.image_renderer.backend.value}"
        top_bar = self.menu_bar.view_bar(self.width, self.theme, right_status=right_info)

        # 2. Left Pane: Account / Folder Tree (strictly fitted to pane_h)
        left_pane = _fit_pane_lines(self._render_folder_pane(folder_w, pane_h), pane_h)

        # 3. Center Pane: Message / Thread List (strictly fitted to pane_h)
        center_pane = _fit_pane_lines(self._render_message_list_pane(list_w, pane_h), pane_h)

        # 4. Right Pane: Reading Pane (strictly fitted to pane_h)
        right_pane = _fit_pane_lines(self._render_reading_pane(reader_w, pane_h), pane_h)

        main_three_panes = join_horizontal(Align.TOP, left_pane, center_pane, right_pane)

        # 5. Bottom Status Bar
        bottom_bar = self._render_status_bar()

        screen = join_vertical(Align.LEFT, top_bar, main_three_panes, bottom_bar)

        # 6. Overlay Open Drop-Down Menu (if active)
        if self.menu_bar.is_open:
            screen = self.menu_bar.overlay_onto(screen, self.theme)

        # 7. Overlay Active Modal Dialog (if active)
        if self.active_modal is not None:
            try:
                modal_str = self.active_modal.view(self.width, self.height)  # type: ignore[call-arg]
            except TypeError:
                modal_str = self.active_modal.view(self.width)  # type: ignore[call-arg]
            screen = place_overlay(screen, modal_str, center=True, dim_backdrop=True)

        # 8. Overlay Command Palette (if open)
        if self.command_palette.is_open:
            screen = place_overlay(
                screen,
                self.command_palette.view(),
                center=True,
                dim_backdrop=True,
            )

        # 9. Overlay Toasts (if active)
        if self.toasts.has_toasts:
            toast_v = self.toasts.view()
            if toast_v.strip():
                toast_lines = toast_v.split("\n")
                toast_w = max((string_width(l) for l in toast_lines), default=0)
                tx = max(0, self.width - toast_w - 3)
                screen = place_overlay(screen, toast_v, x=tx, y=1)

        # Clamp total screen height to self.height to prevent terminal emulator scrolling
        screen_lines = screen.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if len(screen_lines) > self.height:
            screen_lines = screen_lines[: self.height]
        screen = "\n".join(screen_lines)

        return f"\x0f\x1b(B{screen}"

    def _render_folder_pane(self, width: int, height: int) -> str:
        inner_w = max(12, width - 4)
        inner_h = max(4, height - 2)
        lines: list[str] = []

        visible = self.folder_tree._flatten_visible()

        if self.folder_cursor < self.folder_scroll:
            self.folder_scroll = self.folder_cursor
        elif self.folder_cursor >= self.folder_scroll + inner_h:
            self.folder_scroll = self.folder_cursor - inner_h + 1

        max_scroll = max(0, len(visible) - inner_h)
        self.folder_scroll = max(0, min(self.folder_scroll, max_scroll))

        visible_folders = visible[self.folder_scroll : self.folder_scroll + inner_h]
        for offset, (node, depth, prefix, _) in enumerate(visible_folders):
            idx = self.folder_scroll + offset
            row: FolderTreeRow | None = node.value
            if row is None:
                continue

            if row.is_header:
                hdr_color = row.badge_color or self.theme.accent_secondary
                is_selected = idx == self.folder_cursor
                ind = "▼" if node.expanded else "▶"
                hdr_raw = sanitize_terminal_text(f" {ind} {row.label}", multiline=False)
                hdr_txt = truncate_ansi(hdr_raw, inner_w)
                if is_selected and self.focused_pane == "folders":
                    lines.append(
                        Style()
                        .bold(True)
                        .foreground(self.theme.bg_primary)
                        .background(self.theme.accent_primary)
                        .width(inner_w)
                        .render(hdr_txt)
                    )
                elif is_selected:
                    lines.append(
                        Style()
                        .bold(True)
                        .foreground(hdr_color)
                        .background(self.theme.bg_highlight)
                        .width(inner_w)
                        .render(hdr_txt)
                    )
                else:
                    lines.append(
                        Style()
                        .bold(True)
                        .foreground(hdr_color)
                        .background(self.theme.bg_secondary)
                        .width(inner_w)
                        .render(hdr_txt)
                    )
                continue

            is_selected = idx == self.folder_cursor
            is_active = (
                row.account_id == self.active_account_id and row.folder_name == self.active_folder
            )

            if self.folder_count_mode == "unread_only":
                count_badge = f"({row.unread_count})" if row.unread_count > 0 else ""
            else:
                if row.unread_count > 0:
                    count_badge = (
                        f"({row.unread_count}) {row.total_count}"
                        if row.total_count > 0
                        else f"({row.unread_count})"
                    )
                else:
                    count_badge = f"{row.total_count}" if row.total_count > 0 else ""

            # Standard box-drawing branch prefix from espresso.beans.tree.Tree
            branch_prefix = prefix[4:] if depth > 0 else prefix
            tree_prefix = Style().foreground(self.theme.fg_muted).render(branch_prefix)

            # Folders with subfolders use 🗂️ when closed, 📂 when open; leaf folders use their own icon
            from espressomail.ui.icons import get_badge, get_pane_title

            if not node.is_leaf:
                if self.icon_mode == "emoji":
                    folder_icon = "📂\ufe0f" if node.expanded else "🗂️"
                elif self.icon_mode == "unicode":
                    folder_icon = "⊟ " if node.expanded else "⊞ "
                else:
                    folder_icon = ""
            else:
                folder_icon = row.icon

            unsub_badge = (
                get_badge("unsubscribed", self.icon_mode)
                if (not getattr(row, "subscribed", True) and row.account_id != "*")
                else ""
            )
            icon_sep = " " if folder_icon else ""
            lbl_raw = f" {tree_prefix}{folder_icon}{icon_sep}{row.label}{unsub_badge}"
            lbl_display = f" {branch_prefix}{folder_icon}{icon_sep}{row.label}{unsub_badge}"

            pad = max(1, inner_w - string_width(lbl_display) - string_width(count_badge) - 1)
            line_str_cut = truncate_ansi(f"{lbl_raw}{' ' * pad}{count_badge} ", inner_w)
            line_str_clean = sanitize_terminal_text(line_str_cut, multiline=False)
            line_str = line_str_clean + (" " * max(0, inner_w - string_width(line_str_clean)))

            if is_selected and self.focused_pane == "folders":
                lines.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.bg_primary)
                    .background(self.theme.accent_primary)
                    .width(inner_w)
                    .render(line_str)
                )
            elif is_selected:
                lines.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.accent_secondary)
                    .background(self.theme.bg_highlight)
                    .width(inner_w)
                    .render(line_str)
                )
            elif is_active:
                lines.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.accent_secondary)
                    .background(self.theme.bg_secondary)
                    .width(inner_w)
                    .render(line_str)
                )
            elif row.unread_count > 0:
                lines.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.fg_primary)
                    .background(self.theme.bg_secondary)
                    .width(inner_w)
                    .render(line_str)
                )
            else:
                lines.append(
                    Style()
                    .foreground(self.theme.fg_secondary)
                    .background(self.theme.bg_secondary)
                    .width(inner_w)
                    .render(line_str)
                )

        lines = lines[:inner_h]
        return self.theme.pane_style(
            focused=(self.focused_pane == "folders"),
            width=width,
            height=height,
            title=get_pane_title("folders", self.icon_mode),
        ).render("\n".join(lines))

    def _render_message_list_pane(self, width: int, height: int) -> str:
        inner_w = max(18, width - 4)
        inner_h = max(4, height - 2)

        # Keep selected message visible in scroll window (2 lines per message)
        items_per_page = max(1, inner_h // 2)
        if self.message_cursor < self.message_scroll:
            self.message_scroll = self.message_cursor
        elif self.message_cursor >= self.message_scroll + items_per_page:
            self.message_scroll = self.message_cursor - items_per_page + 1

        visible = self.message_rows[self.message_scroll : self.message_scroll + items_per_page]
        lines: list[str] = []

        if not visible:
            no_msg_text = tr("  (No unread messages in folder — Ctrl+U to show all)") if self.unread_only_filter else tr("  (No messages in folder)")
            lines.append(
                Style()
                .italic(True)
                .foreground(self.theme.fg_muted)
                .background(self.theme.bg_secondary)
                .width(inner_w)
                .render(no_msg_text)
            )
        else:
            is_unified = self.active_account_id == "*"
            for offset, row in enumerate(visible):
                abs_idx = self.message_scroll + offset
                m = row.message
                is_sel = abs_idx == self.message_cursor

                from espressomail.ui.icons import get_badge

                is_checked = hasattr(self, "selected_message_ids") and m.id in self.selected_message_ids
                if is_checked:
                    unread_ch = "✓"
                else:
                    unread_ch = ("*" if self.icon_mode == "none" else "●") if not m.is_read else " "
                star_ch = ("*" if self.icon_mode == "none" else "★") if m.is_starred else " "
                att_ch = get_badge("attachment", self.icon_mode) if m.has_attachments else ""
                pgp_ch = get_badge("pgp", self.icon_mode) if m.pgp_status != PGPStatus.NONE else ""

                tree_prefix = ""
                if self.threading_enabled and row.depth > 0:
                    tree_prefix = ("  " * (row.depth - 1)) + "╰─ "

                thread_cnt = (
                    f"[{row.thread.message_count}] "
                    if (self.threading_enabled and row.is_thread_root and row.thread.message_count > 1)
                    else ""
                )

                acc_prefix = ""
                acc_prefix_len = 0
                if is_unified:
                    acc = self._accounts_cache.get(m.account_id)
                    b_color = (
                        acc.color_badge
                        if acc and acc.color_badge
                        else self.theme.accent_secondary
                    )
                    acc_short = (acc.name if acc else m.account_id)[:6]
                    acc_prefix = Style().bold(True).foreground(b_color).render(f"[{acc_short}] ")
                    acc_prefix_len = string_width(f"[{acc_short}] ")

                right_meta = f"{thread_cnt}{att_ch}{pgp_ch}{m.short_date}".strip()
                right_w = string_width(right_meta)

                fixed_left_w = 3 + acc_prefix_len + string_width(tree_prefix)
                avail_sender = max(6, inner_w - right_w - fixed_left_w - 1)
                sender_txt = truncate_ansi(m.sender_short, avail_sender)
                left_line = f"{unread_ch}{star_ch} {acc_prefix}{tree_prefix}{sender_txt}"

                space_count = max(1, inner_w - string_width(left_line) - right_w)
                line1_raw = f"{left_line}{' ' * space_count}{right_meta}"
                line1_clean = sanitize_terminal_text(line1_raw, multiline=False)
                line1_cut = truncate_ansi(line1_clean, inner_w)
                line1 = line1_cut + (" " * max(0, inner_w - string_width(line1_cut)))

                # Line 2: Subject indented cleanly with maximum available width
                tree_indent = " " * min(4, row.depth * 2) if self.threading_enabled else ""
                subj_indent = f"   {tree_indent}"
                subj_avail = max(6, inner_w - string_width(subj_indent))
                clean_subj = sanitize_terminal_text(m.subject or tr("(No Subject)"), multiline=False)
                subj_txt = truncate_ansi(clean_subj, subj_avail)
                line2_raw = f"{subj_indent}{subj_txt}"
                line2_clean = sanitize_terminal_text(line2_raw, multiline=False)
                line2_cut = truncate_ansi(line2_clean, inner_w)
                line2 = line2_cut + (" " * max(0, inner_w - string_width(line2_cut)))

                if is_sel:
                    lines.append(
                        Style()
                        .bold(True)
                        .foreground(self.theme.bg_primary)
                        .background(self.theme.accent_primary)
                        .width(inner_w)
                        .render(line1)
                    )
                    lines.append(
                        Style()
                        .foreground(self.theme.bg_primary)
                        .background(self.theme.accent_primary)
                        .width(inner_w)
                        .render(line2)
                    )
                elif not m.is_read:
                    lines.append(
                        Style()
                        .bold(True)
                        .foreground(self.theme.unread_fg)
                        .background(self.theme.bg_secondary)
                        .width(inner_w)
                        .render(line1)
                    )
                    lines.append(
                        Style()
                        .bold(True)
                        .foreground(self.theme.fg_primary)
                        .background(self.theme.bg_secondary)
                        .width(inner_w)
                        .render(line2)
                    )
                else:
                    lines.append(
                        Style()
                        .foreground(self.theme.fg_primary)
                        .background(self.theme.bg_secondary)
                        .width(inner_w)
                        .render(line1)
                    )
                    lines.append(
                        Style()
                        .foreground(self.theme.fg_muted)
                        .background(self.theme.bg_secondary)
                        .width(inner_w)
                        .render(line2)
                    )

            if len(lines) < inner_h:
                fetch_hint = truncate_ansi(tr("  ─── [M] Fetch more from server ───"), inner_w)
                lines.append(
                    Style()
                    .foreground(self.theme.fg_muted)
                    .background(self.theme.bg_secondary)
                    .width(inner_w)
                    .render(fetch_hint)
                )

        folder_label = tr("Unified") if self.active_account_id == "*" else self.active_account_id
        folder_path = format_folder_display(self.active_folder) or self.active_folder
        filter_badge = tr(" [UNREAD ONLY]") if self.unread_only_filter else ""
        if self.icon_mode == "emoji":
            pane_title = f"✉️ {folder_path} ({folder_label}){filter_badge}"
        elif self.icon_mode == "unicode":
            pane_title = f"✉ {folder_path} ({folder_label}){filter_badge}"
        else:
            pane_title = f"{folder_path} ({folder_label}){filter_badge}"

        lines = lines[:inner_h]
        return self.theme.pane_style(
            focused=(self.focused_pane == "messages"),
            width=width,
            height=height,
            title=pane_title,
        ).render("\n".join(lines))

    def _render_reading_pane(self, width: int, height: int) -> str:
        inner_h = max(4, height - 2)
        inner_w = max(18, width - 4)
        if self.reader_viewport.height != inner_h or self.reader_viewport.width != inner_w:
            self.reader_viewport.height = inner_h
            self.reader_viewport.width = inner_w
        self.reader_viewport.style = (
            Style().background(self.theme.bg_primary).foreground(self.theme.fg_primary)
        )
        m = self.selected_message
        reading_label = tr("Reading Pane")
        if self.icon_mode == "emoji":
            title_base = f"📖\ufe0f {reading_label}"
        elif self.icon_mode == "unicode":
            title_base = f"≡ {reading_label}"
        else:
            title_base = reading_label

        title = title_base
        if m:
            scroll_pct = int(self.reader_viewport.scroll_percent * 100)
            title = f"{title_base} ({scroll_pct}%)"
            if hasattr(self, "plugin_manager") and self.plugin_manager:
                pills = self.plugin_manager.get_reader_actions(m)
                if pills:
                    pill_str = " ".join(f"[{p.badge or p.label}]" for p in pills)
                    title = f"{title} • {pill_str}"

        return self.theme.pane_style(
            focused=(self.focused_pane == "reader"),
            width=width,
            height=height,
            title=title,
            bg=self.theme.bg_primary,
        ).render(self.reader_viewport.view())

    @staticmethod
    def _compact_path_tail(path: str, max_w: int) -> str:
        """Shorten a folder path to max_w cells while keeping the leaf folder visible."""
        if max_w <= 0:
            return ""
        if string_width(path) <= max_w:
            return path
        if "/" in path:
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 2:
                candidate = f"…/{parts[-1]}"
                if string_width(candidate) <= max_w:
                    for idx in range(len(parts) - 2, 0, -1):
                        wider = f"…/{'/'.join(parts[idx:])}"
                        if string_width(wider) <= max_w:
                            candidate = wider
                        else:
                            break
                    return candidate
                return truncate_ansi(parts[-1], max_w)
        return truncate_ansi(path, max_w)

    def _format_sync_footer_text(self, text: str, max_w: int) -> str:
        """Compact a sync status string (`Account / Folder/Sub`) to fit within max_w cells."""
        if max_w <= 0 or not text:
            return ""
        display = text
        sync_prefix = f"{tr('Syncing')} "
        if display.startswith(sync_prefix):
            display = display[len(sync_prefix):].strip()
        if string_width(display) <= max_w:
            return display
        if " / " in display:
            acc_part, folder_part = display.split(" / ", 1)
            min_folder = min(string_width(folder_part), 8)
            rem_with_full_acc = max_w - string_width(acc_part) - 3
            if rem_with_full_acc >= min_folder:
                return f"{acc_part} / {self._compact_path_tail(folder_part, rem_with_full_acc)}"
            acc_short = truncate_ansi(acc_part, 6)
            rem_with_short_acc = max_w - string_width(acc_short) - 3
            if rem_with_short_acc >= min_folder:
                return f"{acc_short} / {self._compact_path_tail(folder_part, rem_with_short_acc)}"
            return self._compact_path_tail(folder_part, max_w)
        return self._compact_path_tail(display, max_w)

    def _render_status_bar(self) -> str:
        k_comp = self.keymap.get_display_key("compose", "c")
        k_help = self.keymap.get_display_key("show_shortcuts", "?")
        if self.focused_pane in ("messages", "reader"):
            k_arch = self.keymap.get_display_key("archive_msg", "e")
            k_trash = self.keymap.get_display_key("trash_msg", "d")
            k_star = self.keymap.get_display_key("toggle_star", "s")
            k_read = self.keymap.get_display_key("toggle_read", "u")
            k_move = self.keymap.get_display_key("move_to_folder", "v")
            center_text = (
                f"[{k_comp}]{tr('Compose')} [{k_arch}]{tr('Archive')} [{k_trash}]{tr('Trash')} "
                f"[{k_star}]{tr('Star')} [{k_read}]{tr('Read')} [{k_move}]{tr('Move')} [{k_help}]{tr('Help')}"
            )
        else:
            k_search = self.keymap.get_display_key("fuzzy_search", "/")
            k_sync = "r"
            k_thread = self.keymap.get_display_key("toggle_threading", "t")
            k_img = self.keymap.get_display_key("cycle_image_mode", "i")
            center_text = (
                f"[{k_comp}]{tr('Compose')} [{k_search}]{tr('Search')} [{k_sync}]{tr('Sync')} "
                f"[{k_thread}]{tr('Threads')} [{k_img}]{tr('Img')} [{k_help}]{tr('Help')}"
            )

        center_sec = StatusSection(
            center_text,
            style=Style().foreground(self.theme.fg_muted),
            priority=1,
        )
        right_sec = StatusSection(
            f"{tr('Msgs')}: {len(self.message_rows)}",
            style=Style().foreground(self.theme.accent_secondary),
            priority=3,
        )

        total_w = max(10, self.width)
        center_rendered = center_sec.render()
        center_w = string_width(center_rendered)
        right_rendered = right_sec.render()
        right_w = string_width(right_rendered)

        if total_w < 60:
            left_fallback: list[StatusSection] = []
            if self.is_syncing:
                spin_ch = self._get_sync_spinner_char()
                left_fallback.append(
                    StatusSection(
                        f" {spin_ch} {tr('SYNCING')} ",
                        style=Style()
                        .bold(True)
                        .foreground(self.theme.bg_primary)
                        .background(self.theme.accent_secondary),
                        priority=4,
                    )
                )
            return StatusBar(
                left=left_fallback,
                center=[center_sec],
                right=[right_sec],
                width=total_w,
                background=self.theme.bg_statusbar,
            ).view()

        # Reserve a fixed left slot and right margin independent of folder path length
        # so the shortcut menu stays anchored at a steady centered column during sync.
        min_left_slot = min(26, max(18, total_w // 4))
        right_reserve = max(right_w, 10)
        ideal_center = max(0, (total_w - center_w) // 2)
        target_start = max(ideal_center, min_left_slot + 1)

        if target_start + center_w + 1 + right_reserve <= total_w:
            center_start = target_start
            draw_center = center_rendered
        else:
            center_start = min_left_slot + 1
            avail_center = total_w - center_start - 1 - right_reserve
            draw_center = truncate_ansi(center_rendered, avail_center) if avail_center >= 8 else ""

        left_budget = max(0, center_start - 1)
        left_parts: list[str] = []
        used_left = 0

        if self.is_syncing:
            spin_ch = self._get_sync_spinner_char()
            sync_sec = StatusSection(
                f" {spin_ch} {tr('SYNCING')} ",
                style=Style()
                .bold(True)
                .foreground(self.theme.bg_primary)
                .background(self.theme.accent_secondary),
                priority=4,
            )
            sync_rendered = sync_sec.render()
            sync_w = string_width(sync_rendered)
            if sync_w <= left_budget:
                left_parts.append(sync_rendered)
                used_left = sync_w
            sep_w = 1 if left_parts else 0
            rem_for_prog = left_budget - used_left - sep_w - 2  # outer spaces on prog_sec
            if self.sync_progress_text and rem_for_prog >= 1:
                clean_prog = sanitize_terminal_text(self.sync_progress_text, multiline=False)
                short_prog = self._format_sync_footer_text(clean_prog, rem_for_prog)
                if short_prog:
                    prog_sec = StatusSection(
                        f" {short_prog} ",
                        style=Style().foreground(self.theme.fg_primary),
                        priority=2,
                    )
                    left_parts.append(prog_sec.render())
        else:
            folder_ctx = (
                tr("Unified Inbox")
                if self.active_account_id == "*" and self.active_folder == "INBOX"
                else (format_folder_display(self.active_folder) or self.active_folder)
            )
            clean_ctx = sanitize_terminal_text(folder_ctx, multiline=False)
            rem_for_ctx = left_budget - 2
            if clean_ctx and rem_for_ctx >= 1:
                short_ctx = self._compact_path_tail(clean_ctx, rem_for_ctx)
                if short_ctx:
                    ctx_sec = StatusSection(
                        f" {short_ctx} ",
                        style=Style().foreground(self.theme.fg_primary),
                        priority=2,
                    )
                    left_parts.append(ctx_sec.render())

        left_str = " ".join(left_parts)
        left_w = string_width(left_str)

        if draw_center:
            left_pad = max(1, center_start - left_w)
            draw_center_w = string_width(draw_center)
            right_pad = max(1, total_w - (left_w + left_pad + draw_center_w + right_w))
            bar = f"{left_str}{' ' * left_pad}{draw_center}{' ' * right_pad}{right_rendered}"
        else:
            gap = max(0, total_w - left_w - right_w)
            bar = f"{left_str}{' ' * gap}{right_rendered}"

        final_line = truncate_ansi(bar, total_w)
        line_w = string_width(final_line)
        if line_w < total_w:
            final_line += " " * (total_w - line_w)
        return Style().background(self.theme.bg_statusbar).render(final_line)
