"""Interactive modal dialogs for Compose, Fuzzy Search, Address Book, Sieve Filters, PGP, and Help."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from espresso import Cmd, KeyMsg, Model, MouseAction, MouseButton, MouseMsg, Msg
from espresso.beans import (
    DatePicker,
    DateSelectMsg,
    EchoMode,
    FilePicker,
    FileSelectMsg,
    MarkdownViewer,
    TabChangeMsg,
    Tabs,
    TabStyle,
    TextArea,
    TextInput,
    format_file_size,
)
from espresso.utils import highlight_matches_ansi
from espresso.crema import (
    DOUBLE_BORDER,
    ROUNDED_BORDER,
    Align,
    Style,
    join_vertical,
    string_width,
    truncate_ansi,
)

from espressomail.crypto.pgp import PGPManager
from espressomail.models.entities import (
    AccountConfig,
    Attachment,
    Contact,
    EmailMessage,
    Folder,
    PGPStatus,
    SecurityType,
    SieveFilterRule,
    SieveScript,
)
from espressomail.editor import COMMON_EDITORS
from espressomail.keymaps import KEYMAP_PRESETS, KeymapManager
from espressomail.protocols.carddav import CardDAVClient
from espressomail.protocols.icalendar import CalendarEvent
from espressomail.protocols.sieve import (
    ManageSieveClient,
    apply_sieve_rules_locally,
    compile_sieve_script,
    validate_sieve_script,
)
from espressomail.protocols.smtp_client import validate_account_credentials
from espressomail.i18n import (
    LANGUAGE_LABELS,
    SUPPORTED_LANGUAGES,
    get_language,
    normalize_language,
    set_language,
    tr,
)
from espressomail.search.fuzzy import FuzzySearchEngine, SearchResult
from espressomail.storage.database import LocalStore
from espressomail.themes.engine import COLOR_MODES, THEME_FAMILIES, THEMES, Theme, ThemeEngine
from espressomail.ui.formatter import format_email_body, sanitize_terminal_text


def pad_cell(text: str, target_width: int) -> str:
    """Safely truncate and pad text with spaces to exact visual cell width."""
    cut = truncate_ansi(text, target_width)
    w = string_width(cut)
    return cut + (" " * max(0, target_width - w))


# ---------------------------------------------------------------------------
# Modal Messages
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModalClosedMsg(Msg):
    """Emitted when a modal dialog is dismissed."""

    status_note: str = ""
    trigger_sync: bool = False


@dataclass(frozen=True)
class RSVPSubmittedMsg(Msg):
    """Emitted when user submits an RSVP response to a calendar invitation."""

    account: AccountConfig
    orig_message: EmailMessage
    event: CalendarEvent
    partstat: str  # "ACCEPTED", "DECLINED", "TENTATIVE"
    comment: str = ""



@dataclass(frozen=True)
class ComposeSubmittedMsg(Msg):
    """Emitted when the user sends or saves a draft from ComposeModal."""

    account: AccountConfig
    to_addrs: list[str]
    cc_addrs: list[str]
    subject: str
    body_text: str
    attachments: list[str]
    in_reply_to: str = ""
    references: list[str] = field(default_factory=list)
    pgp_sign: bool = False
    pgp_encrypt: bool = False
    is_draft: bool = False
    draft_id: str = ""
    render_markdown: bool = True


@dataclass(frozen=True)
class SearchSelectMessageMsg(Msg):
    """Emitted when a message is chosen from the Fuzzy Search modal."""

    message: EmailMessage


@dataclass(frozen=True)
class SearchRemoteMsg(Msg):
    """Emitted when the user initiates a remote IMAP search."""

    query: str
    account_id: str = "*"


@dataclass(frozen=True)
class ComposeToContactMsg(Msg):
    """Emitted when the user presses Enter/c on a contact in the Address Book."""

    recipient: str


@dataclass(frozen=True)
class PreferencesSavedMsg(Msg):
    """Emitted when user saves updated settings from PreferencesModal."""

    download_dir: str
    image_backend: str
    theme: str
    threading: bool
    show_raw_headers: bool
    sync_on_startup: bool
    allow_remote_images: bool
    folder_count_mode: str = "unread_only"
    fetch_batch_size: int = 50
    desktop_notifications: bool = True
    notification_sound: bool = False
    auto_sync_interval: int = 300
    imap_push_enabled: bool = True
    keymap_preset: str = "default"
    external_editor: str = "auto"
    icon_mode: str = "emoji"
    check_updates_startup: bool = True
    update_notice_mode: str = "toast"
    language: str = "en"
    show_splash_startup: bool = True



# ---------------------------------------------------------------------------
# 1. Compose / Reply / Forward / Draft Modal
# ---------------------------------------------------------------------------


class ComposeModal(Model):
    """Full-featured email composer with multi-account sender, attachments, drafts, and PGP."""

    def __init__(
        self,
        accounts: Sequence[AccountConfig],
        contacts: Sequence[Contact],
        theme: Theme,
        active_account_id: str = "",
        to_initial: str = "",
        cc_initial: str = "",
        subject_initial: str = "",
        body_initial: str = "",
        in_reply_to: str = "",
        references: Sequence[str] = (),
        draft_id: str = "",
        external_editor: str = "",
        plugin_manager: Any = None,
    ) -> None:
        self.accounts = list(accounts)
        self.contacts = list(contacts)
        self.theme = theme
        self.external_editor = external_editor
        self.plugin_manager = plugin_manager
        self.editor_status_msg = ""
        self.account_idx = 0
        for idx, acc in enumerate(self.accounts):
            if acc.id == active_account_id:
                self.account_idx = idx
                break

        self.in_reply_to = in_reply_to
        self.references = list(references)
        self.draft_id = draft_id

        styles = self.theme.text_input_styles()
        self.input_to = TextInput(placeholder="recipient@example.com", prompt="To:      ", **styles)
        self.input_to.value = to_initial
        self.input_cc = TextInput(placeholder="cc@example.com (optional)", prompt="Cc:      ", **styles)
        self.input_cc.value = cc_initial
        self.input_subject = TextInput(placeholder="Subject line...", prompt="Subject: ", **styles)
        self.input_subject.value = subject_initial

        self.editor = TextArea(
            placeholder="Write your message here...",
            width=68,
            height=10,
            show_line_numbers=False,
            **self.theme.text_area_styles(),
        )
        if body_initial:
            self.editor.value = body_initial
        elif self.active_account and self.active_account.signature:
            self.editor.value = f"\n\n{self.active_account.signature}"

        self.attachments: list[str] = []
        self.pgp_sign = bool(self.active_account and self.active_account.pgp_key_id)
        self.pgp_encrypt = False
        self.render_markdown = True
        self.preview_mode = False
        self.md_viewer = MarkdownViewer(
            content=self.editor.value or tr("(Empty body)"),
            width=60,
            height=10,
            show_scrollbar=True,
            show_footer=True,
        )
        self.show_file_picker = False
        self.file_picker = FilePicker(
            directory=".",
            show_hidden=False,
            file_allowed=True,
            dir_allowed=False,
            height=8,
            width=60,
        )
        # Focus indices: 0=From Account, 1=To, 2=Cc, 3=Subject, 4=Body Editor
        self.focus_idx = 4 if (to_initial and subject_initial) else 1
        self.autocomplete_idx = 0
        self._sync_focus()

    @property
    def active_account(self) -> AccountConfig | None:
        if not self.accounts:
            return None
        return self.accounts[self.account_idx % len(self.accounts)]

    def _sync_focus(self) -> None:
        inputs = [self.input_to, self.input_cc, self.input_subject]
        for idx, inp in enumerate(inputs, start=1):
            if self.focus_idx == idx:
                inp.focus()
            else:
                inp.blur()

    def _current_recipient_query(self) -> str:
        if self.focus_idx == 1:
            val = self.input_to.value
        elif self.focus_idx == 2:
            val = self.input_cc.value
        else:
            return ""
        parts = val.split(",")
        return parts[-1].strip()

    def _get_autocomplete_matches(self) -> list[Contact]:
        if self.focus_idx not in (1, 2):
            return []
        query = self._current_recipient_query().lower()
        if not query:
            return []
        matches: list[Contact] = []
        for c in self.contacts:
            if (
                query in c.name.lower()
                or query in c.email.lower()
                or (c.organization and query in c.organization.lower())
            ):
                matches.append(c)
        matches.sort(key=lambda c: (not c.favorite, -c.frequency, c.name.lower()))
        return matches[:5]

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[ComposeModal, Cmd | None]:
        if self.show_file_picker:
            if isinstance(msg, KeyMsg) and str(msg.key) == "esc":
                self.show_file_picker = False
                return self, None
            self.file_picker, cmd = self.file_picker.update(msg)
            if cmd is not None:
                res = cmd() if callable(cmd) else None
                if isinstance(res, FileSelectMsg) and not res.is_dir:
                    if str(res.path) not in self.attachments:
                        self.attachments.append(str(res.path))
                    self.show_file_picker = False
                    return self, None
            if isinstance(msg, FileSelectMsg) and not msg.is_dir:
                if str(msg.path) not in self.attachments:
                    self.attachments.append(str(msg.path))
                self.show_file_picker = False
                return self, None
            return self, cmd

        if isinstance(msg, KeyMsg):
            k = str(msg.key)
            if k == "esc":
                return self, lambda: ModalClosedMsg("Compose cancelled.")
            if k == "ctrl+a":
                self.show_file_picker = True
                return self, None
            if k == "ctrl+g":
                self.pgp_sign = not self.pgp_sign
                return self, None
            if k == "ctrl+e":
                self.pgp_encrypt = not self.pgp_encrypt
                return self, None
            if k == "ctrl+m":
                self.render_markdown = not self.render_markdown
                return self, None
            if k in ("f4", "ctrl+v", "alt+p"):
                self.preview_mode = not self.preview_mode
                return self, None
            if k in ("ctrl+o", "f6", "alt+e"):
                from espressomail.editor import edit_text_externally
                updated, err = edit_text_externally(self.editor.value, editor_cmd=self.external_editor)
                if err:
                    self.editor_status_msg = f"⚠ {err}"
                else:
                    self.editor.value = updated
                    self.editor_status_msg = "✔ Updated from external editor."
                return self, None
            if k == "ctrl+s":
                return self._emit_submit(is_draft=True)
            if k in ("f5", "ctrl+enter", "ctrl+x"):
                return self._emit_submit(is_draft=False)
            if k == "ctrl+t":
                from espressomail.plugins.hooks import PluginActionMsg
                return self, lambda: PluginActionMsg("deepl_translate", "deepl_translate_draft")
            if self.plugin_manager is not None:
                for act in self.plugin_manager.get_compose_actions(self):
                    if act.shortcut and act.shortcut.lower() == k.lower():
                        from espressomail.plugins.hooks import PluginActionMsg
                        return self, lambda a=act: PluginActionMsg("", a.action_id)

            if self.focus_idx in (1, 2):
                matches = self._get_autocomplete_matches()
                if matches:
                    if k in ("down", "ctrl+n"):
                        self.autocomplete_idx = (self.autocomplete_idx + 1) % len(matches)
                        return self, None
                    if k in ("up", "ctrl+p"):
                        self.autocomplete_idx = (self.autocomplete_idx - 1) % len(matches)
                        return self, None
                    if k in ("tab", "enter"):
                        selected = matches[self.autocomplete_idx % len(matches)]
                        target = self.input_to if self.focus_idx == 1 else self.input_cc
                        parts = [p.strip() for p in target.value.split(",")[:-1] if p.strip()]
                        parts.append(selected.formatted)
                        target.value = ", ".join(parts) + ", "
                        self.autocomplete_idx = 0
                        return self, None

            if k == "enter" and self.focus_idx in (1, 2, 3):
                self.focus_idx = (self.focus_idx + 1) % 5
                self._sync_focus()
                return self, None
            if k == "tab" and self.focus_idx < 4:
                self.focus_idx = (self.focus_idx + 1) % 5
                self._sync_focus()
                return self, None
            if k == "shift+tab":
                self.focus_idx = (self.focus_idx - 1) % 5
                self._sync_focus()
                return self, None
            if self.focus_idx == 0 and k in ("left", "right", "h", "l", "space"):
                if self.accounts:
                    step = 1 if k in ("right", "l", "space") else -1
                    self.account_idx = (self.account_idx + step) % len(self.accounts)
                return self, None

        if self.preview_mode:
            if isinstance(msg, KeyMsg):
                k_low = str(msg.key).lower()
                if k_low in ("up", "down", "pageup", "pagedown", "home", "end", "g", "j", "k"):
                    self.md_viewer, cmd = self.md_viewer.update(msg)
                    return self, cmd
            elif isinstance(msg, MouseMsg) and msg.button in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN):
                self.md_viewer, cmd = self.md_viewer.update(msg)
                return self, cmd

        if self.focus_idx == 1:
            self.input_to, cmd = self.input_to.update(msg)
            return self, cmd
        if self.focus_idx == 2:
            self.input_cc, cmd = self.input_cc.update(msg)
            return self, cmd
        if self.focus_idx == 3:
            self.input_subject, cmd = self.input_subject.update(msg)
            return self, cmd
        if self.focus_idx == 4:
            self.editor, cmd = self.editor.update(msg)
            return self, cmd

        return self, None

    def _emit_submit(self, is_draft: bool) -> tuple[ComposeModal, Cmd | None]:
        acc = self.active_account
        if acc is None:
            return self, lambda: ModalClosedMsg("No account configured.")
        to_list = [x.strip() for x in self.input_to.value.split(",") if x.strip()]
        cc_list = [x.strip() for x in self.input_cc.value.split(",") if x.strip()]
        subj = self.input_subject.value.strip() or "(No Subject)"
        body = self.editor.value
        return self, lambda: ComposeSubmittedMsg(
            account=acc,
            to_addrs=to_list,
            cc_addrs=cc_list,
            subject=subj,
            body_text=body,
            attachments=list(self.attachments),
            in_reply_to=self.in_reply_to,
            references=list(self.references),
            pgp_sign=self.pgp_sign,
            pgp_encrypt=self.pgp_encrypt,
            is_draft=is_draft,
            draft_id=self.draft_id,
            render_markdown=self.render_markdown,
        )

    def view(self, width: int = 80, height: int = 30) -> str:
        modal_w = min(114, max(68, width - 4))
        content_w = max(50, modal_w - 6)
        self.editor.width = content_w
        self.editor.height = max(12, min(28, height - 14))
        self.file_picker.width = content_w
        self.input_to.width = content_w
        self.input_cc.width = content_w
        self.input_subject.width = content_w

        if self.show_file_picker:
            picker_content = join_vertical(
                Align.LEFT,
                Style()
                .bold(True)
                .foreground(self.theme.accent_secondary)
                .render(tr("📎 Select File to Attach:")),
                "",
                self.file_picker.view(),
                "",
                Style()
                .foreground(self.theme.fg_muted)
                .render(truncate_ansi(tr("[↑/↓] Navigate   [Enter] Select File / Open Dir   [Backspace] Parent   [Esc] Cancel"), content_w)),
            )
            return self.theme.modal_style(modal_w, tr("Attach File")).render(picker_content)

        acc = self.active_account
        acc_label = f"{acc.name} <{acc.email}>" if acc else tr("None")
        from_style = (
            Style().bold(True).foreground(self.theme.accent_secondary)
            if self.focus_idx == 0
            else Style().foreground(self.theme.fg_primary)
        )
        from_row = truncate_ansi(f"{tr('From:    ')}◀ {from_style.render(acc_label)} ▶", content_w)

        sign_badge = (
            Style().bold(True).foreground(self.theme.pgp_verified_fg).render(tr("[x] Sign (Ctrl+G)"))
            if self.pgp_sign
            else Style().foreground(self.theme.fg_muted).render(tr("[ ] Sign (Ctrl+G)"))
        )
        enc_badge = (
            Style().bold(True).foreground(self.theme.pgp_warning_fg).render(tr("[x] Encrypt (Ctrl+E)"))
            if self.pgp_encrypt
            else Style().foreground(self.theme.fg_muted).render(tr("[ ] Encrypt (Ctrl+E)"))
        )
        md_badge = (
            Style().bold(True).foreground(self.theme.accent_primary).render(tr("[x] MD (Ctrl+M)"))
            if self.render_markdown
            else Style().foreground(self.theme.fg_muted).render(tr("[ ] MD (Ctrl+M)"))
        )
        preview_badge = (
            Style().bold(True).foreground(self.theme.accent_secondary).render(tr("[F4] Preview: ON"))
            if self.preview_mode
            else Style().foreground(self.theme.fg_muted).render(tr("[F4] Preview: OFF"))
        )
        ext_badge = Style().bold(True).foreground(self.theme.accent_secondary).render(tr("[Ctrl+O] Editor ($EDITOR)"))

        att_names: list[str] = []
        for p_str in self.attachments:
            p = Path(p_str)
            sz = format_file_size(p.stat().st_size) if p.exists() else "0 B"
            att_names.append(f"📎 {p.name} ({sz})")
        att_line = (
            Style().foreground(self.theme.attachment_fg).render(truncate_ansi("  ".join(att_names), max(20, content_w - 9)))
            if att_names
            else Style().foreground(self.theme.fg_muted).render(tr("(No attachments — Ctrl+A to attach)"))
        )

        to_view = self.input_to.view()
        cc_view = self.input_cc.view()
        matches = self._get_autocomplete_matches()
        if matches:
            chips = []
            for idx, c in enumerate(matches):
                disp = c.formatted
                if idx == (self.autocomplete_idx % len(matches)):
                    chip = Style().bold(True).reverse(True).foreground(self.theme.accent_primary).render(f" {disp} ")
                else:
                    chip = Style().foreground(self.theme.fg_secondary).render(f"[{disp}]")
                chips.append(chip)
            sugg_str = truncate_ansi(
                Style().foreground(self.theme.fg_muted).render(tr("         Suggestions (Tab/Enter): ")) + " ".join(chips),
                content_w,
            )
            if self.focus_idx == 1:
                to_view = f"{to_view}\n{sugg_str}"
            elif self.focus_idx == 2:
                cc_view = f"{cc_view}\n{sugg_str}"

        body_border_fg = (
            self.theme.border_focused if self.focus_idx == 4 else self.theme.border_unfocused
        )
        if self.preview_mode:
            viewer_h = max(6, self.editor.height)
            viewer_w = max(20, content_w - 4)
            self.md_viewer.set_size(viewer_w, viewer_h)
            self.md_viewer.set_content(self.editor.value or tr("(Empty body)"))
            preview_rendered = self.md_viewer.view()
            editor_box = (
                Style()
                .border(ROUNDED_BORDER)
                .border_foreground(self.theme.accent_secondary)
                .border_background(self.theme.bg_primary)
                .background(self.theme.bg_primary)
                .border_title(f" 👁 {tr('Markdown Live Preview (F4 to edit)')} ", align=Align.LEFT)
                .width(content_w)
                .render(preview_rendered)
            )
        else:
            editor_box = (
                Style()
                .border(ROUNDED_BORDER)
                .border_foreground(body_border_fg)
                .border_background(self.theme.bg_primary)
                .background(self.theme.bg_primary)
                .border_title(f" {tr('Message Body (Markdown supported)')} ", align=Align.LEFT)
                .width(content_w)
                .render(self.editor.view())
            )

        footer_text = tr("[F5] Send  [Ctrl+S] Draft  [Ctrl+O] Editor  [Ctrl+T] Translate  [Ctrl+B] Polish  [Ctrl+L] Grammar  [F4] Preview  [Esc] Close")
        footer = Style().foreground(self.theme.fg_muted).render(truncate_ansi(footer_text, content_w))

        badge_line_1 = f"{sign_badge}   {enc_badge}   {md_badge}"
        trans_badge = Style().bold(True).foreground(self.theme.accent_primary).render(tr("[Ctrl+T] Translate"))
        ai_badge = Style().bold(True).foreground(self.theme.accent_secondary).render(tr("[Ctrl+B] AI Polish"))
        lt_badge = Style().bold(True).foreground(self.theme.accent_primary).render(tr("[Ctrl+L] Grammar"))
        badge_line_2 = f"{preview_badge}   {ext_badge}   {trans_badge}   {ai_badge}   {lt_badge}"
        if string_width(f"{badge_line_1}   {badge_line_2}") <= content_w:
            badges_row = [f"{badge_line_1}   {badge_line_2}"]
        else:
            badges_row = [badge_line_1, truncate_ansi(badge_line_2, content_w)]

        content_rows = [
            from_row,
            to_view,
            cc_view,
            self.input_subject.view(),
            *badges_row,
            f"{tr('Files:   ')}{att_line}",
        ]
        if self.editor_status_msg:
            content_rows.append(Style().foreground(self.theme.accent_secondary).render(truncate_ansi(self.editor_status_msg, content_w)))
        content_rows.extend([editor_box, footer])

        content = join_vertical(Align.LEFT, *content_rows)
        return self.theme.modal_style(modal_w, f"✉️ {tr('Compose Email')}").render(content)


# ---------------------------------------------------------------------------
# 2. Fast Fuzzy Search Modal
# ---------------------------------------------------------------------------


class SearchModal(Model):
    """Interactive live fuzzy search modal across all local SQLite messages."""

    def __init__(self, store: LocalStore, theme: Theme, initial_query: str = "") -> None:
        self.store = store
        self.engine = FuzzySearchEngine(store)
        self.theme = theme
        self.query_input = TextInput(
            placeholder=tr("Type fuzzy query or operators (from:elena has:attachment is:unread)..."),
            prompt=f"🔍 {tr('Search')}: ",
            **self.theme.text_input_styles(),
        )
        self.query_input.value = initial_query
        self.query_input.focus()
        self.results: list[SearchResult] = []
        self.cursor = 0
        self.scroll_offset = 0
        self.page_size = 8
        self.status_msg = ""
        self.last_app_w = 80
        self.last_app_h = 24
        self.last_modal_w = 74
        self.last_modal_h = 20
        self.last_pos_x = 3
        self.last_pos_y = 2
        self.result_line_to_index: dict[int, int] = {}
        import datetime

        self.show_date_picker = False
        self.date_picker = DatePicker(
            value=datetime.date.today(),
            border_foreground=self.theme.accent_primary,
        )
        self._refresh_results(reset_cursor=True)

    def _adjust_scroll(self) -> None:
        if not self.results:
            self.cursor = 0
            self.scroll_offset = 0
            return
        self.cursor = max(0, min(self.cursor, len(self.results) - 1))
        effective_page = max(1, self.page_size)
        if self.cursor < self.scroll_offset:
            self.scroll_offset = self.cursor
        elif self.cursor >= self.scroll_offset + effective_page:
            self.scroll_offset = self.cursor - effective_page + 1
        max_scroll = max(0, len(self.results) - effective_page)
        self.scroll_offset = max(0, min(self.scroll_offset, max_scroll))

    def _refresh_results(self, reset_cursor: bool = False) -> None:
        self.results = self.engine.search(self.query_input.value, limit=100)
        if reset_cursor or not self.results:
            self.cursor = 0
            self.scroll_offset = 0
        else:
            self.cursor = min(self.cursor, max(0, len(self.results) - 1))
            self._adjust_scroll()

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[SearchModal, Cmd | None]:
        if self.show_date_picker:
            if isinstance(msg, KeyMsg) and str(msg.key).lower() == "esc":
                self.show_date_picker = False
                return self, None
            self.date_picker, cmd = self.date_picker.update(msg)
            selected_date = None
            if isinstance(msg, DateSelectMsg):
                selected_date = msg.date
            elif cmd is not None:
                res = cmd() if callable(cmd) else None
                if isinstance(res, DateSelectMsg):
                    selected_date = res.date
            if selected_date is not None:
                dt_str = selected_date.isoformat()
                q = self.query_input.value.strip()
                tag = f"before:{dt_str}" if "since:" in q else f"since:{dt_str}"
                self.query_input.value = f"{q} {tag}".strip()
                self.show_date_picker = False
                self._refresh_results(reset_cursor=True)
                return self, None
            return self, cmd

        if isinstance(msg, KeyMsg):
            k = str(msg.key).lower()
            if k == "esc":
                return self, lambda: ModalClosedMsg()
            if k in ("ctrl+d", "f3"):
                self.show_date_picker = not self.show_date_picker
                return self, None
            if k in ("ctrl+r", "f5"):
                q = self.query_input.value.strip()
                if q:
                    self.status_msg = tr("⟳ Searching remote IMAP servers (MULTISEARCH)...")
                    return self, lambda: SearchRemoteMsg(query=q)
                return self, None
            if k == "down":
                if self.results:
                    self.cursor = min(len(self.results) - 1, self.cursor + 1)
                    self._adjust_scroll()
                return self, None
            if k == "up":
                if self.results:
                    self.cursor = max(0, self.cursor - 1)
                    self._adjust_scroll()
                return self, None
            if k in ("pagedown", "pgdown"):
                if self.results:
                    self.cursor = min(len(self.results) - 1, self.cursor + max(1, self.page_size))
                    self._adjust_scroll()
                return self, None
            if k in ("pageup", "pgup"):
                if self.results:
                    self.cursor = max(0, self.cursor - max(1, self.page_size))
                    self._adjust_scroll()
                return self, None
            if k == "ctrl+home":
                if self.results:
                    self.cursor = 0
                    self._adjust_scroll()
                return self, None
            if k == "ctrl+end":
                if self.results:
                    self.cursor = max(0, len(self.results) - 1)
                    self._adjust_scroll()
                return self, None
            if k == "enter":
                if self.results and 0 <= self.cursor < len(self.results):
                    chosen = self.results[self.cursor].message
                    return self, lambda: SearchSelectMessageMsg(chosen)
                return self, None

        if isinstance(msg, MouseMsg):
            if msg.button == MouseButton.WHEEL_UP:
                if self.results:
                    self.cursor = max(0, self.cursor - 1)
                    self._adjust_scroll()
                return self, None
            if msg.button == MouseButton.WHEEL_DOWN:
                if self.results:
                    self.cursor = min(len(self.results) - 1, self.cursor + 1)
                    self._adjust_scroll()
                return self, None
            if msg.action in (MouseAction.PRESS, MouseAction.DOUBLE_CLICK) and msg.button == MouseButton.LEFT:
                rel_x = msg.x - getattr(self, "last_pos_x", 0)
                rel_y = msg.y - getattr(self, "last_pos_y", 0)
                if 0 <= rel_x < getattr(self, "last_modal_w", 80) and 0 <= rel_y < getattr(self, "last_modal_h", 24):
                    content_y = rel_y - 2
                    if hasattr(self, "result_line_to_index") and content_y in self.result_line_to_index:
                        clicked_idx = self.result_line_to_index[content_y]
                        if msg.action == MouseAction.DOUBLE_CLICK or self.cursor == clicked_idx:
                            chosen = self.results[clicked_idx].message
                            return self, lambda: SearchSelectMessageMsg(chosen)
                        else:
                            self.cursor = clicked_idx
                            self._adjust_scroll()
                            return self, None

        prev_val = self.query_input.value
        self.query_input, cmd = self.query_input.update(msg)
        if self.query_input.value != prev_val:
            self._refresh_results(reset_cursor=True)
        return self, cmd

    def view(self, width: int = 80, height: int = 24) -> str:
        self.last_app_w = width
        self.last_app_h = height
        modal_w = min(84, max(58, width - 6))
        modal_h = min(24, max(16, height - 4)) if height >= 20 else max(12, height - 2)
        self.last_modal_w = modal_w
        self.last_modal_h = modal_h
        self.last_pos_x = max(0, (width - modal_w) // 2)
        self.last_pos_y = max(0, (height - modal_h) // 2)

        inner_w = modal_w - 6
        inner_h = modal_h - 4
        self.query_input.width = inner_w
        self.result_line_to_index = {}

        tips_raw = tr("Operators: from:<name>  to:<addr>  subject:<word>  body:<text>  since:<YYYY-MM-DD>  before:<YYYY-MM-DD>  att:<file>  has:attachment  is:unread")
        if inner_w >= string_width(tips_raw):
            tips_content = tips_raw
            tips_lines_count = 1
        else:
            tips_line_1 = truncate_ansi(tr("Operators: from:<name>  to:<addr>  subject:<word>  body:<text>"), inner_w)
            tips_line_2 = truncate_ansi("           since:<YYYY-MM-DD>  before:<YYYY-MM-DD>  att:<file>  has:attachment  is:unread", inner_w)
            tips_content = f"{tips_line_1}\n{tips_line_2}"
            tips_lines_count = 2
        tips = Style().foreground(self.theme.fg_muted).render(tips_content)

        status_line = ""
        status_lines_count = 0
        if self.status_msg:
            status_line = Style().bold(True).foreground(self.theme.accent_secondary).render(
                truncate_ansi(self.status_msg, inner_w)
            )
            status_lines_count = 1

        overhead = 1 + tips_lines_count + 1 + 1 + 1 + status_lines_count
        list_height = max(3, inner_h - overhead)
        self.page_size = max(2, list_height - 1)
        self._adjust_scroll()

        if self.show_date_picker:
            dp_lines = self.date_picker.view().split("\n")
            content_elements = [self.query_input.view(), ""]
            content_elements.extend(dp_lines)
            while len(content_elements) < inner_h - 2:
                content_elements.append(" " * inner_w)
            dp_footer = Style().foreground(self.theme.fg_muted).render(
                truncate_ansi(tr("Pick Date Filter (Enter: Apply, Esc: Cancel)"), inner_w)
            )
            content_elements.extend(["", dp_footer])
            content = "\n".join(content_elements[:inner_h])
            return (
                self.theme.modal_style(modal_w, f"🔍 {tr('Instant Full-Text & Fuzzy Database Search')} (FTS5)")
                .height(modal_h)
                .render(content)
            )

        raw_q = self.query_input.value.strip()
        search_terms = [
            t.strip()
            for t in raw_q.split()
            if t.strip()
            and not any(
                t.lower().startswith(p)
                for p in ("from:", "to:", "subject:", "body:", "att:", "has:", "is:", "since:", "before:")
            )
        ]

        has_scrollbar = len(self.results) > self.page_size
        content_w = inner_w - 2 if has_scrollbar else inner_w

        raw_rows: list[tuple[str, int | None]] = []
        if not self.results:
            empty_msg = Style().italic(True).foreground(self.theme.fg_muted).render(
                pad_cell(tr("  No matching emails found in local SQLite database."), content_w)
            )
            raw_rows.append((empty_msg, None))
        else:
            visible_slice = self.results[self.scroll_offset : self.scroll_offset + self.page_size]
            for rel_idx, hit in enumerate(visible_slice):
                abs_idx = self.scroll_offset + rel_idx
                m = hit.message
                is_cursor = (abs_idx == self.cursor)
                marker = "▸ " if is_cursor else "  "
                score_badge = f"[{int(hit.score)}%]"
                fields_str = f"({','.join(hit.matched_fields[:2])})" if hit.matched_fields else ""
                meta_suffix = f"{score_badge} {fields_str}".strip()

                date_cell = pad_cell(m.short_date, 6)
                sender_cell = pad_cell(m.sender_short, 16)
                avail_subj = max(8, content_w - 2 - 6 - 3 - 16 - 3 - string_width(meta_suffix) - 1)
                subj_cell = pad_cell(m.subject, avail_subj)

                line = f"{marker}{date_cell} │ {sender_cell} │ {subj_cell} {meta_suffix}".rstrip()
                padded = pad_cell(line, content_w)
                if is_cursor:
                    styled_line = (
                        Style()
                        .bold(True)
                        .foreground(self.theme.bg_primary)
                        .background(self.theme.accent_primary)
                        .render(padded)
                    )
                else:
                    styled_line = Style().foreground(self.theme.fg_primary).render(padded)
                raw_rows.append((styled_line, abs_idx))

                if is_cursor and hit.snippet and list_height >= 3:
                    snippet_line = f"    ↳ {hit.snippet.strip()}"
                    for t in search_terms:
                        if len(t) >= 2:
                            snippet_line = highlight_matches_ansi(
                                snippet_line,
                                t,
                                Style().bold(True).foreground(self.theme.accent_primary),
                            )
                    styled_snippet = (
                        Style()
                        .italic(True)
                        .foreground(self.theme.accent_secondary)
                        .render(pad_cell(snippet_line, content_w))
                    )
                    raw_rows.append((styled_snippet, abs_idx))

        raw_rows = raw_rows[:list_height]
        while len(raw_rows) < list_height:
            raw_rows.append((Style().render(" " * content_w), None))

        track_char = Style().foreground(self.theme.border_unfocused).render("│")
        thumb_char = Style().bold(True).foreground(self.theme.accent_primary).render("█")

        if has_scrollbar:
            total_items = len(self.results)
            capacity = self.page_size
            track_len = list_height
            thumb_size = max(1, int(round(track_len * (capacity / total_items))))
            max_scroll = max(1, total_items - capacity)
            ratio = min(1.0, max(0.0, self.scroll_offset / max_scroll))
            thumb_top = int(round(ratio * (track_len - thumb_size)))
            thumb_bottom = min(track_len, thumb_top + thumb_size)

        final_rows: list[str] = []
        for i in range(list_height):
            row_content, abs_idx = raw_rows[i]
            if has_scrollbar:
                sb = thumb_char if (thumb_top <= i < thumb_bottom) else track_char
                final_rows.append(f"{row_content} {sb}")
            else:
                final_rows.append(row_content)

        list_start_line = 1 + tips_lines_count + 1
        for i in range(list_height):
            _, abs_idx = raw_rows[i]
            if abs_idx is not None:
                self.result_line_to_index[list_start_line + i] = abs_idx

        if has_scrollbar:
            scroll_info = tr("Showing {start}–{end} of {total} matches").format(
                start=self.scroll_offset + 1,
                end=min(len(self.results), self.scroll_offset + self.page_size),
                total=len(self.results),
            )
            shortcuts = tr("[Ctrl+D] Date   [Ctrl+R] Remote   [↑/↓/PgUp/PgDn] Scroll   [Enter] Open   [Esc] Close")
            footer_text = f"{scroll_info} [FTS5]   {shortcuts}"
        else:
            footer_text = f"{len(self.results)} {tr('matches [FTS5]   [Ctrl+D] Date Filter   [Ctrl+R] Remote IMAP   [↑/↓] Navigate   [Enter] Open   [Esc] Close')}"
        footer = Style().foreground(self.theme.fg_muted).render(truncate_ansi(footer_text, inner_w))

        content_elements = [self.query_input.view(), tips, ""]
        content_elements.extend(final_rows)
        content_elements.append("")
        if status_line:
            content_elements.append(status_line)
        content_elements.append(footer)

        content = "\n".join(content_elements[:inner_h])
        return (
            self.theme.modal_style(modal_w, f"🔍 {tr('Instant Full-Text & Fuzzy Database Search')} (FTS5)")
            .height(modal_h)
            .render(content)
        )


# ---------------------------------------------------------------------------
# 3. Local Address Book Modal
# ---------------------------------------------------------------------------


class AddressBookModal(Model):
    """Local address book manager with vertical viewport scrolling, mouse navigation, and contact management."""

    def __init__(self, store: LocalStore, theme: Theme) -> None:
        self.store = store
        self.theme = theme
        self.contacts: list[Contact] = self.store.list_contacts()
        self.cursor = 0
        self.scroll = 0
        self.page_size = 10
        self.adding_mode = False
        self.status_msg = ""
        styles = self.theme.text_input_styles()
        self.input_name = TextInput(placeholder="Ada Lovelace", prompt="Name:  ", **styles)
        self.input_email = TextInput(placeholder="ada@analytical.org", prompt="Email: ", **styles)
        self.input_org = TextInput(placeholder="Organization", prompt="Org:   ", **styles)
        self.add_focus = 0
        self._adjust_scroll()

    def _adjust_scroll(self) -> None:
        if not self.contacts:
            self.cursor = 0
            self.scroll = 0
            return
        self.cursor = max(0, min(self.cursor, len(self.contacts) - 1))
        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + self.page_size:
            self.scroll = self.cursor - self.page_size + 1
        max_scroll = max(0, len(self.contacts) - self.page_size)
        self.scroll = max(0, min(self.scroll, max_scroll))

    def _refresh(self) -> None:
        self.contacts = self.store.list_contacts()
        self.cursor = min(self.cursor, max(0, len(self.contacts) - 1))
        self._adjust_scroll()

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[AddressBookModal, Cmd | None]:
        if self.adding_mode:
            fields = [self.input_name, self.input_email, self.input_org]
            if isinstance(msg, KeyMsg):
                k = str(msg.key)
                if k == "esc":
                    self.adding_mode = False
                    return self, None
                if k in ("tab", "down"):
                    self.add_focus = (self.add_focus + 1) % 3
                    for i, f in enumerate(fields):
                        f.focus() if i == self.add_focus else f.blur()
                    return self, None
                if k == "enter":
                    if self.input_email.value.strip() and "@" in self.input_email.value:
                        c = Contact(
                            id=f"contact:{uuid.uuid4().hex[:8]}",
                            name=self.input_name.value.strip() or self.input_email.value.strip(),
                            email=self.input_email.value.strip(),
                            organization=self.input_org.value.strip(),
                            favorite=True,
                            frequency=1,
                        )
                        self.store.save_contact(c)
                        self.adding_mode = False
                        self._refresh()
                    return self, None

            fields[self.add_focus], cmd = fields[self.add_focus].update(msg)
            return self, cmd

        if isinstance(msg, KeyMsg):
            k = str(msg.key)
            if k in ("esc", "q"):
                return self, lambda: ModalClosedMsg()
            if k in ("down", "j") and self.contacts:
                self.cursor = (self.cursor + 1) % len(self.contacts)
                self._adjust_scroll()
                return self, None
            if k in ("up", "k") and self.contacts:
                self.cursor = (self.cursor - 1) % len(self.contacts)
                self._adjust_scroll()
                return self, None
            if k in ("page_down", "pgdown") and self.contacts:
                self.cursor = min(len(self.contacts) - 1, self.cursor + self.page_size)
                self._adjust_scroll()
                return self, None
            if k in ("page_up", "pgup") and self.contacts:
                self.cursor = max(0, self.cursor - self.page_size)
                self._adjust_scroll()
                return self, None
            if k == "home" and self.contacts:
                self.cursor = 0
                self._adjust_scroll()
                return self, None
            if k == "end" and self.contacts:
                self.cursor = max(0, len(self.contacts) - 1)
                self._adjust_scroll()
                return self, None
            if k == "a":
                self.adding_mode = True
                self.add_focus = 0
                self.input_name.value = ""
                self.input_email.value = ""
                self.input_org.value = ""
                self.input_name.focus()
                self.input_email.blur()
                self.input_org.blur()
                return self, None
            if k == "d" and self.contacts:
                target = self.contacts[self.cursor]
                self.store.delete_contact(target.id)
                self._refresh()
                self.status_msg = f"Deleted contact {target.name}."
                return self, None
            if k == "s":
                accounts = self.store.list_accounts()
                carddav_acc = next((a for a in accounts if a.carddav_url), None)
                if carddav_acc and carddav_acc.carddav_url:
                    try:
                        client = CardDAVClient(
                            url=carddav_acc.carddav_url,
                            username=carddav_acc.carddav_username or carddav_acc.email,
                            password=carddav_acc.carddav_password or carddav_acc.imap_password,
                        )
                        down, up, summary = client.sync_contacts(self.store)
                        self._refresh()
                        self.status_msg = summary
                    except Exception as exc:
                        self.status_msg = f"CardDAV sync failed: {exc}"
                else:
                    self.status_msg = tr("CardDAV server not configured. Set CardDAV URL in Account Settings.")
                return self, None
            if k in ("enter", "c") and self.contacts:
                target = self.contacts[self.cursor]
                return self, lambda: ComposeToContactMsg(target.formatted)

        if isinstance(msg, MouseMsg) and self.contacts:
            if msg.button == MouseButton.WHEEL_UP:
                self.cursor = max(0, self.cursor - 1)
                self._adjust_scroll()
                return self, None
            if msg.button == MouseButton.WHEEL_DOWN:
                self.cursor = min(len(self.contacts) - 1, self.cursor + 1)
                self._adjust_scroll()
                return self, None

        return self, None

    def view(self, width: int = 80) -> str:
        self._adjust_scroll()
        modal_w = min(78, max(54, width - 8))
        inner_w = modal_w - 6

        if self.adding_mode:
            form_view = join_vertical(
                Align.LEFT,
                Style().bold(True).foreground(self.theme.accent_secondary).render(tr("Add New Contact:")),
                "",
                self.input_name.view(),
                self.input_email.view(),
                self.input_org.view(),
                "",
                Style().foreground(self.theme.fg_muted).render(tr("[Tab] Next Field   [Enter] Save Contact   [Esc] Cancel")),
            )
            return self.theme.modal_style(modal_w, f"📇 {tr('Local Address Book')}").render(form_view)

        rows: list[str] = []
        visible = self.contacts[self.scroll : self.scroll + self.page_size]
        for rel_idx, c in enumerate(visible):
            abs_idx = self.scroll + rel_idx
            fav = "★ " if c.favorite else "  "
            pgp_badge = "🔑PGP" if c.pgp_fingerprint else "     "
            col_name = pad_cell(c.name, 20)
            col_email = pad_cell(c.email, 24)
            col_org = pad_cell(c.organization, 12)
            line = f" {fav}{col_name} │ {col_email} │ {col_org} {pgp_badge}"
            truncated = truncate_ansi(line, inner_w)
            if abs_idx == self.cursor:
                rows.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.bg_primary)
                    .background(self.theme.accent_primary)
                    .width(inner_w)
                    .render(truncated)
                )
            else:
                rows.append(Style().foreground(self.theme.fg_primary).render(truncated))

        if not rows:
            rows.append(Style().italic(True).foreground(self.theme.fg_muted).render(tr("  Address book is empty.")))

        scroll_indicator = ""
        if len(self.contacts) > self.page_size:
            scroll_indicator = (
                f"Showing {self.scroll + 1}–{min(len(self.contacts), self.scroll + self.page_size)} of {len(self.contacts)} {tr('contacts')}"
            )

        footer_text = tr(
            "[↑/↓/PgUp/PgDn] Scroll   [s] Sync CardDAV   [Enter/c] Compose   [a] Add   [d] Delete   [Esc] Close"
        )
        footer_elements = [
            Style().foreground(self.theme.fg_muted).render(truncate_ansi(footer_text, inner_w))
        ]
        if self.status_msg:
            footer_elements.insert(0, Style().bold(True).foreground(self.theme.pgp_verified_fg).render(truncate_ansi(self.status_msg, inner_w)))
        if scroll_indicator:
            footer_elements.insert(0, Style().foreground(self.theme.accent_secondary).render(truncate_ansi(scroll_indicator, inner_w)))

        title = f"📇 {tr('Local Address Book')} ({len(self.contacts)} {tr('contacts')})" if self.contacts else f"📇 {tr('Local Address Book')}"
        content = join_vertical(Align.LEFT, "\n".join(rows), "", *footer_elements)
        return self.theme.modal_style(modal_w, title).render(content)


# ---------------------------------------------------------------------------
# 4. Sieve Filters Manager Modal
# ---------------------------------------------------------------------------


class SieveModal(Model):
    """Interactive Sieve filter configurator, RFC 5228 compiler, editor, and local rule runner."""

    def __init__(self, store: LocalStore, theme: Theme, active_account_id: str = "acc_work") -> None:
        self.store = store
        self.theme = theme
        self.active_account_id = active_account_id if active_account_id != "*" else "acc_work"
        self.rules: list[SieveFilterRule] = self.store.list_sieve_rules()
        self.cursor = 0
        self.scroll = 0
        self.page_size = 5
        self.adding_rule = False
        self.editor_focused = True
        self.status_banner = tr("RFC 5228 Sieve Script valid and ready.")
        styles = self.theme.text_input_styles()
        self.input_name = TextInput(placeholder="Filter Name", prompt="Rule Name:   ", **styles)
        self.input_field = TextInput(placeholder="From / Subject / X-Spam-Flag", prompt="Header/Field:", **styles)
        self.input_pattern = TextInput(placeholder="Match substring", prompt="Pattern:     ", **styles)
        self.input_folder = TextInput(placeholder="Archive / Trash / INBOX", prompt="Target Folder:", **styles)
        self.add_focus = 0

        self.script_editor = TextArea(
            placeholder="Write RFC 5228 Sieve script here...",
            width=100,
            height=12,
            show_line_numbers=True,
            **self.theme.text_area_styles(),
        )
        self.script_editor.focus()
        active_s = self.store.get_active_sieve_script(self.active_account_id)
        if active_s and active_s.content:
            self.script_editor.value = active_s.content.expandtabs(4)
        elif self.rules:
            self.script_editor.value = compile_sieve_script(self.rules).expandtabs(4)
        else:
            self.script_editor.value = (
                'require ["fileinto", "imap4flags"];\n\n'
                '# Sieve filter rules for EspressoMail\n'
                'if header :contains "Subject" "Alert" {\n'
                '    fileinto "Archive";\n'
                '    stop;\n'
                '}\n'
            )
        self._adjust_scroll()

    def _adjust_scroll(self) -> None:
        if not self.rules:
            self.cursor = 0
            self.scroll = 0
            return
        self.cursor = max(0, min(self.cursor, len(self.rules) - 1))
        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + self.page_size:
            self.scroll = self.cursor - self.page_size + 1
        max_scroll = max(0, len(self.rules) - self.page_size)
        self.scroll = max(0, min(self.scroll, max_scroll))

    def _refresh(self) -> None:
        self.rules = self.store.list_sieve_rules()
        self.cursor = min(self.cursor, max(0, len(self.rules) - 1))
        self._adjust_scroll()
        active_s = self.store.get_active_sieve_script(self.active_account_id)
        if active_s and active_s.content:
            self.script_editor.value = active_s.content.expandtabs(4)

    def init(self) -> Cmd | None:
        return None

    def _save_active_script(self) -> None:
        expanded_content = self.script_editor.value.expandtabs(4)
        ok, errs = validate_sieve_script(expanded_content)
        if not ok:
            self.status_banner = f"✖ Sieve syntax error: {'; '.join(errs)}"
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        script_id = f"sieve:{self.active_account_id}:active"
        self.store.save_sieve_script(
            SieveScript(
                id=script_id,
                account_id=self.active_account_id,
                name="active.sieve",
                content=expanded_content,
                active=True,
                updated_at=now_iso,
            )
        )
        accounts = self.store.list_accounts()
        target_acc = next((a for a in accounts if a.id == self.active_account_id), None)
        if target_acc and target_acc.sieve_host:
            try:
                client = ManageSieveClient(target_acc)
                client.connect()
                client.put_script("active.sieve", expanded_content, activate=True)
                client.close()
                self.status_banner = tr("✔ Saved and uploaded active Sieve script to server.")
            except Exception as ex:
                self.status_banner = f"Saved script locally (upload notice: {ex})"
        else:
            self.status_banner = tr("✔ Saved script locally.")

    def _sync_from_server(self) -> None:
        accounts = self.store.list_accounts()
        target_acc = next((a for a in accounts if a.id == self.active_account_id), None)
        if not target_acc and accounts:
            target_acc = accounts[0]
        if target_acc and target_acc.sieve_host:
            try:
                client = ManageSieveClient(target_acc)
                client.connect()
                remote_scripts = client.list_scripts()
                active_name = ""
                for s_name, is_act in remote_scripts:
                    if is_act:
                        active_name = s_name
                        break
                if not active_name and remote_scripts:
                    active_name = remote_scripts[0][0]

                if active_name:
                    fetched_script = client.get_script(active_name)
                    now_iso = datetime.now(timezone.utc).isoformat()
                    self.store.save_sieve_script(
                        SieveScript(
                            id=f"sieve:{target_acc.id}:{active_name}",
                            account_id=target_acc.id,
                            name=active_name,
                            content=fetched_script,
                            active=True,
                            updated_at=now_iso,
                        )
                    )
                    self._refresh()
                    self.script_editor.value = fetched_script.expandtabs(4)
                    self.status_banner = (
                        f"✔ Synchronized script '{active_name}' ({len(fetched_script.splitlines())} lines) from server."
                    )
                else:
                    ok, msg_text = client.sync_script_with_server(self.store)
                    self._refresh()
                    self.status_banner = msg_text
                client.close()
            except Exception as ex:
                self.status_banner = f"ManageSieve sync failed: {ex}"
        else:
            self.status_banner = tr("No ManageSieve host configured for this account.")

    def update(self, msg: Msg) -> tuple[SieveModal, Cmd | None]:
        if self.adding_rule:
            fields = [self.input_name, self.input_field, self.input_pattern, self.input_folder]
            if isinstance(msg, KeyMsg):
                k = str(msg.key)
                if k == "esc":
                    self.adding_rule = False
                    return self, None
                if k in ("tab", "down"):
                    self.add_focus = (self.add_focus + 1) % len(fields)
                    for i, f in enumerate(fields):
                        f.focus() if i == self.add_focus else f.blur()
                    return self, None
                if k == "enter":
                    pat = self.input_pattern.value.strip()
                    if pat:
                        new_rule = SieveFilterRule(
                            id=f"rule_{uuid.uuid4().hex[:8]}",
                            account_id=self.active_account_id,
                            name=self.input_name.value.strip() or f"Filter {pat}",
                            enabled=True,
                            field=self.input_field.value.strip() or "From",
                            comparator="contains",
                            pattern=pat,
                            action="fileinto",
                            action_arg=self.input_folder.value.strip() or "Archive",
                            stop_processing=True,
                        )
                        self.store.save_sieve_rule(new_rule)
                        self.adding_rule = False
                        self._refresh()
                        # Also update editor preview if rules compiled
                        self.script_editor.value = compile_sieve_script(self.rules)
                        self.status_banner = f"Added Sieve rule '{new_rule.name}'."
                    return self, None

            fields[self.add_focus], cmd = fields[self.add_focus].update(msg)
            return self, cmd

        if self.editor_focused:
            if isinstance(msg, KeyMsg):
                k = str(msg.key)
                if k in ("esc", "shift+tab"):
                    self.editor_focused = False
                    self.script_editor.blur()
                    return self, None
                if k == "ctrl+s":
                    self._save_active_script()
                    return self, None
                if k in ("ctrl+u", "f5"):
                    self._sync_from_server()
                    return self, None

            if isinstance(msg, MouseMsg):
                if msg.button in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN):
                    self.script_editor, cmd = self.script_editor.update(msg)
                    return self, cmd
                if msg.action in (MouseAction.PRESS, MouseAction.DOUBLE_CLICK):
                    rules_y0, rules_y1 = getattr(self, "_layout_rules_y", (2, 8))
                    if rules_y0 <= msg.y < rules_y1 and self.rules:
                        clicked_rel = msg.y - rules_y0
                        clicked_abs = self.scroll + clicked_rel
                        if 0 <= clicked_abs < len(self.rules):
                            self.cursor = clicked_abs
                            self.editor_focused = False
                            self.script_editor.blur()
                            return self, None

            self.script_editor, cmd = self.script_editor.update(msg)
            return self, cmd

        if isinstance(msg, MouseMsg):
            if msg.button == MouseButton.WHEEL_UP and self.rules:
                self.cursor = max(0, self.cursor - 1)
                self._adjust_scroll()
                return self, None
            if msg.button == MouseButton.WHEEL_DOWN and self.rules:
                self.cursor = min(len(self.rules) - 1, self.cursor + 1)
                self._adjust_scroll()
                return self, None
            if msg.action in (MouseAction.PRESS, MouseAction.DOUBLE_CLICK):
                rules_y0, rules_y1 = getattr(self, "_layout_rules_y", (2, 8))
                if rules_y0 <= msg.y < rules_y1 and self.rules:
                    clicked_rel = msg.y - rules_y0
                    clicked_abs = self.scroll + clicked_rel
                    if 0 <= clicked_abs < len(self.rules):
                        self.cursor = clicked_abs
                        self._adjust_scroll()
                        return self, None
                else:
                    self.editor_focused = True
                    self.script_editor.focus()
                    inner_x, inner_y = getattr(self, "_layout_editor_inner", (0, 0))
                    rel_msg = MouseMsg(
                        x=max(0, msg.x - inner_x),
                        y=max(0, msg.y - inner_y),
                        button=msg.button,
                        action=msg.action,
                        ctrl=msg.ctrl,
                        alt=msg.alt,
                        shift=msg.shift,
                    )
                    self.script_editor, cmd = self.script_editor.update(rel_msg)
                    return self, cmd

        if isinstance(msg, KeyMsg):
            k = str(msg.key)
            if k in ("esc", "q"):
                return self, lambda: ModalClosedMsg(self.status_banner)
            if k == "ctrl+s":
                self._save_active_script()
                return self, None
            if k in ("tab", "e", "i", "enter"):
                self.editor_focused = True
                self.script_editor.focus()
                return self, None
            if k in ("down", "j") and self.rules:
                self.cursor = (self.cursor + 1) % len(self.rules)
                self._adjust_scroll()
                return self, None
            if k in ("up", "k") and self.rules:
                self.cursor = (self.cursor - 1) % len(self.rules)
                self._adjust_scroll()
                return self, None
            if k in ("page_down", "pgdown") and self.rules:
                self.cursor = min(len(self.rules) - 1, self.cursor + self.page_size)
                self._adjust_scroll()
                return self, None
            if k in ("page_up", "pgup") and self.rules:
                self.cursor = max(0, self.cursor - self.page_size)
                self._adjust_scroll()
                return self, None
            if k == "home" and self.rules:
                self.cursor = 0
                self._adjust_scroll()
                return self, None
            if k == "end" and self.rules:
                self.cursor = max(0, len(self.rules) - 1)
                self._adjust_scroll()
                return self, None
            if k in (" ", "space") and self.rules:
                r = self.rules[self.cursor]
                r.enabled = not r.enabled
                self.store.save_sieve_rule(r)
                self._refresh()
                return self, None
            if k == "d" and self.rules:
                r = self.rules[self.cursor]
                self.store.delete_sieve_rule(r.id)
                self._refresh()
                self.status_banner = f"Deleted rule '{r.name}'."
                return self, None
            if k == "a":
                self.adding_rule = True
                self.add_focus = 0
                self.input_name.value = ""
                self.input_field.value = "From"
                self.input_pattern.value = ""
                self.input_folder.value = "Archive"
                self.input_name.focus()
                self.input_field.blur()
                self.input_pattern.blur()
                self.input_folder.blur()
                return self, None
            if k == "v":
                script_to_val = self.script_editor.value or compile_sieve_script(self.rules)
                ok, errs = validate_sieve_script(script_to_val)
                self.status_banner = (
                    tr("✔ Sieve RFC 5228 syntax verified with 0 errors.")
                    if ok
                    else f"✖ Validation error: {'; '.join(errs)}"
                )
                return self, None
            if k in ("u", "ctrl+u", "f5"):
                self._sync_from_server()
                return self, None
            if k == "r":
                # Run active Sieve rules against local INBOX messages
                inbox_msgs = self.store.list_messages("*", "INBOX")
                matched = apply_sieve_rules_locally(self.rules, inbox_msgs)
                for m, rule in matched:
                    if rule.action == "fileinto" and rule.action_arg:
                        self.store.move_to_folder(m.id, rule.action_arg)
                    elif rule.action == "flag":
                        if not m.is_starred:
                            self.store.toggle_star(m.id)
                self.status_banner = f"Executed Sieve rules across Inbox: {len(matched)} message(s) processed."
                return self, None

        return self, None

    def view(self, width: int = 80, height: int = 24) -> str:
        self._adjust_scroll()
        target_outer_w = min(114, max(68, width - 4))
        modal_w = target_outer_w
        inner_w = modal_w - 6
        content_editor_w = max(20, inner_w - 4)
        self.script_editor.width = content_editor_w

        rule_count = max(1, min(len(self.rules), self.page_size))
        total_h = rule_count + 21
        modal_top = max(0, (height - total_h) // 2)
        modal_left = max(0, (width - target_outer_w) // 2)
        self._layout_rules_y = (modal_top + 2, modal_top + 2 + rule_count)
        self._layout_editor_y = (modal_top + 3 + rule_count, modal_top + 3 + rule_count + 14)
        self._layout_editor_inner = (modal_left + 4, modal_top + 4 + rule_count)

        if self.adding_rule:
            form_view = join_vertical(
                Align.LEFT,
                Style().bold(True).foreground(self.theme.accent_secondary).render(tr("Create New Sieve Filter Rule:")),
                "",
                self.input_name.view(),
                self.input_field.view(),
                self.input_pattern.view(),
                self.input_folder.view(),
                "",
                Style().foreground(self.theme.fg_muted).render(tr("[Tab] Next Field   [Enter] Save Rule   [Esc] Cancel")),
            )
            return self.theme.modal_style(modal_w, f"⚙️ {tr('ManageSieve & Filter Rules')}").render(form_view)

        rule_rows: list[str] = []
        visible_rules = self.rules[self.scroll : self.scroll + self.page_size]
        for rel_idx, r in enumerate(visible_rules):
            abs_idx = self.scroll + rel_idx
            chk = "[x]" if r.enabled else "[ ]"
            desc = f"{chk} {pad_cell(r.name, 24)} │ if {r.field} {r.comparator} \"{r.pattern}\" → {r.action} \"{r.action_arg}\""
            truncated = truncate_ansi(desc, inner_w)
            if abs_idx == self.cursor and not self.editor_focused:
                rule_rows.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.bg_primary)
                    .background(self.theme.accent_primary)
                    .width(inner_w)
                    .render(truncated)
                )
            else:
                rule_rows.append(Style().foreground(self.theme.fg_primary).render(truncated))

        if not rule_rows:
            rule_rows.append(Style().italic(True).foreground(self.theme.fg_muted).render(tr("  No Sieve filter rules configured.")))

        editor_border_color = self.theme.border_focused if self.editor_focused else self.theme.border_unfocused
        editor_title_str = (
            Style().bold(True).foreground(self.theme.accent_primary).render(f" {tr('Active Sieve Script Editor [Editing - Esc to unfocus]')} ")
            if self.editor_focused
            else Style().foreground(self.theme.fg_secondary).render(f" {tr('Active Sieve Script Editor [Click or Tab to edit]')} ")
        )
        editor_box = (
            Style()
            .border(ROUNDED_BORDER)
            .border_foreground(editor_border_color)
            .border_background(self.theme.bg_primary)
            .background(self.theme.bg_primary)
            .border_title(editor_title_str, align=Align.LEFT)
            .width(inner_w - 2)
            .render(self.script_editor.view())
        )

        status_line = Style().bold(True).foreground(self.theme.pgp_verified_fg).render(
            truncate_ansi(self.status_banner, inner_w)
        )
        if inner_w >= 110:
            footer_text = tr("[Tab/Click] Edit Script  [Esc] Unfocus/Close  [Space] Toggle  [a] Add  [d] Delete  [v] Validate  [u] Sync  [Ctrl+S] Save")
        else:
            footer_text = tr("[Tab/Click] Edit  [Esc] Back  [Space] Toggle  [a] Add  [d] Del  [u] Sync  [Ctrl+S] Save")
        footer = Style().foreground(self.theme.fg_muted).render(truncate_ansi(footer_text, inner_w))

        content = join_vertical(
            Align.LEFT,
            "\n".join(rule_rows),
            "",
            editor_box,
            status_line,
            footer,
        )
        return self.theme.modal_style(modal_w, f"⚙️ {tr('ManageSieve & Filter Rules')}").render(content)


# ---------------------------------------------------------------------------
# 5. GPG / PGP Keyring & Security Modal
# ---------------------------------------------------------------------------


class PGPModal(Model):
    """Interactive OpenPGP keyring inspector, key generator, and message verifier/decryptor."""

    def __init__(
        self,
        pgp: PGPManager,
        store: LocalStore,
        theme: Theme,
        active_message: EmailMessage | None = None,
    ) -> None:
        self.pgp = pgp
        self.store = store
        self.theme = theme
        self.active_message = active_message
        self.keys = self.pgp.list_keys()
        self.cursor = 0
        self.status_note = tr("OpenPGP keyring loaded.")

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[PGPModal, Cmd | None]:
        if isinstance(msg, KeyMsg):
            k = str(msg.key)
            if k in ("esc", "q"):
                close_note = self.status_note if self.status_note.startswith("✔") else "Closed PGP manager."
                return self, lambda: ModalClosedMsg(close_note)
            if k in ("down", "j") and self.keys:
                self.cursor = (self.cursor + 1) % len(self.keys)
                return self, None
            if k in ("up", "k") and self.keys:
                self.cursor = (self.cursor - 1) % len(self.keys)
                return self, None
            if k == "g":
                accs = self.store.list_accounts()
                acc = accs[0] if accs else None
                name = acc.full_name if acc else "Kim Schulz"
                email_addr = acc.email if acc else "kim@schulz.dk"
                new_key = self.pgp.generate_key(name, email_addr)
                self.keys = self.pgp.list_keys()
                self.status_note = f"✔ Generated Ed25519 key {new_key.key_id} for {email_addr}"
                return self, None
            if k == "v" and self.active_message:
                if self.active_message.pgp_raw_payload:
                    res = self.pgp.verify_message(self.active_message.pgp_raw_payload)
                    self.active_message.pgp_status = res.status
                    self.store.save_message(self.active_message)
                    self.status_note = res.summary
                elif self.active_message.pgp_status in (PGPStatus.SIGNED_VERIFIED, PGPStatus.DECRYPTED_VERIFIED):
                    self.status_note = f"✔ Verified signature from {self.active_message.pgp_signer or self.active_message.sender_email}"
                else:
                    self.status_note = tr("Active message does not contain an OpenPGP signature.")
                return self, None
            if k == "x" and self.active_message:
                if self.active_message.pgp_raw_payload and "BEGIN PGP MESSAGE" in self.active_message.pgp_raw_payload:
                    res = self.pgp.decrypt_message(self.active_message.pgp_raw_payload)
                    if res.ok:
                        self.active_message.body_text = res.payload
                        self.active_message.pgp_status = res.status
                        self.store.save_message(self.active_message)
                    self.status_note = res.summary
                else:
                    self.status_note = tr("✔ Message payload is already decrypted in reading pane.")
                return self, None

        return self, None

    def view(self, width: int = 80) -> str:
        modal_w = min(82, max(58, width - 6))
        inner_w = modal_w - 6

        rows: list[str] = []
        for idx, k in enumerate(self.keys[:8]):
            kind = "🔐 SEC/PUB" if k.has_secret else "🔑 PUB    "
            col_key = pad_cell(k.key_id, 18)
            col_uid = pad_cell(k.uid, 28)
            line = f" {kind} │ {col_key} │ {col_uid} │ {k.algorithm}"
            truncated = truncate_ansi(line, inner_w)
            if idx == self.cursor:
                rows.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.bg_primary)
                    .background(self.theme.accent_primary)
                    .width(inner_w)
                    .render(truncated)
                )
            else:
                rows.append(Style().foreground(self.theme.fg_primary).render(truncated))

        selected_fp = self.keys[self.cursor].fingerprint if self.keys else tr("None")
        fp_line = Style().foreground(self.theme.accent_secondary).render(truncate_ansi(f"{tr('Fingerprint')}: {selected_fp}", inner_w))
        status_line = Style().bold(True).foreground(self.theme.pgp_verified_fg).render(truncate_ansi(self.status_note, inner_w))
        footer_text = tr("[g] Generate Key   [v] Verify Email   [x] Decrypt Email   [Esc] Close")
        footer = Style().foreground(self.theme.fg_muted).render(truncate_ansi(footer_text, inner_w))

        content = join_vertical(
            Align.LEFT,
            "\n".join(rows),
            "",
            fp_line,
            status_line,
            footer,
        )
        return self.theme.modal_style(modal_w, f"🔐\ufe0f {tr('OpenPGP / GnuPG Keyring Manager')}").render(content)


# ---------------------------------------------------------------------------
# 6. Account Settings Modal (Edit Existing Accounts)
# ---------------------------------------------------------------------------

_MODAL_SECURITY_CYCLE: tuple[SecurityType, ...] = (
    SecurityType.SSL_TLS,
    SecurityType.STARTTLS,
    SecurityType.NONE,
)


class AccountSettingsModal(Model):
    """Modal for editing existing account settings (password, servers, ports, TLS, username) or deleting an account."""

    def __init__(
        self,
        store: LocalStore,
        theme: Theme,
        active_account_id: str = "",
        credential_validator: Callable[[AccountConfig], tuple[bool, str]] | None = None,
    ) -> None:
        self.store = store
        self.theme = theme
        self.credential_validator: Callable[[AccountConfig], tuple[bool, str]] = (
            credential_validator
            or (lambda a: validate_account_credentials(a, store=self.store))
        )
        self.accounts: list[AccountConfig] = self.store.list_accounts()
        self.account_idx = 0
        for idx, acc in enumerate(self.accounts):
            if acc.id == active_account_id:
                self.account_idx = idx
                break

        self.show_password = False
        self.error_msg = ""
        self.status_msg = ""

        # Form inputs
        styles = self.theme.text_input_styles()
        self.input_account_name = TextInput(placeholder="Work / Personal", prompt="Account Name:  ", **styles)
        self.input_full_name = TextInput(placeholder="Jane Doe", prompt="Full Name:     ", **styles)
        self.input_email = TextInput(placeholder="jane@example.com", prompt="Email Address: ", **styles)
        self.input_username = TextInput(placeholder="Login username", prompt="Login User:    ", **styles)
        self.input_password = TextInput(
            placeholder="IMAP / SMTP Password",
            prompt="Password:      ",
            echo_mode=EchoMode.PASSWORD,
            **styles,
        )
        self.input_imap_host = TextInput(placeholder="imap.example.com", prompt="IMAP Host:     ", **styles)
        self.input_imap_port = TextInput(placeholder="993", prompt="IMAP Port:     ", **styles)
        self.imap_security: SecurityType = SecurityType.SSL_TLS
        self.input_smtp_host = TextInput(placeholder="smtp.example.com", prompt="SMTP Host:     ", **styles)
        self.input_smtp_port = TextInput(placeholder="587", prompt="SMTP Port:     ", **styles)
        self.smtp_security: SecurityType = SecurityType.STARTTLS
        self.input_sieve_host = TextInput(placeholder="sieve.example.com", prompt="Sieve Host:    ", **styles)
        self.input_sieve_port = TextInput(placeholder="4190", prompt="Sieve Port:    ", **styles)
        self.input_carddav_url = TextInput(placeholder="https://dav.example.com/addressbooks/...", prompt="CardDAV URL:   ", **styles)
        self.input_carddav_username = TextInput(placeholder="(Defaults to IMAP User)", prompt="CardDAV User:  ", **styles)
        self.input_carddav_password = TextInput(
            placeholder="(Defaults to IMAP Pass)",
            prompt="CardDAV Pass:  ",
            echo_mode=EchoMode.PASSWORD,
            **styles,
        )
        self.input_signature = TextArea(
            placeholder="Optional email signature...",
            height=3,
            width=54,
            show_line_numbers=False,
            **self.theme.text_area_styles(),
        )

        # Focus indices:
        # 0: Account selector
        # 1: Account Name, 2: Full Name, 3: Email, 4: Username, 5: Password
        # 6: IMAP Host, 7: IMAP Port, 8: IMAP Security
        # 9: SMTP Host, 10: SMTP Port, 11: SMTP Security
        # 12: Sieve Host, 13: Sieve Port, 14: CardDAV URL, 15: CardDAV User, 16: CardDAV Password
        # 17: Signature
        self.focus_idx = 5 if self.accounts else 0  # Default focus on Password field for quick password updates
        self.last_app_w = 80
        self.last_app_h = 24
        self.last_modal_w = 78
        self.last_modal_h = 28
        self.last_pos_x = 1
        self.last_pos_y = 0
        self._content_y_map: dict[int, int] = {}
        self._arrow_mid_x: dict[int, int] = {}
        self._pwd_toggle_x: dict[int, int] = {}
        self._footer_btn_rects: list[tuple[int, int, int, str]] = []
        self._load_selected_account()
        self._sync_focus()

    @property
    def current_account(self) -> AccountConfig | None:
        if not self.accounts:
            return None
        return self.accounts[self.account_idx % len(self.accounts)]

    def _load_selected_account(self) -> None:
        acc = self.current_account
        if acc is None:
            return
        self.input_account_name.value = acc.name
        self.input_full_name.value = acc.full_name
        self.input_email.value = acc.email
        self.input_username.value = acc.imap_username or acc.email
        self.input_password.value = acc.imap_password
        self.input_imap_host.value = acc.imap_host
        self.input_imap_port.value = str(acc.imap_port)
        self.imap_security = acc.imap_security
        self.input_smtp_host.value = acc.smtp_host
        self.input_smtp_port.value = str(acc.smtp_port)
        self.smtp_security = acc.smtp_security
        self.input_sieve_host.value = acc.sieve_host or acc.imap_host
        self.input_sieve_port.value = str(acc.sieve_port or 4190)
        self.input_carddav_url.value = acc.carddav_url
        self.input_carddav_username.value = acc.carddav_username or ""
        self.input_carddav_password.value = acc.carddav_password or ""
        self.input_signature.value = acc.signature

    def _sync_focus(self) -> None:
        input_map = {
            1: self.input_account_name,
            2: self.input_full_name,
            3: self.input_email,
            4: self.input_username,
            5: self.input_password,
            6: self.input_imap_host,
            7: self.input_imap_port,
            9: self.input_smtp_host,
            10: self.input_smtp_port,
            12: self.input_sieve_host,
            13: self.input_sieve_port,
            14: self.input_carddav_url,
            15: self.input_carddav_username,
            16: self.input_carddav_password,
            17: self.input_signature,
        }
        for idx, inp in input_map.items():
            if idx == self.focus_idx:
                inp.focus()
            else:
                inp.blur()

    def init(self) -> Cmd | None:
        return None

    def _build_updated_account(self) -> tuple[AccountConfig | None, str]:
        acc = self.current_account
        if acc is None:
            return None, "No account selected."
        email_val = self.input_email.value.strip()
        if not email_val or "@" not in email_val:
            return None, "Email address must contain '@'."
        imap_host = self.input_imap_host.value.strip()
        smtp_host = self.input_smtp_host.value.strip()
        if not imap_host or not smtp_host:
            return None, "Both IMAP Host and SMTP Host are required."
        try:
            imap_port = int(self.input_imap_port.value.strip() or "993")
            smtp_port = int(self.input_smtp_port.value.strip() or "587")
            sieve_port = int(self.input_sieve_port.value.strip() or "4190")
            if not (1 <= imap_port <= 65535 and 1 <= smtp_port <= 65535 and 1 <= sieve_port <= 65535):
                raise ValueError
        except ValueError:
            return None, "IMAP, SMTP, and Sieve ports must be valid port numbers (1–65535)."

        username = self.input_username.value.strip() or email_val
        password = self.input_password.value
        if not password:
            return None, "Password cannot be empty."

        carddav_url = self.input_carddav_url.value.strip()
        if carddav_url and not carddav_url.startswith(("http://", "https://")):
            return None, "CardDAV URL must start with http:// or https://"
        carddav_username = self.input_carddav_username.value.strip() or acc.carddav_username or username
        carddav_password = self.input_carddav_password.value or acc.carddav_password or password

        updated = AccountConfig(
            id=acc.id,
            name=self.input_account_name.value.strip() or email_val,
            email=email_val,
            full_name=self.input_full_name.value.strip() or email_val,
            imap_host=imap_host,
            imap_port=imap_port,
            imap_security=self.imap_security,
            imap_username=username,
            imap_password=password,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_security=self.smtp_security,
            smtp_username=username,
            smtp_password=password,
            sieve_host=self.input_sieve_host.value.strip() or imap_host,
            sieve_port=sieve_port,
            pgp_key_id=acc.pgp_key_id,
            signature=self.input_signature.value,
            color_badge=acc.color_badge,
            enabled=acc.enabled,
            carddav_url=carddav_url,
            carddav_username=carddav_username,
            carddav_password=carddav_password,
        )
        return updated, ""

    def _input_map(self) -> dict[int, Any]:
        return {
            1: self.input_account_name,
            2: self.input_full_name,
            3: self.input_email,
            4: self.input_username,
            5: self.input_password,
            6: self.input_imap_host,
            7: self.input_imap_port,
            9: self.input_smtp_host,
            10: self.input_smtp_port,
            12: self.input_sieve_host,
            13: self.input_sieve_port,
            14: self.input_carddav_url,
            15: self.input_carddav_username,
            16: self.input_carddav_password,
            17: self.input_signature,
        }

    def _toggle_password_visibility(self) -> None:
        self.show_password = not self.show_password
        mode = EchoMode.NORMAL if self.show_password else EchoMode.PASSWORD
        self.input_password.echo_mode = mode
        self.input_carddav_password.echo_mode = mode

    def _cycle_account(self, delta: int) -> None:
        if not self.accounts:
            return
        self.account_idx = (self.account_idx + delta) % len(self.accounts)
        self._load_selected_account()
        self.error_msg = ""
        self.status_msg = ""

    def _cycle_security(self, focus_idx: int, delta: int) -> None:
        if focus_idx == 8:
            cur = _MODAL_SECURITY_CYCLE.index(self.imap_security)
            self.imap_security = _MODAL_SECURITY_CYCLE[(cur + delta) % len(_MODAL_SECURITY_CYCLE)]
        elif focus_idx == 11:
            cur = _MODAL_SECURITY_CYCLE.index(self.smtp_security)
            self.smtp_security = _MODAL_SECURITY_CYCLE[(cur + delta) % len(_MODAL_SECURITY_CYCLE)]

    def _delete_current_account(self) -> tuple[AccountSettingsModal, Cmd | None]:
        acc = self.current_account
        if acc is not None:
            self.store.delete_account(acc.id)
            self.accounts = self.store.list_accounts()
            if not self.accounts:
                return self, lambda: ModalClosedMsg(f"Deleted account {acc.email}.")
            self.account_idx = self.account_idx % len(self.accounts)
            self._load_selected_account()
            self.status_msg = f"Deleted account {acc.email}."
            self.error_msg = ""
        return self, None

    def _test_auth(self) -> tuple[AccountSettingsModal, Cmd | None]:
        updated, err = self._build_updated_account()
        if updated is None:
            self.error_msg = err
            self.status_msg = ""
            return self, None
        ok, summary = self.credential_validator(updated)
        if ok:
            self.status_msg = summary
            self.error_msg = ""
        else:
            self.error_msg = summary
            self.status_msg = ""
        return self, None

    def _save_offline(self) -> tuple[AccountSettingsModal, Cmd | None]:
        updated, err = self._build_updated_account()
        if updated is None:
            self.error_msg = err
            self.status_msg = ""
            return self, None
        self.store.save_account(updated)
        self.accounts = self.store.list_accounts()
        return self, lambda: ModalClosedMsg(
            f"✔ Updated settings for {updated.email}. Synchronizing...",
            trigger_sync=True,
        )

    def _validate_and_save(self) -> tuple[AccountSettingsModal, Cmd | None]:
        updated, err = self._build_updated_account()
        if updated is None:
            self.error_msg = err
            self.status_msg = ""
            return self, None
        ok, summary = self.credential_validator(updated)
        if not ok:
            self.error_msg = f"{summary} (Press Ctrl+F to save without live server check)"
            self.status_msg = ""
            return self, None
        self.store.save_account(updated)
        self.accounts = self.store.list_accounts()
        return self, lambda: ModalClosedMsg(
            f"✔ Verified and saved settings for {updated.email}. Synchronizing...",
            trigger_sync=True,
        )

    def update(self, msg: Msg) -> tuple[AccountSettingsModal, Cmd | None]:
        if isinstance(msg, MouseMsg):
            if not self.accounts:
                return self, None
            pos_x = getattr(self, "last_pos_x", 0)
            pos_y = getattr(self, "last_pos_y", 0)
            modal_w = getattr(self, "last_modal_w", 80)
            modal_h = getattr(self, "last_modal_h", 28)
            if not (pos_y <= msg.y < pos_y + modal_h and pos_x <= msg.x < pos_x + modal_w):
                return self, None

            content_x = msg.x - pos_x - 3  # 1 border + 2 left padding
            content_y = msg.y - pos_y - 2  # 1 border + 1 top padding

            if msg.button in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN):
                delta = -1 if msg.button == MouseButton.WHEEL_UP else 1
                hovered = self._content_y_map.get(content_y, self.focus_idx)
                if hovered == 0:
                    self._cycle_account(delta)
                    return self, None
                if hovered in (8, 11):
                    self._cycle_security(hovered, delta)
                    return self, None
                if hovered == 17 and self.focus_idx == 17:
                    _, cmd = self.input_signature.update(msg)
                    return self, cmd
                self.focus_idx = (self.focus_idx + delta) % 18
                self._sync_focus()
                return self, None

            if msg.action == MouseAction.PRESS and msg.button == MouseButton.LEFT:
                # Footer action clicks
                for sy, sx, ex, act_id in self._footer_btn_rects:
                    if content_y == sy and sx <= content_x < ex:
                        if act_id == "save_verify":
                            return self._validate_and_save()
                        if act_id == "test_auth":
                            return self._test_auth()
                        if act_id == "save_offline":
                            return self._save_offline()
                        if act_id == "delete":
                            return self._delete_current_account()
                        if act_id == "close":
                            return self, lambda: ModalClosedMsg(self.status_msg or "Closed account settings.")

                # Field / selector row clicks
                if content_y in self._content_y_map:
                    target_focus = self._content_y_map[content_y]
                    self.focus_idx = target_focus
                    self._sync_focus()
                    if target_focus == 0:
                        mid_x = self._arrow_mid_x.get(0, 20)
                        self._cycle_account(-1 if content_x < mid_x else 1)
                    elif target_focus in (8, 11):
                        mid_x = self._arrow_mid_x.get(target_focus, 22)
                        self._cycle_security(target_focus, -1 if content_x < mid_x else 1)
                    elif target_focus in (5, 16) and content_x >= self._pwd_toggle_x.get(target_focus, 9999):
                        self._toggle_password_visibility()
                    return self, None

            return self, None

        if isinstance(msg, KeyMsg):
            k = str(msg.key)
            if k == "esc":
                return self, lambda: ModalClosedMsg(self.status_msg or "Closed account settings.")
            if not self.accounts:
                return self, lambda: ModalClosedMsg("No accounts configured.")

            if k == "ctrl+r":
                self._toggle_password_visibility()
                return self, None

            if k == "ctrl+d":
                return self._delete_current_account()

            if k == "ctrl+t":
                return self._test_auth()

            if k == "ctrl+f":
                return self._save_offline()

            if k in ("ctrl+s", "ctrl+enter") or (k == "enter" and self.focus_idx != 17):
                return self._validate_and_save()

            if k in ("tab", "down"):
                self.focus_idx = (self.focus_idx + 1) % 18
                self._sync_focus()
                return self, None
            if k in ("shift+tab", "up"):
                self.focus_idx = (self.focus_idx - 1) % 18
                self._sync_focus()
                return self, None

            if self.focus_idx == 0 and k in ("left", "right", "h", "l", " ", "space"):
                delta = 1 if k in ("right", "l", " ", "space") else -1
                self._cycle_account(delta)
                return self, None

            if self.focus_idx in (8, 11) and k in ("left", "right", "h", "l", " ", "space"):
                delta = 1 if k in ("right", "l", " ", "space") else -1
                self._cycle_security(self.focus_idx, delta)
                return self, None

        input_map = self._input_map()
        if self.focus_idx in input_map:
            target = input_map[self.focus_idx]
            _, cmd = target.update(msg)
            return self, cmd

        return self, None

    def view(self, width: int = 80, height: int = 24) -> str:
        self.last_app_w = width
        self.last_app_h = height
        modal_w = min(84, max(58, width - 6))
        inner_content_w = max(18, modal_w - 6)
        acc = self.current_account
        if acc is None:
            rendered = self.theme.modal_style(modal_w, f"⚙️ {tr('Account Settings & Credentials')}").render(
                tr("No accounts configured. Press Esc to close or O to add an account.")
            )
            modal_lines = rendered.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            self.last_modal_h = len(modal_lines)
            self.last_modal_w = max((string_width(l) for l in modal_lines), default=modal_w)
            self.last_pos_x = max(0, (width - self.last_modal_w) // 2)
            self.last_pos_y = max(0, (height - self.last_modal_h) // 2)
            return rendered

        sel_style = (
            Style().bold(True).foreground(self.theme.accent_primary)
            if self.focus_idx == 0
            else Style().bold(True).foreground(self.theme.accent_secondary)
        )
        acc_prefix = f"{tr('Account')} ({self.account_idx + 1}/{len(self.accounts)}): "
        acc_value = f"◀ {sel_style.render(f'{acc.name} <{acc.email}>')} ▶"
        acc_selector = f"{acc_prefix}{acc_value}"

        imap_sec_style = (
            Style().bold(True).foreground(self.theme.accent_primary)
            if self.focus_idx == 8
            else Style().foreground(self.theme.fg_primary)
        )
        smtp_sec_style = (
            Style().bold(True).foreground(self.theme.accent_primary)
            if self.focus_idx == 11
            else Style().foreground(self.theme.fg_primary)
        )
        imap_prefix = f"{tr('IMAP Security:')} "
        smtp_prefix = f"{tr('SMTP Security:')} "
        imap_val = f"◀ {imap_sec_style.render(self.imap_security.value.upper())} ▶"
        smtp_val = f"◀ {smtp_sec_style.render(self.smtp_security.value.upper())} ▶"
        pwd_mode = tr("Plaintext (Ctrl+R to mask)") if self.show_password else tr("Masked (Ctrl+R to reveal)")

        pwd_rendered = self.input_password.view()
        carddav_pwd_rendered = self.input_carddav_password.view()

        self._content_y_map = {}
        self._arrow_mid_x = {
            0: string_width(acc_prefix) + (string_width(acc_value) // 2),
            8: string_width(imap_prefix) + (string_width(imap_val) // 2),
            11: string_width(smtp_prefix) + (string_width(smtp_val) // 2),
        }
        self._pwd_toggle_x = {
            5: string_width(pwd_rendered) + 3,
            16: string_width(carddav_pwd_rendered) + 3,
        }
        self._footer_btn_rects = []

        rows: list[str] = []
        cur_y = 0

        def _append_row(text: str, focus_target: int | None = None) -> int:
            nonlocal cur_y
            start_y = cur_y
            line_cnt = len(text.replace("\r\n", "\n").split("\n"))
            rows.append(text)
            if focus_target is not None:
                for off in range(line_cnt):
                    self._content_y_map[start_y + off] = focus_target
            cur_y += line_cnt
            return start_y

        _append_row(acc_selector, 0)
        _append_row("")
        _append_row(self.input_account_name.view(), 1)
        _append_row(self.input_full_name.view(), 2)
        _append_row(self.input_email.view(), 3)
        _append_row(self.input_username.view(), 4)
        _append_row(f"{pwd_rendered}   {Style().foreground(self.theme.fg_muted).render(f'[{pwd_mode}]')}", 5)
        _append_row(self.input_imap_host.view(), 6)
        _append_row(self.input_imap_port.view(), 7)
        _append_row(f"{imap_prefix}{imap_val}", 8)
        _append_row(self.input_smtp_host.view(), 9)
        _append_row(self.input_smtp_port.view(), 10)
        _append_row(f"{smtp_prefix}{smtp_val}", 11)
        _append_row(self.input_sieve_host.view(), 12)
        _append_row(self.input_sieve_port.view(), 13)
        _append_row(self.input_carddav_url.view(), 14)
        _append_row(self.input_carddav_username.view(), 15)
        _append_row(f"{carddav_pwd_rendered}   {Style().foreground(self.theme.fg_muted).render(f'[{pwd_mode}]')}", 16)
        _append_row("")
        _append_row(
            Style().bold(True).foreground(
                self.theme.accent_primary if self.focus_idx == 17 else self.theme.accent_secondary
            ).render(tr("Email Signature (appended to messages):")),
            17,
        )
        _append_row(self.input_signature.view(), 17)

        if self.error_msg:
            _append_row(Style().bold(True).foreground(self.theme.pgp_error_fg).render(f"⚠ {tr(self.error_msg)}"))
        if self.status_msg:
            _append_row(Style().bold(True).foreground(self.theme.pgp_verified_fg).render(f"✔ {tr(self.status_msg)}"))

        _append_row("")
        footer_str = tr(
            "[Enter/Ctrl+S] Validate & Save  [Ctrl+T] Test Auth  [Ctrl+F] Save Offline  [Ctrl+D] Delete  [Esc] Close"
        )
        action_ids = ("save_verify", "test_auth", "save_offline", "delete", "close")
        parts = footer_str.split("  ")
        if len(parts) == len(action_ids):
            cur_line_parts: list[str] = []
            cur_line_w = 0
            pending_rects: list[tuple[int, int, str]] = []
            for part_txt, act_id in zip(parts, action_ids):
                pw = string_width(part_txt)
                sep_w = 2 if cur_line_parts else 0
                if cur_line_parts and cur_line_w + sep_w + pw > inner_content_w:
                    row_y = _append_row(Style().foreground(self.theme.fg_muted).render("  ".join(cur_line_parts)))
                    for sx, ex, aid in pending_rects:
                        self._footer_btn_rects.append((row_y, sx, ex, aid))
                    cur_line_parts = [part_txt]
                    cur_line_w = pw
                    pending_rects = [(0, pw, act_id)]
                else:
                    sx = cur_line_w + sep_w
                    cur_line_parts.append(part_txt)
                    cur_line_w = sx + pw
                    pending_rects.append((sx, sx + pw, act_id))
            if cur_line_parts:
                row_y = _append_row(Style().foreground(self.theme.fg_muted).render("  ".join(cur_line_parts)))
                for sx, ex, aid in pending_rects:
                    self._footer_btn_rects.append((row_y, sx, ex, aid))
        else:
            _append_row(Style().foreground(self.theme.fg_muted).render(footer_str))

        rendered = self.theme.modal_style(modal_w, f"⚙️ {tr('Account Settings & Credentials')}").render(
            "\n".join(rows)
        )
        modal_lines = rendered.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.last_modal_h = len(modal_lines)
        self.last_modal_w = max((string_width(l) for l in modal_lines), default=modal_w)
        self.last_pos_x = max(0, (width - self.last_modal_w) // 2)
        self.last_pos_y = max(0, (height - self.last_modal_h) // 2)
        return rendered


# ---------------------------------------------------------------------------
# 7. Keyboard & Mouse Shortcuts Help Modal
# ---------------------------------------------------------------------------


class HelpModal(Model):
    """Comprehensive keyboard & mouse shortcut reference card."""

    def __init__(self, theme: Theme, keymap: KeymapManager | None = None) -> None:
        self.theme = theme
        self.keymap = keymap

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[HelpModal, Cmd | None]:
        if isinstance(msg, KeyMsg):
            k = str(msg.key)
            if k in ("esc", "q", "?", "enter", " "):
                return self, lambda: ModalClosedMsg()
        return self, None

    def view(self, width: int = 80) -> str:
        modal_w = min(78, max(54, width - 8))
        inner_w = modal_w - 6
        h_style = Style().bold(True).foreground(self.theme.accent_secondary)
        k_style = Style().bold(True).foreground(self.theme.accent_primary)

        preset_str = f" [{self.keymap.preset.upper()}]" if self.keymap else ""

        def _k(action: str, default: str) -> str:
            if self.keymap:
                keys = self.keymap.get_keys_for_action(action)
                if keys:
                    return " / ".join(keys[:2])
            return default

        lines = [
            h_style.render(tr("Navigation & Layout")),
            f"  {k_style.render('Tab / Shift+Tab')}   {tr('Cycle focus across Folders, List, and Reader')}",
            f"  {k_style.render('j / k / ↑ / ↓')}     {tr('Navigate folders, threads, or scroll reading pane')}",
            f"  {k_style.render('Enter / Space')}     {tr('Select folder, open message, or toggle thread')}",
            f"  {k_style.render('[ / ]')}             {tr('Resize splitter (widen reading pane / list)')}",
            f"  {k_style.render(_k('unified_inbox', 'U'))}                 {tr('Jump directly to Unified Inbox')}",
            f"  {k_style.render('F10 / m')}           {tr('Open interactive top drop-down Menu Bar')}",
            "",
            h_style.render(tr("Inbox Zero & Single-Key Triaging")),
            f"  {k_style.render(_k('archive_msg', 'e / y'))}  {tr('Archive message'):<21} {k_style.render(_k('trash_msg', 'd / #'))}  {tr('Move to Trash')}",
            f"  {k_style.render(_k('toggle_star', 's'))}      {tr('Toggle Star / Flag'):<21} {k_style.render(_k('toggle_read', 'u'))}      {tr('Toggle Read / Unread')}",
            f"  {k_style.render(_k('spam_msg', 'J'))}      {tr('Mark as Spam / Junk'):<21} {k_style.render(_k('move_to_folder', 'v'))}      {tr('Move to Folder...')}",
            f"  {k_style.render(_k('select_message_toggle', 'x'))}      {tr('Select / mark message'):<21} {k_style.render(_k('toggle_unread_filter', 'Ctrl+U'))} {tr('Toggle Unread Filter')}",
            "",
            h_style.render(tr("Mail Actions")),
            f"  {k_style.render(_k('compose', 'c'))}  {tr('Compose new mail'):<21} {k_style.render(_k('reply', 'r / R'))}  {tr('Reply / Reply All')}",
            f"  {k_style.render(_k('forward', 'f'))}  {tr('Forward message'):<21} {k_style.render(_k('save_attachments', 'w'))}      {tr('Save attachments')}",
            f"  {k_style.render('1/2/3')} {tr('Calendar RSVP'):<18} {k_style.render(_k('fetch_more', 'M'))}      {tr('Fetch older messages')}",
            f"  {k_style.render(_k('sync_folder', 'Ctrl+R'))} {tr('Sync current folder'):<19} {k_style.render(_k('sync_all', 'S'))}  {tr('Sync all accounts')}",
            f"  {k_style.render(_k('empty_trash', 'X'))}      {tr('Empty Trash')}",
            "",
            h_style.render(tr("Accounts, Search, Security, Filters & Settings")),
            f"  {k_style.render(_k('account_settings', 'A'))}      {tr('Edit Account Settings (Hosts, ports, TLS, auth)')}",
            f"  {k_style.render(_k('new_account', 'O'))}      {tr('Add New Account (Onboarding Wizard)')}",
            f"  {k_style.render(_k('preferences', 'p'))}      {tr('General Preferences (Keymaps, themes, storage)')}",
            f"  {k_style.render(_k('fuzzy_search', '/'))}      {tr('Instant Fuzzy Search across local SQLite store')}",
            f"  {k_style.render(_k('toggle_threading', 't'))}      {tr('Toggle Conversation Threading view')}",
            f"  {k_style.render(_k('cycle_image_mode', 'i'))}      {tr('Cycle Image Renderer (Chafa / Sixel / Half-Block)')}",
            f"  {k_style.render(_k('address_book', 'B'))}      {tr('Local Address Book'):<21} {k_style.render(_k('sieve_filters', 'F'))}  {tr('ManageSieve Filters')}",
            f"  {k_style.render(_k('pgp_manager', 'Ctrl+G'))} {tr('GPG/PGP Keyring'):<21} {k_style.render('Ctrl+P')} {tr('Command Palette')}",
            f"  {k_style.render(_k('quit_app', 'q'))}      {tr('Quit EspressoMail')}",
        ]
        return self.theme.modal_style(modal_w, f"⌨️ {tr('EspressoMail Shortcuts')}{preset_str}").render(
            "\n".join(truncate_ansi(l, inner_w) for l in lines)
        )


# ---------------------------------------------------------------------------
# 7b. Confirm Exit Modal Dialog
# ---------------------------------------------------------------------------


class ConfirmExitModal(Model):
    """Interactive modal asking for confirmation before exiting EspressoMail."""

    def __init__(self, theme: Theme) -> None:
        self.theme = theme

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[ConfirmExitModal, Cmd | None]:
        if isinstance(msg, KeyMsg):
            k = str(msg.key).lower()
            if k in ("y", "enter"):
                from espresso import quit_app
                return self, quit_app
            if k in ("n", "esc", "q"):
                return self, lambda: ModalClosedMsg("Exit cancelled.")
        return self, None

    def view(self, width: int = 80) -> str:
        modal_w = min(56, max(42, width - 10))
        msg_line = (
            Style()
            .bold(True)
            .foreground(self.theme.fg_primary)
            .render(tr("Are you sure you want to exit EspressoMail?"))
        )
        actions_line = (
            Style().bold(True).foreground(self.theme.accent_primary).render("[y / Enter]")
            + Style().foreground(self.theme.fg_secondary).render(tr(" Exit    "))
            + Style().bold(True).foreground(self.theme.accent_secondary).render("[n / Esc]")
            + Style().foreground(self.theme.fg_secondary).render(tr(" Stay in App"))
        )
        content = join_vertical(Align.CENTER, msg_line, "", actions_line)
        return self.theme.modal_style(modal_w, f"🚪 {tr('Confirm Exit')}").render(content)


# ---------------------------------------------------------------------------
# 8. Download Attachments Selection Modal
# ---------------------------------------------------------------------------


class DownloadAttachmentsModal(Model):
    """Interactive modal allowing users to selectively choose which attachments to save and customize target directory."""

    def __init__(
        self,
        attachments: list[Attachment],
        download_dir: Path | str,
        theme: Theme,
        store: LocalStore,
    ) -> None:
        self.attachments = attachments
        self.download_dir_path = Path(download_dir).expanduser()
        self.theme = theme
        self.store = store
        self.selected_indices: set[int] = set(range(len(attachments)))
        self.cursor_idx: int = 0
        self.focus_target: str = "list"  # "list" or "dir"
        self.input_dir = TextInput(
            placeholder="Download directory path...",
            prompt="Target Folder: ",
            **self.theme.text_input_styles(),
        )
        self.input_dir.value = str(self.download_dir_path)
        self.error_msg = ""

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[DownloadAttachmentsModal, Cmd | None]:
        if isinstance(msg, KeyMsg):
            k = str(msg.key)
            if k == "esc":
                return self, lambda: ModalClosedMsg("Download cancelled.")

            if k in ("tab", "shift+tab"):
                self.focus_target = "dir" if self.focus_target == "list" else "list"
                if self.focus_target == "dir":
                    self.input_dir.focus()
                else:
                    self.input_dir.blur()
                return self, None

            if self.focus_target == "list":
                if k in ("up", "k"):
                    if self.attachments:
                        self.cursor_idx = (self.cursor_idx - 1) % len(self.attachments)
                    return self, None
                if k in ("down", "j"):
                    if self.attachments:
                        self.cursor_idx = (self.cursor_idx + 1) % len(self.attachments)
                    return self, None
                if k in (" ", "space"):
                    if self.cursor_idx in self.selected_indices:
                        self.selected_indices.remove(self.cursor_idx)
                    else:
                        self.selected_indices.add(self.cursor_idx)
                    return self, None
                if k == "a":
                    if len(self.selected_indices) == len(self.attachments):
                        self.selected_indices.clear()
                    else:
                        self.selected_indices = set(range(len(self.attachments)))
                    return self, None
                if k in ("enter", "d", "ctrl+s"):
                    return self._execute_download()

            elif self.focus_target == "dir":
                if k in ("enter", "ctrl+s"):
                    return self._execute_download()

        if self.focus_target == "dir":
            self.input_dir, cmd = self.input_dir.update(msg)
            return self, cmd

        return self, None

    def _execute_download(self) -> tuple[DownloadAttachmentsModal, Cmd | None]:
        if not self.selected_indices:
            self.error_msg = "Please select at least one attachment to download."
            return self, None

        target_str = self.input_dir.value.strip() or str(self.download_dir_path)
        target_dir = Path(target_str).expanduser()
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self.error_msg = f"Cannot create folder: {e}"
            return self, None

        saved_files: list[str] = []
        for idx in sorted(self.selected_indices):
            att = self.attachments[idx]
            out_p = self.store.save_attachment_to_disk(att.id, target_dir)
            saved_files.append(out_p.name)

        note = f"✔ Saved {len(saved_files)} attachment(s) to {target_dir}: {', '.join(saved_files)}"
        return self, lambda: ModalClosedMsg(note)

    def view(self, width: int = 80) -> str:
        modal_w = min(76, max(54, width - 8))
        rows: list[str] = []

        rows.append(
            Style()
            .bold(True)
            .foreground(self.theme.accent_secondary)
            .render(tr("Select attachments to save to disk:"))
        )
        rows.append("")

        for idx, att in enumerate(self.attachments):
            is_cur = idx == self.cursor_idx and self.focus_target == "list"
            is_chk = idx in self.selected_indices
            chk_str = "[x]" if is_chk else "[ ]"
            icon = "🖼️" if att.is_image else "📎"
            line_str = f" {chk_str} {icon} {att.filename}  ({att.human_size})"
            if is_cur:
                rows.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.bg_primary)
                    .background(self.theme.accent_primary)
                    .width(modal_w - 4)
                    .render(line_str)
                )
            elif is_chk:
                rows.append(
                    Style()
                    .bold(True)
                    .foreground(self.theme.attachment_fg)
                    .render(line_str)
                )
            else:
                rows.append(
                    Style()
                    .foreground(self.theme.fg_muted)
                    .render(line_str)
                )

        rows.append("")
        rows.append(self.input_dir.view())

        if self.error_msg:
            rows.append("")
            rows.append(
                Style()
                .bold(True)
                .foreground(self.theme.pgp_error_fg)
                .render(f"⚠ {tr(self.error_msg)}")
            )

        rows.append("")
        rows.append(
            Style()
            .foreground(self.theme.fg_muted)
            .render(
                tr("[Space] Toggle  [a] Select All  [Tab] Edit Folder  [Enter/d] Download  [Esc] Cancel")
            )
        )

        return self.theme.modal_style(modal_w, f"💾 {tr('Download Attachments')}").render(
            join_vertical(Align.LEFT, *rows)
        )


# ---------------------------------------------------------------------------
# 9. General Application Preferences & Configuration Modal
# ---------------------------------------------------------------------------


class PreferencesModal(Model):
    """General application settings & preferences dialog for configuring downloads, image renderer, theme, and behavior."""

    IMAGE_BACKENDS: tuple[str, ...] = ("auto", "chafa", "half_block", "braille", "sixel", "kitty", "off")
    THEME_FAMILIES: tuple[str, ...] = THEME_FAMILIES
    THEMES: tuple[str, ...] = THEME_FAMILIES
    COLOR_MODES: tuple[str, ...] = COLOR_MODES
    FOLDER_COUNT_MODES: tuple[str, ...] = ("unread_only", "unread_and_total")
    FETCH_BATCH_SIZES: tuple[int, ...] = (25, 50, 100, 200)
    AUTO_SYNC_INTERVALS: tuple[int, ...] = (0, 60, 120, 180, 300, 600, 900, 1800, 3600)
    LANGUAGES: tuple[str, ...] = SUPPORTED_LANGUAGES
    LANGUAGE_LABELS: dict[str, str] = LANGUAGE_LABELS
    TABS: tuple[str, ...] = (
        "1. Appearance",
        "2. Mail & View",
        "3. Sync & Network",
        "4. Keys & System",
        "5. Plugins",
    )
    DEEPL_TARGET_LANGS: tuple[tuple[str, str], ...] = (
        ("EN-GB", "English (British)"),
        ("EN-US", "English (American)"),
        ("DE", "German"),
        ("DA", "Danish"),
        ("FR", "French"),
        ("ES", "Spanish"),
        ("IT", "Italian"),
        ("NL", "Dutch"),
        ("PL", "Polish"),
        ("PT-PT", "Portuguese (European)"),
        ("PT-BR", "Portuguese (Brazilian)"),
        ("SV", "Swedish"),
        ("NO", "Norwegian"),
        ("FI", "Finnish"),
        ("JA", "Japanese"),
        ("ZH", "Chinese"),
    )
    DEEPL_FORMALITIES: tuple[str, ...] = ("default", "prefer_more", "prefer_less")
    DEEPL_CACHE_OPTIONS: tuple[int, ...] = (7, 14, 30, 60, 90)
    ICON_MODES: tuple[str, ...] = ("emoji", "unicode", "none")
    ICON_MODE_LABELS: dict[str, str] = {
        "emoji": "Emoji (Color)",
        "unicode": "Unicode (Monochrome)",
        "none": "None (Plain Text)",
    }
    KEYMAP_PRESETS: tuple[str, ...] = KEYMAP_PRESETS
    EXTERNAL_EDITORS: tuple[str, ...] = COMMON_EDITORS
    AUTO_SYNC_LABELS: dict[int, str] = {
        0: "Manual Only (Off)",
        60: "1 minute",
        120: "2 minutes",
        180: "3 minutes",
        300: "5 minutes",
        600: "10 minutes",
        900: "15 minutes",
        1800: "30 minutes",
        3600: "60 minutes",
    }
    UPDATE_NOTICE_MODES: tuple[str, ...] = ("toast", "dialog", "both")
    UPDATE_NOTICE_LABELS: dict[str, str] = {
        "toast": "Toast Notice",
        "dialog": "Dialog Modal",
        "both": "Both (Toast & Dialog)",
    }

    def __init__(
        self,
        store: LocalStore,
        current_theme: Theme,
        download_dir: Path | str,
        current_image_backend: str = "auto",
        threading_enabled: bool = True,
        show_raw_headers: bool = False,
        icon_mode: str = "",
        plugin_manager: Any = None,
        language: str = "",
    ) -> None:
        self.store = store
        self.current_theme = current_theme
        self.active_tab = 0  # 0=Appearance, 1=Mail & View, 2=Sync & Network, 3=Keys & System, 4=Plugins
        self.focus_idx = 0  # 0=tabs bar, 1..7=settings, 16/17=buttons
        self.status_msg = ""
        self.error_msg = ""

        # Layout dimensions for mouse hit-testing
        self.last_app_w = 80
        self.last_app_h = 24
        self.last_modal_w = 68
        self.last_modal_h = 24
        self.last_pos_x = 6
        self.last_pos_y = 3
        self.buttons_row_offset = 17

        # Settings
        self.input_download_dir = TextInput(
            placeholder="Download folder path...",
            prompt="Download Folder:     ",
            **self.current_theme.text_input_styles(),
        )
        self.input_download_dir.value = str(download_dir)

        # Detect initial theme family and color mode
        cur_theme_id = current_theme.id.lower()
        cur_mode = self.store.get_setting("color_mode", "")
        if not cur_mode:
            cur_mode = "light" if "_light" in cur_theme_id or cur_theme_id == "light" else "dark"
        self.color_mode_idx = 1 if cur_mode.lower() == "light" else 0

        fam = cur_theme_id.replace("_light", "").replace("_dark", "")
        if fam not in THEME_FAMILIES:
            fam = "solarized" if fam == "light" else "espresso"
        self.theme_idx = THEME_FAMILIES.index(fam)

        cur_icon_mode = icon_mode or self.store.get_setting("icon_mode", "emoji")
        self.icon_mode_idx = (
            self.ICON_MODES.index(cur_icon_mode)
            if cur_icon_mode in self.ICON_MODES
            else 0
        )

        from espressomail.i18n import get_available_languages

        self.LANGUAGES = get_available_languages()
        cur_lang = normalize_language(language or self.store.get_setting("language", "en"))
        self.language_idx = (
            self.LANGUAGES.index(cur_lang)
            if cur_lang in self.LANGUAGES
            else 0
        )

        backend_clean = current_image_backend.lower()
        self.backend_idx = (
            self.IMAGE_BACKENDS.index(backend_clean)
            if backend_clean in self.IMAGE_BACKENDS
            else 0
        )

        self.threading_enabled = threading_enabled
        self.show_raw_headers = show_raw_headers
        self.sync_on_startup = self.store.get_setting("sync_on_startup", "1") == "1"
        self.allow_remote_images = self.store.get_setting("allow_remote_images", "1") == "1"
        self.desktop_notifications = self.store.get_setting("desktop_notifications", "1") == "1"
        self.notification_sound = self.store.get_setting("notification_sound", "0") == "1"
        self.imap_push_enabled = self.store.get_setting("imap_push_enabled", "1") == "1"

        cur_count_mode = self.store.get_setting("folder_count_mode", "unread_only")
        self.count_mode_idx = (
            self.FOLDER_COUNT_MODES.index(cur_count_mode)
            if cur_count_mode in self.FOLDER_COUNT_MODES
            else 0
        )

        try:
            cur_batch = int(self.store.get_setting("fetch_batch_size", "50"))
        except Exception:
            cur_batch = 50
        self.batch_idx = (
            self.FETCH_BATCH_SIZES.index(cur_batch)
            if cur_batch in self.FETCH_BATCH_SIZES
            else 1
        )

        try:
            cur_interval = int(self.store.get_setting("auto_sync_interval", "300"))
        except Exception:
            cur_interval = 300
        self.sync_interval_idx = (
            self.AUTO_SYNC_INTERVALS.index(cur_interval)
            if cur_interval in self.AUTO_SYNC_INTERVALS
            else 4
        )

        cur_kp = self.store.get_setting("keymap_preset", "default")
        self.keymap_preset_idx = (
            self.KEYMAP_PRESETS.index(cur_kp)
            if cur_kp in self.KEYMAP_PRESETS
            else 0
        )

        cur_ee = self.store.get_setting("external_editor", "auto")
        self.external_editor_idx = (
            self.EXTERNAL_EDITORS.index(cur_ee)
            if cur_ee in self.EXTERNAL_EDITORS
            else 0
        )

        self.check_updates_startup: bool = (
            self.store.get_setting("check_updates_startup", "1") == "1"
        )
        self.show_splash_startup: bool = (
            self.store.get_setting("show_splash_startup", "1") == "1"
        )
        cur_unm = self.store.get_setting("update_notice_mode", "toast")
        self.update_notice_mode_idx: int = (
            self.UPDATE_NOTICE_MODES.index(cur_unm)
            if cur_unm in self.UPDATE_NOTICE_MODES
            else 0
        )

        self.plugin_manager = plugin_manager
        self.plugin_list: list[Any] = (
            list(self.plugin_manager.plugins.values()) if self.plugin_manager else []
        )
        self.plugin_idx = 0
        self.plugin_enabled: dict[str, bool] = {}
        self.plugin_settings_values: dict[str, dict[str, str]] = {}
        self.plugin_text_inputs: dict[tuple[str, str], TextInput] = {}

        styles = self.current_theme.text_input_styles()
        for p in self.plugin_list:
            pid = p.metadata.id
            if self.plugin_manager:
                self.plugin_enabled[pid] = self.plugin_manager.is_enabled(pid)
            else:
                self.plugin_enabled[pid] = True
            self.plugin_settings_values[pid] = {}
            schema = getattr(p.metadata, "settings_schema", {}) or {}
            for s_key, s_spec in schema.items():
                default_val = str(s_spec.get("default", ""))
                cur_val = (
                    self.plugin_manager.get_plugin_setting(pid, s_key, default_val)
                    if self.plugin_manager
                    else default_val
                )
                self.plugin_settings_values[pid][s_key] = cur_val
                s_type = str(s_spec.get("type", "str")).lower()
                if s_type in ("str", "secret", "password", "text"):
                    label = str(s_spec.get("label", s_key))
                    desc = str(s_spec.get("description", ""))
                    prompt_str = f"{label[:30] + ':':<32}"
                    ti = TextInput(
                        placeholder=desc or f"Enter {label}...",
                        prompt=prompt_str,
                        **styles,
                    )
                    ti.value = cur_val
                    self.plugin_text_inputs[(pid, s_key)] = ti

        deepl_key = self.plugin_settings_values.get("deepl_translate", {}).get("auth_key", "")
        deepl_target = self.plugin_settings_values.get("deepl_translate", {}).get("target_lang", "EN-GB").upper()
        deepl_formality = self.plugin_settings_values.get("deepl_translate", {}).get("formality", "default").lower()
        try:
            deepl_cache = int(self.plugin_settings_values.get("deepl_translate", {}).get("cache_days", "30"))
        except ValueError:
            deepl_cache = 30

        if ("deepl_translate", "auth_key") in self.plugin_text_inputs:
            self.input_plugin_auth_key = self.plugin_text_inputs[("deepl_translate", "auth_key")]
            self.input_plugin_auth_key.prompt = "API Auth Key:          "
        else:
            self.input_plugin_auth_key = TextInput(
                placeholder="Enter DeepL Auth Key (ends with :fx for free tier)...",
                prompt="API Auth Key:          ",
                **styles,
            )
            self.input_plugin_auth_key.value = deepl_key

        target_codes = [c for c, _ in self.DEEPL_TARGET_LANGS]
        self.deepl_target_lang_idx = target_codes.index(deepl_target) if deepl_target in target_codes else 0
        self.deepl_formality_idx = (
            self.DEEPL_FORMALITIES.index(deepl_formality) if deepl_formality in self.DEEPL_FORMALITIES else 0
        )
        self.deepl_cache_days_idx = (
            self.DEEPL_CACHE_OPTIONS.index(deepl_cache) if deepl_cache in self.DEEPL_CACHE_OPTIONS else 2
        )

        # Tabs Bean (espresso 1.4.0)
        self.tabs = Tabs(
            titles=[tr(t) for t in self.TABS],
            active_tab=self.active_tab,
            tab_style=TabStyle.PILL,
            show_numbers=False,
        )
        self._apply_theme_to_tabs()
        tab_bounds: list[tuple[int, int]] = []
        cur_tab_x = 3
        for title in self.tabs.titles:
            btn_w = string_width(title) + 2
            tab_bounds.append((cur_tab_x, cur_tab_x + btn_w))
            cur_tab_x += btn_w + 2
        self.tab_bounds = tab_bounds

        self._sync_focus()

    def _apply_theme_to_tabs(self) -> None:
        self.tabs.active_pill = (
            Style()
            .bold(True)
            .background(self.current_theme.accent_primary)
            .foreground(self.current_theme.bg_primary)
            .padding(0, 1)
        )
        self.tabs.inactive_pill = (
            Style()
            .background(self.current_theme.bg_highlight)
            .foreground(self.current_theme.fg_muted)
            .padding(0, 1)
        )

    @property
    def language(self) -> str:
        return self.LANGUAGES[self.language_idx]

    def _current_plugin_schema_items(self) -> list[tuple[str, dict[str, Any]]]:
        if not self.plugin_list:
            return []
        p = self.plugin_list[self.plugin_idx % len(self.plugin_list)]
        schema = getattr(p.metadata, "settings_schema", {}) or {}
        return list(schema.items())

    def _active_plugin_text_input(self) -> TextInput | None:
        if self.active_tab != 4 or not self.plugin_list:
            return None
        items = self._current_plugin_schema_items()
        idx = self.focus_idx - 3
        if 0 <= idx < len(items):
            p = self.plugin_list[self.plugin_idx % len(self.plugin_list)]
            s_key, _ = items[idx]
            return self.plugin_text_inputs.get((p.metadata.id, s_key))
        return None

    @property
    def update_notice_mode(self) -> str:
        return self.UPDATE_NOTICE_MODES[self.update_notice_mode_idx]

    def _get_active_theme_key(self) -> str:
        fam = THEME_FAMILIES[self.theme_idx]
        mode = COLOR_MODES[self.color_mode_idx]
        return f"{fam}_{mode}" if mode == "light" else fam

    def _apply_theme_to_inputs(self) -> None:
        target_key = self._get_active_theme_key()
        self.current_theme = THEMES.get(target_key, THEMES.get(THEME_FAMILIES[self.theme_idx], self.current_theme))
        styles = self.current_theme.text_input_styles()
        self.input_download_dir.style = styles["style"]
        self.input_download_dir.placeholder_style = styles["placeholder_style"]
        self.input_download_dir.prompt_style = styles["prompt_style"]
        self.input_plugin_auth_key.style = styles["style"]
        self.input_plugin_auth_key.placeholder_style = styles["placeholder_style"]
        self.input_plugin_auth_key.prompt_style = styles["prompt_style"]
        for ti in self.plugin_text_inputs.values():
            ti.style = styles["style"]
            ti.placeholder_style = styles["placeholder_style"]
            ti.prompt_style = styles["prompt_style"]
        self._apply_theme_to_tabs()

    def _sync_focus(self) -> None:
        if (self.active_tab == 1 and self.focus_idx == 1) or (self.focus_idx == 0 and self.active_tab == 1):
            self.input_download_dir.focus()
        else:
            self.input_download_dir.blur()

        active_ti = self._active_plugin_text_input()
        for ti in self.plugin_text_inputs.values():
            if ti is active_ti:
                ti.focus()
            else:
                ti.blur()
        if active_ti is None and self.input_plugin_auth_key not in self.plugin_text_inputs.values():
            self.input_plugin_auth_key.blur()

    def _cycle_row(self, row_idx: int, delta: int = 1) -> None:
        """Cycle or toggle the setting on a specific row."""
        if row_idx == 0:
            if delta > 0:
                self.tabs.next_tab()
            else:
                self.tabs.prev_tab()
            self.active_tab = self.tabs.active_tab
            self._sync_focus()
            return

        if self.active_tab == 0:
            if row_idx == 1:
                self.backend_idx = (self.backend_idx + delta) % len(self.IMAGE_BACKENDS)
            elif row_idx == 2:
                self.theme_idx = (self.theme_idx + delta) % len(self.THEME_FAMILIES)
                self._apply_theme_to_inputs()
            elif row_idx == 3:
                self.color_mode_idx = (self.color_mode_idx + delta) % len(self.COLOR_MODES)
                self._apply_theme_to_inputs()
            elif row_idx == 4:
                self.threading_enabled = not self.threading_enabled
            elif row_idx == 5:
                self.icon_mode_idx = (self.icon_mode_idx + delta) % len(self.ICON_MODES)
            elif row_idx == 6:
                self.allow_remote_images = not self.allow_remote_images
            elif row_idx == 7:
                self.language_idx = (self.language_idx + delta) % len(self.LANGUAGES)
                set_language(self.LANGUAGES[self.language_idx])
                return

        elif self.active_tab == 1:
            if row_idx == 1:
                self.focus_idx = 1
                self._sync_focus()
            elif row_idx in (2, 5):
                self.show_raw_headers = not self.show_raw_headers
            elif row_idx in (3, 8):
                self.count_mode_idx = (self.count_mode_idx + delta) % len(self.FOLDER_COUNT_MODES)
            elif row_idx in (4, 15):
                self.external_editor_idx = (self.external_editor_idx + delta) % len(self.EXTERNAL_EDITORS)

        elif self.active_tab == 2:
            if row_idx in (1, 6):
                self.sync_on_startup = not self.sync_on_startup
            elif row_idx in (2, 13):
                self.imap_push_enabled = not self.imap_push_enabled
            elif row_idx in (3, 12):
                self.sync_interval_idx = (self.sync_interval_idx + delta) % len(self.AUTO_SYNC_INTERVALS)
            elif row_idx in (4, 9):
                self.batch_idx = (self.batch_idx + delta) % len(self.FETCH_BATCH_SIZES)

        elif self.active_tab == 3:
            if row_idx in (1, 14):
                self.keymap_preset_idx = (self.keymap_preset_idx + delta) % len(self.KEYMAP_PRESETS)
            elif row_idx in (2, 10):
                self.desktop_notifications = not self.desktop_notifications
            elif row_idx in (3, 11):
                self.notification_sound = not self.notification_sound
            elif row_idx == 4:
                self.check_updates_startup = not self.check_updates_startup
            elif row_idx == 5:
                self.update_notice_mode_idx = (self.update_notice_mode_idx + delta) % len(self.UPDATE_NOTICE_MODES)
            elif row_idx == 6:
                self.show_splash_startup = not self.show_splash_startup

        elif self.active_tab == 4:
            if row_idx == 1:
                if self.plugin_list:
                    self.plugin_idx = (self.plugin_idx + delta) % len(self.plugin_list)
                    self._sync_focus()
            elif row_idx == 2:
                if self.plugin_list:
                    p = self.plugin_list[self.plugin_idx]
                    self.plugin_enabled[p.metadata.id] = not self.plugin_enabled.get(p.metadata.id, True)
            elif row_idx >= 3 and self.plugin_list:
                p = self.plugin_list[self.plugin_idx]
                pid = p.metadata.id
                items = self._current_plugin_schema_items()
                s_idx = row_idx - 3
                if 0 <= s_idx < len(items):
                    s_key, s_spec = items[s_idx]
                    s_type = str(s_spec.get("type", "str")).lower()
                    cur_val = self.plugin_settings_values.get(pid, {}).get(
                        s_key, str(s_spec.get("default", ""))
                    )
                    if s_type in ("str", "secret", "password", "text"):
                        self.focus_idx = row_idx
                        self._sync_focus()
                    elif s_type == "bool":
                        is_true = cur_val.lower() in ("1", "true", "yes")
                        self.plugin_settings_values.setdefault(pid, {})[s_key] = "false" if is_true else "true"
                    elif s_type == "choice":
                        opts = [str(o) for o in s_spec.get("options", [])]
                        if opts:
                            try:
                                c_i = opts.index(cur_val)
                            except ValueError:
                                c_i = 0
                            new_val = opts[(c_i + delta) % len(opts)]
                            self.plugin_settings_values.setdefault(pid, {})[s_key] = new_val
                            if pid == "deepl_translate" and s_key == "target_lang":
                                t_codes = [c for c, _ in self.DEEPL_TARGET_LANGS]
                                if new_val in t_codes:
                                    self.deepl_target_lang_idx = t_codes.index(new_val)
                            elif pid == "deepl_translate" and s_key == "formality":
                                if new_val in self.DEEPL_FORMALITIES:
                                    self.deepl_formality_idx = self.DEEPL_FORMALITIES.index(new_val)
                    elif s_type == "int":
                        int_opts = [str(x) for x in s_spec.get("options", self.DEEPL_CACHE_OPTIONS)]
                        try:
                            c_i = int_opts.index(str(cur_val))
                        except ValueError:
                            c_i = 0
                        new_val = int_opts[(c_i + delta) % len(int_opts)]
                        self.plugin_settings_values.setdefault(pid, {})[s_key] = new_val
                        if pid == "deepl_translate" and s_key == "cache_days":
                            try:
                                self.deepl_cache_days_idx = self.DEEPL_CACHE_OPTIONS.index(int(new_val))
                            except ValueError:
                                pass

        # Direct legacy row compatibility regardless of active tab
        if row_idx == 7 and self.active_tab != 0:
            self.allow_remote_images = not self.allow_remote_images
        elif row_idx == 8:
            self.count_mode_idx = (self.count_mode_idx + delta) % len(self.FOLDER_COUNT_MODES)
        elif row_idx == 9:
            self.batch_idx = (self.batch_idx + delta) % len(self.FETCH_BATCH_SIZES)
        elif row_idx == 10:
            self.desktop_notifications = not self.desktop_notifications
        elif row_idx == 11:
            self.notification_sound = not self.notification_sound
        elif row_idx == 12:
            self.sync_interval_idx = (self.sync_interval_idx + delta) % len(self.AUTO_SYNC_INTERVALS)
        elif row_idx == 13:
            self.imap_push_enabled = not self.imap_push_enabled
        elif row_idx == 14:
            self.keymap_preset_idx = (self.keymap_preset_idx + delta) % len(self.KEYMAP_PRESETS)
        elif row_idx == 15:
            self.external_editor_idx = (self.external_editor_idx + delta) % len(self.EXTERNAL_EDITORS)

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[PreferencesModal, Cmd | None]:
        if isinstance(msg, TabChangeMsg):
            self.active_tab = msg.index
            self.tabs.active_tab = msg.index
            self.focus_idx = 1
            self._sync_focus()
            return self, None

        # 1. Mouse Interaction
        if isinstance(msg, MouseMsg):
            app_w = getattr(self, "last_app_w", 80)
            app_h = getattr(self, "last_app_h", 24)
            modal_w = getattr(self, "last_modal_w", min(74, max(56, app_w - 8)))
            modal_h = getattr(self, "last_modal_h", 24)
            pos_x = getattr(self, "last_pos_x", max(0, (app_w - modal_w) // 2))
            pos_y = getattr(self, "last_pos_y", max(0, (app_h - modal_h) // 2))

            # Check if mouse event is within modal bounds
            if pos_y <= msg.y < pos_y + modal_h and pos_x <= msg.x < pos_x + modal_w:
                rel_y = msg.y - pos_y
                rel_x = msg.x - pos_x
                # Content lines start at rel_y = 2 (border + padding)
                row_idx = rel_y - 2

                # Mouse Wheel cycling
                if msg.button in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN):
                    delta = -1 if msg.button == MouseButton.WHEEL_UP else 1
                    target_row = row_idx if 0 <= row_idx <= 15 else self.focus_idx
                    if target_row == 0:
                        self.tabs, tab_cmd = self.tabs.update(msg)
                        self.active_tab = self.tabs.active_tab
                        self._sync_focus()
                        return self, tab_cmd
                    self._cycle_row(target_row, delta)
                    return self, None

                # Mouse Left Click
                if msg.action == MouseAction.PRESS and msg.button == MouseButton.LEFT:
                    # Check button row
                    btn_row = getattr(self, "buttons_row_offset", 17)
                    if row_idx == btn_row:
                        save_bounds = getattr(self, "save_btn_bounds", None)
                        cancel_bounds = getattr(self, "cancel_btn_bounds", None)
                        if save_bounds and save_bounds[0] <= rel_x < save_bounds[1]:
                            return self._save_preferences()
                        if cancel_bounds and cancel_bounds[0] <= rel_x < cancel_bounds[1]:
                            return self, lambda: ModalClosedMsg("Closed preferences.")
                        if rel_x < modal_w // 2:
                            return self._save_preferences()
                        return self, lambda: ModalClosedMsg("Closed preferences.")

                    # Check tab bar click (row 0)
                    if row_idx == 0:
                        tab_mouse = MouseMsg(x=rel_x - 3, y=0, button=msg.button, action=msg.action)
                        self.tabs, tab_cmd = self.tabs.update(tab_mouse)
                        if self.tabs.active_tab != self.active_tab:
                            self.active_tab = self.tabs.active_tab
                            self.focus_idx = 1
                            self._sync_focus()
                            return self, tab_cmd
                        tab_bounds = getattr(self, "tab_bounds", None)
                        if tab_bounds:
                            for idx, (start_x, end_x) in enumerate(tab_bounds):
                                if start_x <= rel_x < end_x:
                                    self.tabs.set_active(idx)
                                    self.active_tab = idx
                                    self.focus_idx = 1
                                    self._sync_focus()
                                    return self, None
                            if rel_x < tab_bounds[0][0]:
                                self.tabs.set_active(0)
                                self.active_tab = 0
                            elif rel_x >= tab_bounds[-1][1]:
                                self.tabs.set_active(len(tab_bounds) - 1)
                                self.active_tab = len(tab_bounds) - 1
                            else:
                                for idx, (start_x, end_x) in enumerate(tab_bounds):
                                    if rel_x == end_x or (idx + 1 < len(tab_bounds) and end_x <= rel_x < tab_bounds[idx + 1][0]):
                                        self.tabs.set_active(idx)
                                        self.active_tab = idx
                                        break
                        self.focus_idx = 1
                        self._sync_focus()
                        return self, None

                    # Check setting rows (1 to 15)
                    if 1 <= row_idx <= 15:
                        self.focus_idx = row_idx
                        self._sync_focus()
                        delta = -1 if rel_x < 28 else 1
                        self._cycle_row(row_idx, delta)
                        return self, None

            return self, None

        # 2. Keyboard Interaction
        if isinstance(msg, KeyMsg):
            k = str(msg.key).lower()
            if k == "esc":
                return self, lambda: ModalClosedMsg("Closed preferences.")

            if k in ("enter", "ctrl+s"):
                return self._save_preferences()

            # Direct tab switching via 1, 2, 3, 4, 5 using Tabs bean
            if k in ("1", "2", "3", "4", "5"):
                self.tabs.set_active(int(k) - 1)
                self.active_tab = self.tabs.active_tab
                self.focus_idx = 1
                self._sync_focus()
                return self, None

            # Tab cycling with [ and ]
            if k in ("[", "alt+left"):
                self.tabs.prev_tab()
                self.active_tab = self.tabs.active_tab
                self.focus_idx = 1
                self._sync_focus()
                return self, None

            if k in ("]", "alt+right"):
                self.tabs.next_tab()
                self.active_tab = self.tabs.active_tab
                self.focus_idx = 1
                self._sync_focus()
                return self, None

            plugin_schema_len = len(self._current_plugin_schema_items())
            tab_max = {0: 7, 1: 4, 2: 4, 3: 6, 4: max(2, 2 + plugin_schema_len)}.get(self.active_tab, 4)

            if k in ("tab", "down"):
                if self.focus_idx == 0:
                    self.focus_idx = 1
                elif 1 <= self.focus_idx < tab_max:
                    self.focus_idx += 1
                elif self.focus_idx == tab_max:
                    self.focus_idx = 17
                elif self.focus_idx in (16, 17):
                    self.focus_idx = 0
                else:
                    self.focus_idx = 1
                self._sync_focus()
                return self, None

            if k in ("shift+tab", "up"):
                if self.focus_idx in (16, 17):
                    self.focus_idx = tab_max
                elif self.focus_idx > 1:
                    self.focus_idx -= 1
                elif self.focus_idx == 1:
                    self.focus_idx = 0
                elif self.focus_idx == 0:
                    self.focus_idx = 17
                self._sync_focus()
                return self, None

            # Cycling / toggling options via arrows / space / h / l
            if k in ("left", "right", "h", "l", " ", "space"):
                delta = 1 if k in ("right", "l", " ", "space") else -1
                if self.focus_idx == 0:
                    if delta > 0:
                        self.tabs.next_tab()
                    else:
                        self.tabs.prev_tab()
                    self.active_tab = self.tabs.active_tab
                    self._sync_focus()
                    return self, None
                active_ti = self._active_plugin_text_input()
                if not (self.active_tab == 1 and self.focus_idx in (0, 1)) and active_ti is None:
                    self._cycle_row(self.focus_idx, delta)
                    return self, None

        if (self.active_tab == 1 and self.focus_idx in (0, 1)) or self.focus_idx == 0:
            self.input_download_dir, cmd = self.input_download_dir.update(msg)
            return self, cmd

        active_ti = self._active_plugin_text_input()
        if active_ti is not None:
            p = self.plugin_list[self.plugin_idx % len(self.plugin_list)]
            items = self._current_plugin_schema_items()
            s_key, _ = items[self.focus_idx - 3]
            updated_ti, cmd = active_ti.update(msg)
            self.plugin_text_inputs[(p.metadata.id, s_key)] = updated_ti
            self.plugin_settings_values.setdefault(p.metadata.id, {})[s_key] = updated_ti.value
            if p.metadata.id == "deepl_translate" and s_key == "auth_key":
                self.input_plugin_auth_key = updated_ti
            return self, cmd

        return self, None

    def _save_preferences(self) -> tuple[PreferencesModal, Cmd | None]:
        dir_val = self.input_download_dir.value.strip()
        if not dir_val:
            self.error_msg = "Download folder cannot be empty."
            return self, None

        try:
            target_dl = Path(dir_val).expanduser().resolve()
            target_dl.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self.error_msg = f"Invalid download directory: {e}"
            return self, None

        fam = THEME_FAMILIES[self.theme_idx]
        mode = COLOR_MODES[self.color_mode_idx]
        theme_val = f"{fam}_{mode}" if mode == "light" else fam
        backend_val = self.IMAGE_BACKENDS[self.backend_idx]
        count_mode_val = self.FOLDER_COUNT_MODES[self.count_mode_idx]
        batch_val = self.FETCH_BATCH_SIZES[self.batch_idx]
        keymap_val = self.KEYMAP_PRESETS[self.keymap_preset_idx]
        icon_mode_val = self.ICON_MODES[self.icon_mode_idx]
        lang_val = self.LANGUAGES[self.language_idx]
        set_language(lang_val)

        self.store.set_setting("download_dir", str(target_dl))
        self.store.set_setting("image_backend", backend_val)
        self.store.set_setting("theme", theme_val)
        self.store.set_setting("color_mode", mode)
        self.store.set_setting("threading", "1" if self.threading_enabled else "0")
        self.store.set_setting("show_raw_headers", "1" if self.show_raw_headers else "0")
        self.store.set_setting("sync_on_startup", "1" if self.sync_on_startup else "0")
        self.store.set_setting("allow_remote_images", "1" if self.allow_remote_images else "0")
        self.store.set_setting("folder_count_mode", count_mode_val)
        self.store.set_setting("fetch_batch_size", str(batch_val))
        self.store.set_setting("desktop_notifications", "1" if self.desktop_notifications else "0")
        self.store.set_setting("notification_sound", "1" if self.notification_sound else "0")
        sync_interval_val = self.AUTO_SYNC_INTERVALS[self.sync_interval_idx]
        self.store.set_setting("auto_sync_interval", str(sync_interval_val))
        self.store.set_setting("imap_push_enabled", "1" if self.imap_push_enabled else "0")
        self.store.set_setting("keymap_preset", keymap_val)
        ext_ed_val = self.EXTERNAL_EDITORS[self.external_editor_idx]
        self.store.set_setting("external_editor", ext_ed_val)
        self.store.set_setting("icon_mode", icon_mode_val)
        self.store.set_setting("check_updates_startup", "1" if self.check_updates_startup else "0")
        self.store.set_setting("show_splash_startup", "1" if self.show_splash_startup else "0")
        unm_val = self.UPDATE_NOTICE_MODES[self.update_notice_mode_idx]
        self.store.set_setting("update_notice_mode", unm_val)
        self.store.set_setting("language", lang_val)

        if self.plugin_manager:
            # Sync any direct edits to legacy DeepL properties if changed directly by tests/callers
            if ("deepl_translate", "auth_key") in self.plugin_text_inputs:
                self.plugin_settings_values.setdefault("deepl_translate", {})[
                    "auth_key"
                ] = self.input_plugin_auth_key.value.strip()

            for pl in self.plugin_list:
                pid = pl.metadata.id
                en = self.plugin_enabled.get(pid, True)
                self.plugin_manager.set_enabled(pid, en)

                schema = getattr(pl.metadata, "settings_schema", {}) or {}
                for s_key, s_spec in schema.items():
                    if (pid, s_key) in self.plugin_text_inputs:
                        val_to_save = self.plugin_text_inputs[(pid, s_key)].value.strip()
                    else:
                        val_to_save = str(
                            self.plugin_settings_values.get(pid, {}).get(
                                s_key, s_spec.get("default", "")
                            )
                        )
                    self.plugin_manager.set_plugin_setting(pid, s_key, val_to_save)

        return self, lambda: PreferencesSavedMsg(
            download_dir=str(target_dl),
            image_backend=backend_val,
            theme=theme_val,
            threading=self.threading_enabled,
            show_raw_headers=self.show_raw_headers,
            sync_on_startup=self.sync_on_startup,
            allow_remote_images=self.allow_remote_images,
            folder_count_mode=count_mode_val,
            fetch_batch_size=batch_val,
            desktop_notifications=self.desktop_notifications,
            notification_sound=self.notification_sound,
            auto_sync_interval=sync_interval_val,
            imap_push_enabled=self.imap_push_enabled,
            keymap_preset=keymap_val,
            external_editor=ext_ed_val,
            icon_mode=icon_mode_val,
            check_updates_startup=self.check_updates_startup,
            update_notice_mode=unm_val,
            language=lang_val,
            show_splash_startup=self.show_splash_startup,
        )

    def view(self, width: int = 80, height: int = 24) -> str:
        modal_w = min(74, max(56, width - 8))
        self.last_app_w = width
        self.last_app_h = height
        self.last_modal_w = modal_w

        rows: list[str] = []

        # Row 0: Tabs Bar using espresso Tabs bean
        self.tabs.titles = [tr(t) for t in self.TABS]
        self.tabs.active_tab = self.active_tab
        self._apply_theme_to_tabs()

        tab_bounds: list[tuple[int, int]] = []
        cur_tab_x = 3
        for title in self.tabs.titles:
            btn_w = string_width(title) + 2
            tab_bounds.append((cur_tab_x, cur_tab_x + btn_w))
            cur_tab_x += btn_w + 2
        self.tab_bounds = tab_bounds
        rows.append(self.tabs.view())

        def _opt_style(idx: int, text: str) -> str:
            if idx == self.focus_idx:
                return Style().bold(True).foreground(self.current_theme.accent_primary).render(text)
            return Style().foreground(self.current_theme.fg_primary).render(text)

        if self.active_tab == 0:
            # Tab 0: Appearance
            cur_b = self.IMAGE_BACKENDS[self.backend_idx].upper()
            rows.append(f"{tr('Image Rendering Mode:'):<21} ◀ {_opt_style(1, cur_b)} ▶")

            cur_fam_label = self.THEME_FAMILIES[self.theme_idx].title()
            rows.append(f"{tr('Color Theme:'):<21} ◀ {_opt_style(2, cur_fam_label)} ▶")

            cur_mode_str = tr("Dark") if self.COLOR_MODES[self.color_mode_idx] == "dark" else tr("Light")
            rows.append(f"{tr('Color Mode:'):<21} ◀ {_opt_style(3, cur_mode_str)} ▶")

            th_val = tr("[x] Enabled") if self.threading_enabled else tr("[ ] Disabled")
            rows.append(f"{tr('Message Threading:'):<21} {_opt_style(4, th_val)}")

            cur_im = tr(self.ICON_MODE_LABELS.get(self.ICON_MODES[self.icon_mode_idx], "Emoji"))
            rows.append(f"{tr('Icons & Emojis:'):<21} ◀ {_opt_style(5, cur_im)} ▶")

            ri_val = tr("[x] Allowed") if self.allow_remote_images else tr("[ ] Blocked")
            rows.append(f"{tr('Remote Image Fetch:'):<21} {_opt_style(6, ri_val)}")

            cur_lang_code = self.LANGUAGES[self.language_idx]
            cur_lang_label = self.LANGUAGE_LABELS.get(cur_lang_code, cur_lang_code.upper())
            rows.append(f"{tr('Language:'):<21} ◀ {_opt_style(7, cur_lang_label)} ▶")

            rows.append("")
            rows.append(
                Style()
                .foreground(self.current_theme.fg_secondary)
                .render(tr("  💡 Theme & Display Settings:"))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Themes apply TrueColor palettes across all panes and dialogs."))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Icon mode selects between Color Emoji, Monochrome Unicode, or Plain Text."))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Language localizes UI menus, panes, and settings (EN / DA / DE / ES)."))
            )
            rows.append("")
            rows.append("")
            rows.append("")
            rows.append("")

        elif self.active_tab == 1:
            # Tab 1: Mail & Reading
            self.input_download_dir.prompt = f"{tr('Download Folder:'):<21}"
            self.input_download_dir.placeholder = tr("Download folder path...")
            rows.append(self.input_download_dir.view())

            rh_val = tr("[x] Enabled") if self.show_raw_headers else tr("[ ] Disabled")
            rows.append(f"{tr('Show Raw RFC Headers:'):<21} {_opt_style(2, rh_val)}")

            cur_cm = tr("Unread Only") if self.FOLDER_COUNT_MODES[self.count_mode_idx] == "unread_only" else tr("Unread & Total")
            rows.append(f"{tr('Folder Email Counts:'):<21} ◀ {_opt_style(3, cur_cm)} ▶")

            cur_ee = self.EXTERNAL_EDITORS[self.external_editor_idx].upper()
            rows.append(f"{tr('External Editor:'):<21}  ◀ {_opt_style(4, cur_ee)} ▶")

            rows.append("")
            rows.append("")
            rows.append("")
            rows.append(
                Style()
                .foreground(self.current_theme.fg_secondary)
                .render(tr("  💡 Mail & Reading Settings:"))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Press Ctrl+O in Compose to edit with your external terminal editor."))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Raw RFC 5322 headers can be toggled with 'H' in the reading pane."))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Download folder sets the target path when saving attachments ('w')."))
            )
            rows.append("")
            rows.append("")
            rows.append("")
            rows.append("")

        elif self.active_tab == 2:
            # Tab 2: Sync & Network
            su_val = tr("[x] Enabled") if self.sync_on_startup else tr("[ ] Disabled")
            rows.append(f"{tr('Sync On Startup:'):<21} {_opt_style(1, su_val)}")

            push_val = tr("[x] Enabled (Real-time)") if self.imap_push_enabled else tr("[ ] Disabled")
            rows.append(f"{tr('IMAP Push (IDLE):'):<21} {_opt_style(2, push_val)}")

            cur_asi = self.AUTO_SYNC_INTERVALS[self.sync_interval_idx]
            cur_asi_label = tr(self.AUTO_SYNC_LABELS.get(cur_asi, f"{cur_asi}s"))
            rows.append(f"{tr('Auto-Sync Interval:'):<21}  ◀ {_opt_style(3, cur_asi_label)} ▶")

            cur_bs = f"{self.FETCH_BATCH_SIZES[self.batch_idx]} {tr('emails')}"
            rows.append(f"{tr('Fetch Batch Size:'):<21} ◀ {_opt_style(4, cur_bs)} ▶")

            rows.append("")
            rows.append("")
            rows.append("")
            rows.append(
                Style()
                .foreground(self.current_theme.fg_secondary)
                .render(tr("  💡 Sync & Network Settings:"))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • IMAP IDLE maintains real-time push for instant email delivery."))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Auto-sync periodically polls subscribed folders in background."))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Fetch batch size controls messages fetched per IMAP page."))
            )
            rows.append("")
            rows.append("")
            rows.append("")
            rows.append("")

        elif self.active_tab == 3:
            # Tab 3: Keys & System
            cur_kp = self.KEYMAP_PRESETS[self.keymap_preset_idx].upper()
            rows.append(f"{tr('Keyboard Shortcuts:'):<22} ◀ {_opt_style(1, cur_kp)} ▶")

            notif_val = tr("[x] Enabled") if self.desktop_notifications else tr("[ ] Disabled")
            rows.append(f"{tr('Desktop Notifications:'):<22} {_opt_style(2, notif_val)}")

            sound_val = tr("[x] Enabled") if self.notification_sound else tr("[ ] Disabled")
            rows.append(f"{tr('Notification Sound:'):<22} {_opt_style(3, sound_val)}")

            updates_val = tr("[x] Enabled (On Startup)") if self.check_updates_startup else tr("[ ] Disabled")
            rows.append(f"{tr('Check For Updates:'):<22} {_opt_style(4, updates_val)}")

            unm_label = tr(self.UPDATE_NOTICE_LABELS.get(self.UPDATE_NOTICE_MODES[self.update_notice_mode_idx], "Toast"))
            rows.append(f"{tr('Update Notice Mode:'):<22} ◀ {_opt_style(5, unm_label)} ▶")

            splash_val = tr("[x] Enabled (On Startup)") if self.show_splash_startup else tr("[ ] Disabled")
            rows.append(f"{tr('Startup Splash Screen:'):<22} {_opt_style(6, splash_val)}")

            rows.append("")
            rows.append(
                Style()
                .foreground(self.current_theme.fg_secondary)
                .render(tr("  💡 Shortcuts & System Alerts:"))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Keymap presets configure Vim, Gmail, Pine, or Default bindings."))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • System notifications dispatch via notify-send, osascript, or PowerShell."))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Sound alerts trigger terminal bell cues on newly arrived messages."))
            )
            rows.append("")
            rows.append("")
            rows.append("")
            rows.append("")

        else:
            # Tab 4: Plugins
            if self.plugin_list:
                p = self.plugin_list[self.plugin_idx % len(self.plugin_list)]
                meta = p.metadata
                pid = meta.id
                p_label = f"{meta.icon} {tr(meta.name)} v{meta.version}"
                rows.append(f"{tr('Select Plugin:'):<22} ◀ {_opt_style(1, p_label)} ▶")

                en_val = tr("[x] Enabled") if self.plugin_enabled.get(pid, True) else tr("[ ] Disabled")
                rows.append(f"{tr('Plugin Status:'):<22} {_opt_style(2, en_val)}")

                schema_items = self._current_plugin_schema_items()
                for s_offset, (s_key, s_spec) in enumerate(schema_items):
                    row_num = 3 + s_offset
                    s_type = str(s_spec.get("type", "str")).lower()
                    s_label = tr(str(s_spec.get("label", s_key)))
                    label_col = f"{s_label[:30] + ':':<31}"
                    cur_val = str(
                        self.plugin_settings_values.get(pid, {}).get(
                            s_key, s_spec.get("default", "")
                        )
                    )

                    if s_type in ("str", "secret", "password", "text"):
                        ti = self.plugin_text_inputs.get((pid, s_key))
                        if ti is not None:
                            raw_lbl = "API Auth Key" if (pid == "deepl_translate" and s_key == "auth_key") else str(s_spec.get("label", s_key))
                            p_lbl = tr(raw_lbl)
                            ti.prompt = f"{p_lbl[:30] + ':':<32}"
                            ti.width = max(24, modal_w - 6)
                            rows.append(ti.view())
                        else:
                            rows.append(f"{label_col} {_opt_style(row_num, cur_val)}")
                    elif s_type == "bool":
                        is_true = cur_val.lower() in ("1", "true", "yes")
                        b_str = tr("[x] Enabled") if is_true else tr("[ ] Disabled")
                        rows.append(f"{label_col} {_opt_style(row_num, b_str)}")
                    elif s_type == "choice":
                        disp_val = cur_val
                        if pid == "deepl_translate" and s_key == "target_lang":
                            lang_dict = dict(self.DEEPL_TARGET_LANGS)
                            if cur_val in lang_dict:
                                disp_val = f"{cur_val} ({tr(lang_dict[cur_val])})"
                        rows.append(f"{label_col} ◀ {_opt_style(row_num, disp_val)} ▶")
                    elif s_type == "int":
                        disp_val = f"{cur_val} {tr('days')}" if "days" in s_key else cur_val
                        rows.append(f"{label_col} ◀ {_opt_style(row_num, disp_val)} ▶")
                    else:
                        rows.append(f"{label_col} {_opt_style(row_num, cur_val)}")

                while len(rows) < 7:
                    rows.append("")
            else:
                rows.append(
                    Style()
                    .italic(True)
                    .foreground(self.current_theme.fg_muted)
                    .render(tr("  No plugins installed or discovered."))
                )
                rows.append("")
                rows.append("")
                rows.append("")
                rows.append("")
                rows.append("")

            rows.append("")
            if self.plugin_list:
                sel_meta = self.plugin_list[self.plugin_idx].metadata
                rows.append(
                    Style()
                    .bold(True)
                    .foreground(self.current_theme.fg_secondary)
                    .render(truncate_ansi(f"  {sel_meta.icon} {tr(sel_meta.name)}: {tr(sel_meta.description)}", modal_w - 6))
                )
            else:
                rows.append("")
            rows.append(
                Style()
                .foreground(self.current_theme.fg_secondary)
                .render(tr("  💡 Built-in Plugin Shortcuts & Features:"))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • DeepL (Ctrl+T): Translate emails & drafts  │  AI Assistant (Ctrl+Y / Ctrl+B)"))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • DMARC & Auth (Ctrl+D): Inspect SPF/DKIM/DMARC & XML/GZ/ZIP DMARC reports"))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • URL Launcher (Ctrl+O): Links list  │  Unsubscribe (Ctrl+K)  │  Grammar (Ctrl+L)"))
            )
            rows.append(
                Style()
                .foreground(self.current_theme.fg_muted)
                .render(tr("  • Phishing Scanner: Automatic alerts for deceptive links & spoofed headers."))
            )
            rows.append("")

        if self.error_msg:
            err_line = Style().bold(True).foreground(self.current_theme.pgp_error_fg).render(f"⚠ {tr(self.error_msg)}")
            if len(rows) > 0 and rows[-1] == "":
                rows[-1] = err_line
            else:
                rows.append(err_line)

        while len(rows) < 17:
            rows.append("")
        if len(rows) > 17:
            rows = rows[:17]

        self.buttons_row_offset = 17

        # Row 17: Buttons row
        save_focused = (self.focus_idx in (16, 17))
        save_lbl = tr(" [ Save Preferences (Enter) ] ")
        cancel_lbl = tr(" [ Cancel (Esc) ] ")
        save_w = string_width(save_lbl)
        cancel_w = string_width(cancel_lbl)
        self.save_btn_bounds = (3, 3 + save_w)
        self.cancel_btn_bounds = (3 + save_w + 3, 3 + save_w + 3 + cancel_w)
        save_btn = (
            Style().bold(True).background(self.current_theme.accent_primary).foreground(self.current_theme.bg_primary).render(save_lbl)
            if save_focused
            else Style().background(self.current_theme.bg_highlight).foreground(self.current_theme.accent_primary).render(save_lbl)
        )
        cancel_btn = Style().background(self.current_theme.bg_highlight).foreground(self.current_theme.fg_muted).render(cancel_lbl)
        rows.append(f"{save_btn}   {cancel_btn}")

        rows.append("")
        rows.append(
            Style()
            .foreground(self.current_theme.fg_muted)
            .render(
                tr("[1-4 / [/]] Tabs  [Tab/↑/↓] Navigate  [Space/Click] Toggle  [Enter] Save  [Esc] Cancel")
            )
        )

        from espressomail.ui.icons import get_modal_title

        modal_title = get_modal_title("preferences", self.ICON_MODES[self.icon_mode_idx])
        rendered = self.current_theme.modal_style(modal_w, modal_title).render("\n".join(rows))
        modal_lines = rendered.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.last_modal_h = len(modal_lines)
        self.last_modal_w = max((string_width(l) for l in modal_lines), default=modal_w)
        self.last_pos_x = max(0, (width - self.last_modal_w) // 2)
        self.last_pos_y = max(0, (height - self.last_modal_h) // 2)
        return rendered


# ---------------------------------------------------------------------------
# 7. Calendar RSVP Modal
# ---------------------------------------------------------------------------


class RSVPModal(Model):
    """Interactive modal to review invitation details and send an iMIP RSVP response."""

    def __init__(
        self,
        account: AccountConfig,
        orig_message: EmailMessage,
        event: CalendarEvent,
        theme: Theme,
        initial_response: str = "ACCEPTED",
    ) -> None:
        self.account = account
        self.orig_message = orig_message
        self.event = event
        self.theme = theme

        self.selected_response = initial_response.upper()
        if self.selected_response not in ("ACCEPTED", "TENTATIVE", "DECLINED"):
            self.selected_response = "ACCEPTED"

        self.comment_input = TextInput(placeholder="Optional note / comment for organizer...")
        self.focused_field = "options"  # "options", "comment", "send_btn", "cancel_btn"

        # Hit-testing coordinates
        self.last_pos_x = 0
        self.last_pos_y = 0
        self.last_modal_w = 64
        self.last_modal_h = 16
        self.options_y_offset = 0
        self.comment_y_offset = 0
        self.buttons_y_offset = 0

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[RSVPModal, Cmd | None]:
        if isinstance(msg, KeyMsg):
            k = str(msg.key).lower()
            if k == "esc":
                return self, lambda: ModalClosedMsg("RSVP response cancelled.")

            if k == "1":
                self.selected_response = "ACCEPTED"
                return self, None
            if k == "2":
                self.selected_response = "TENTATIVE"
                return self, None
            if k == "3":
                self.selected_response = "DECLINED"
                return self, None

            if k in ("tab", "down"):
                order = ["options", "comment", "send_btn", "cancel_btn"]
                idx = order.index(self.focused_field)
                self.focused_field = order[(idx + 1) % len(order)]
                if self.focused_field == "comment":
                    self.comment_input.focus()
                else:
                    self.comment_input.blur()
                return self, None

            if k in ("shift+tab", "up"):
                order = ["options", "comment", "send_btn", "cancel_btn"]
                idx = order.index(self.focused_field)
                self.focused_field = order[(idx - 1) % len(order)]
                if self.focused_field == "comment":
                    self.comment_input.focus()
                else:
                    self.comment_input.blur()
                return self, None

            if self.focused_field == "options":
                if k in ("left", "h"):
                    opts = ["ACCEPTED", "TENTATIVE", "DECLINED"]
                    idx = opts.index(self.selected_response)
                    self.selected_response = opts[max(0, idx - 1)]
                    return self, None
                if k in ("right", "l"):
                    opts = ["ACCEPTED", "TENTATIVE", "DECLINED"]
                    idx = opts.index(self.selected_response)
                    self.selected_response = opts[min(len(opts) - 1, idx + 1)]
                    return self, None
                if k in ("enter", " "):
                    return self._submit()

            elif self.focused_field == "comment":
                if k == "enter":
                    return self._submit()
                self.comment_input, cmd = self.comment_input.update(msg)
                return self, cmd

            elif self.focused_field == "send_btn":
                if k in ("enter", " "):
                    return self._submit()

            elif self.focused_field == "cancel_btn":
                if k in ("enter", " "):
                    return self, lambda: ModalClosedMsg("RSVP response cancelled.")

        if isinstance(msg, MouseMsg) and msg.action == MouseAction.PRESS and msg.button == MouseButton.LEFT:
            rel_x = msg.x - self.last_pos_x
            rel_y = msg.y - self.last_pos_y
            if 0 <= rel_x < self.last_modal_w and 0 <= rel_y < self.last_modal_h:
                line_idx = rel_y - 1
                if line_idx == self.options_y_offset:
                    self.focused_field = "options"
                    self.comment_input.blur()
                    if rel_x < 20:
                        self.selected_response = "ACCEPTED"
                    elif rel_x < 36:
                        self.selected_response = "TENTATIVE"
                    else:
                        self.selected_response = "DECLINED"
                    return self, None
                elif line_idx == self.comment_y_offset:
                    self.focused_field = "comment"
                    self.comment_input.focus()
                    return self, None
                elif line_idx == self.buttons_y_offset:
                    if rel_x < 30:
                        self.focused_field = "send_btn"
                        return self._submit()
                    else:
                        return self, lambda: ModalClosedMsg("RSVP response cancelled.")

        return self, None

    def _submit(self) -> tuple[RSVPModal, Cmd]:
        cmd = lambda: RSVPSubmittedMsg(
            account=self.account,
            orig_message=self.orig_message,
            event=self.event,
            partstat=self.selected_response,
            comment=self.comment_input.value.strip(),
        )
        return self, cmd

    def view(self, width: int = 80, height: int = 24) -> str:
        modal_w = min(68, max(48, width - 8))
        lbl_style = Style().bold(True).foreground(self.theme.accent_primary)
        val_style = Style().foreground(self.theme.fg_primary)
        muted_style = Style().foreground(self.theme.fg_muted)

        rows: list[str] = [
            f"{lbl_style.render(tr('Event:       '))} {val_style.render(truncate_ansi(self.event.summary, modal_w - 18))}",
            f"{lbl_style.render(tr('When:        '))} {val_style.render(self.event.formatted_time_range())}",
        ]
        if self.event.location:
            rows.append(f"{lbl_style.render(tr('Where:       '))} {val_style.render(truncate_ansi(self.event.location, modal_w - 18))}")
        if self.event.organizer_display:
            rows.append(f"{lbl_style.render(tr('Organizer:   '))} {muted_style.render(truncate_ansi(self.event.organizer_display, modal_w - 18))}")

        rows.append("")
        rows.append(lbl_style.render(tr("Your Response:")))
        self.options_y_offset = len(rows)

        # Radio options
        def _fmt_opt(key: str, label: str, shortcut: str, active_color: str) -> str:
            selected = self.selected_response == key
            marker = "●" if selected else "○"
            box = f"[{marker}] [{shortcut}] {tr(label)}"
            if selected:
                return Style().bold(True).foreground(active_color).render(box)
            return Style().foreground(self.theme.fg_muted).render(box)

        opt_accept = _fmt_opt("ACCEPTED", "Accept", "1", self.theme.unread_fg)
        opt_tentative = _fmt_opt("TENTATIVE", "Tentative", "2", self.theme.starred_fg)
        opt_decline = _fmt_opt("DECLINED", "Decline", "3", self.theme.pgp_error_fg)

        options_focus_highlight = " ◄" if self.focused_field == "options" else ""
        rows.append(f"  {opt_accept}    {opt_tentative}    {opt_decline}{options_focus_highlight}")

        rows.append("")
        comment_focus_str = f" ({tr('focused')})" if self.focused_field == "comment" else ""
        rows.append(lbl_style.render(f"{tr('Optional Note / Comment')}{comment_focus_str}:"))
        self.comment_y_offset = len(rows)
        comment_box = self.comment_input.view()
        rows.append(f"  {comment_box}")

        rows.append("")
        self.buttons_y_offset = len(rows)
        send_focus = self.focused_field == "send_btn"
        cancel_focus = self.focused_field == "cancel_btn"

        send_lbl = tr(" [ Send Response (Enter) ] ")
        cancel_lbl = tr(" [ Cancel (Esc) ] ")
        send_btn = (
            Style().bold(True).background(self.theme.accent_primary).foreground(self.theme.bg_primary).render(send_lbl)
            if send_focus
            else Style().background(self.theme.bg_highlight).foreground(self.theme.accent_primary).render(send_lbl)
        )
        cancel_btn = (
            Style().bold(True).background(self.theme.bg_highlight).foreground(self.theme.fg_primary).render(cancel_lbl)
            if cancel_focus
            else Style().background(self.theme.bg_highlight).foreground(self.theme.fg_muted).render(cancel_lbl)
        )
        rows.append(f"  {send_btn}   {cancel_btn}")

        rows.append("")
        rows.append(
            muted_style.render(
                tr("  [1/2/3] Quick response  [Tab/Arrows] Navigate  [Enter] Send  [Esc] Cancel")
            )
        )

        rendered = self.theme.modal_style(modal_w, f"📅\ufe0f {tr('RSVP to Calendar Invitation')}").render("\n".join(rows))
        modal_lines = rendered.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.last_modal_h = len(modal_lines)
        self.last_modal_w = max((string_width(l) for l in modal_lines), default=modal_w)
        self.last_pos_x = max(0, (width - self.last_modal_w) // 2)
        self.last_pos_y = max(0, (height - self.last_modal_h) // 2)
        return rendered


# ---------------------------------------------------------------------------
# 11. Move Message to Folder Modal
# ---------------------------------------------------------------------------


@dataclass
class MoveFolderSubmittedMsg(Msg):
    message_id: str
    account_id: str
    uid: int
    source_folder: str
    target_folder: str


class MoveFolderModal(Model):
    """Modal to select a target mailbox folder and move the active email into it."""

    def __init__(
        self,
        account: AccountConfig | None,
        folders: list[Folder],
        message: EmailMessage,
        theme: Theme,
    ) -> None:
        self.account = account
        self.folders = [f for f in folders if f.name]
        self.message = message
        self.theme = theme
        self.cursor = 0
        self.filter_text = ""
        self.last_modal_w = 64
        self.last_modal_h = 16
        self.last_pos_x = 0
        self.last_pos_y = 0
        self.items_y_offset = 4
        self.buttons_y_offset = 12

    def _filtered_folders(self) -> list[Folder]:
        if not self.filter_text:
            return self.folders
        q = self.filter_text.lower()
        return [f for f in self.folders if q in f.name.lower() or q in f.display_name.lower()]

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[MoveFolderModal, Cmd | None]:
        filtered = self._filtered_folders()
        if isinstance(msg, KeyMsg):
            k = str(msg.key)
            if k in ("esc", "ctrl+c"):
                return self, lambda: ModalClosedMsg()
            if k in ("down", "j"):
                if filtered:
                    self.cursor = (self.cursor + 1) % len(filtered)
                return self, None
            if k in ("up", "k"):
                if filtered:
                    self.cursor = (self.cursor - 1) % len(filtered)
                return self, None
            if k == "backspace":
                if self.filter_text:
                    self.filter_text = self.filter_text[:-1]
                    self.cursor = 0
                return self, None
            if k == "enter":
                if filtered and 0 <= self.cursor < len(filtered):
                    target = filtered[self.cursor]
                    return self, lambda: MoveFolderSubmittedMsg(
                        message_id=self.message.id,
                        account_id=self.message.account_id,
                        uid=self.message.uid,
                        source_folder=self.message.folder,
                        target_folder=target.name,
                    )
                return self, None
            if len(k) == 1 and k.isprintable() and k not in ("\t", "\n", "\r"):
                self.filter_text += k
                self.cursor = 0
                return self, None

        if isinstance(msg, MouseMsg):
            if msg.button in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN):
                if filtered:
                    delta = -1 if msg.button == MouseButton.WHEEL_UP else 1
                    self.cursor = (self.cursor + delta) % len(filtered)
                return self, None
            if msg.action == MouseAction.PRESS and msg.button == MouseButton.LEFT:
                rel_y = msg.y - self.last_pos_y
                rel_x = msg.x - self.last_pos_x
                if 0 <= rel_x < self.last_modal_w and 0 <= rel_y < self.last_modal_h:
                    if self.items_y_offset <= rel_y < self.items_y_offset + len(filtered[:8]):
                        clicked_idx = rel_y - self.items_y_offset
                        if 0 <= clicked_idx < len(filtered):
                            self.cursor = clicked_idx
                            target = filtered[self.cursor]
                            return self, lambda: MoveFolderSubmittedMsg(
                                message_id=self.message.id,
                                account_id=self.message.account_id,
                                uid=self.message.uid,
                                source_folder=self.message.folder,
                                target_folder=target.name,
                            )
                    if rel_y == self.buttons_y_offset:
                        if rel_x < 17:
                            if filtered and 0 <= self.cursor < len(filtered):
                                target = filtered[self.cursor]
                                return self, lambda: MoveFolderSubmittedMsg(
                                    message_id=self.message.id,
                                    account_id=self.message.account_id,
                                    uid=self.message.uid,
                                    source_folder=self.message.folder,
                                    target_folder=target.name,
                                )
                        else:
                            return self, lambda: ModalClosedMsg()
                else:
                    return self, lambda: ModalClosedMsg()
        return self, None

    def view(self, width: int = 80, height: int = 24) -> str:
        modal_w = min(68, max(48, width - 8))
        inner_w = modal_w - 6
        filtered = self._filtered_folders()

        rows: list[str] = []
        subj = (self.message.subject or tr("(No Subject)")).strip()
        rows.append(Style().bold(True).foreground(self.theme.accent_primary).render(f"{tr('Email')}: {subj[:inner_w - 8]}"))
        filter_display = f"{tr('Filter')}: {self.filter_text}_" if self.filter_text else tr("Filter: (type to filter...)")
        rows.append(Style().foreground(self.theme.fg_muted).render(filter_display))
        rows.append("")

        self.items_y_offset = len(rows) + 1
        if not filtered:
            rows.append(Style().italic(True).foreground(self.theme.fg_muted).render(tr("  No matching folders found.")))
        else:
            for idx, f in enumerate(filtered[:8]):
                name_display = f.display_name or f.name
                line = f" {f.icon} {name_display:<30} ({f.total_count} msgs)"
                truncated = truncate_ansi(line, inner_w)
                if idx == self.cursor:
                    rows.append(
                        Style()
                        .bold(True)
                        .foreground(self.theme.bg_primary)
                        .background(self.theme.accent_primary)
                        .width(inner_w)
                        .render(f" ▸{truncated[2:]}" if len(truncated) >= 2 else truncated)
                    )
                else:
                    rows.append(Style().foreground(self.theme.fg_primary).render(f"   {truncated[2:]}" if len(truncated) >= 2 else truncated))

        rows.append("")
        self.buttons_y_offset = len(rows) + 1
        move_btn = Style().bold(True).background(self.theme.accent_primary).foreground(self.theme.bg_primary).render(tr(" [ Move (Enter) ] "))
        cancel_btn = Style().background(self.theme.bg_highlight).foreground(self.theme.fg_muted).render(tr(" [ Cancel (Esc) ] "))
        rows.append(f"  {move_btn}   {cancel_btn}")

        rows.append("")
        rows.append(Style().foreground(self.theme.fg_muted).render(tr("  [↑/↓/j/k] Navigate  [Type] Filter  [Enter] Move  [Esc] Cancel")))

        rendered = self.theme.modal_style(modal_w, f"📁\ufe0f {tr('Move Message to Folder')}").render("\n".join(rows))
        modal_lines = rendered.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.last_modal_h = len(modal_lines)
        self.last_modal_w = max((string_width(l) for l in modal_lines), default=modal_w)
        self.last_pos_x = max(0, (width - self.last_modal_w) // 2)
        self.last_pos_y = max(0, (height - self.last_modal_h) // 2)
        return rendered


class UpdateNoticeModal(Model):
    """Modal dialog displaying notice of a new EspressoMail release."""

    def __init__(
        self,
        current_version: str = "",
        latest_version: str = "",
        release_url: str = "",
        theme: Theme | None = None,
        release_name: str = "",
        release_body: str = "",
        icon_mode: str = "emoji",
        *,
        release: Any | None = None,
        installed_version: str = "",
    ) -> None:
        if release is not None:
            latest_version = getattr(release, "tag_name", getattr(release, "version", latest_version))
            release_url = getattr(release, "html_url", release_url)
            release_name = getattr(release, "name", release_name)
            release_body = getattr(release, "body", release_body)
        if installed_version:
            current_version = installed_version

        self.current_version = current_version
        self.latest_version = latest_version
        self.release_url = release_url
        self.theme = theme if theme is not None else ThemeEngine().current
        self.release_name = release_name
        self.release_body = release_body
        self.icon_mode = icon_mode
        self.last_pos_x = 0
        self.last_pos_y = 0
        self.last_modal_w = 0
        self.last_modal_h = 0

    def init(self) -> Cmd | None:
        return None

    def update(self, msg: Msg) -> tuple[UpdateNoticeModal, Cmd | None]:
        if isinstance(msg, KeyMsg):
            k = str(msg.key).lower()
            if k in ("enter", "esc", "space", " ", "q"):
                return self, lambda: ModalClosedMsg("Update notice dismissed.")
        if isinstance(msg, MouseMsg) and msg.action == MouseAction.PRESS:
            return self, lambda: ModalClosedMsg("Update notice dismissed.")
        return self, None

    def view(self, width: int = 80, height: int = 24) -> str:
        modal_w = min(68, max(46, width - 6))
        inner_w = max(38, modal_w - 4)

        title_icon = "📦" if self.icon_mode == "emoji" else ("⊞" if self.icon_mode == "unicode" else "")
        title_str = f"{title_icon} {tr('Update Available')}" if title_icon else tr("Update Available")

        rows = [
            Style().bold(True).foreground(self.theme.accent_secondary).render(tr("  A newer version of EspressoMail has been released!")),
            "",
            f"  {tr('Installed version:')} {Style().bold(True).render(self.current_version)}",
            f"  {tr('Latest release:   ')} {Style().bold(True).foreground(self.theme.accent_primary).render(self.latest_version)}",
        ]
        if self.release_name and self.release_name.strip() not in (f"v{self.latest_version}", self.latest_version):
            clean_name = sanitize_terminal_text(self.release_name, multiline=False)
            rows.append(f"  {tr('Release name:     ')} {Style().foreground(self.theme.fg_primary).render(truncate_ansi(clean_name, inner_w - 20))}")

        rows.append("")
        rows.append(f"  {tr('Download & Changelog:')}")
        rows.append(f"  {Style().foreground(self.theme.accent_secondary).render(truncate_ansi(self.release_url, inner_w - 4))}")

        if self.release_body:
            body_lines = [l.strip() for l in self.release_body.splitlines() if l.strip() and not l.strip().startswith("#")]
            if body_lines:
                rows.append("")
                rows.append(Style().foreground(self.theme.fg_muted).render(f"  {tr('Highlights:')}"))
                for bl in body_lines[:3]:
                    rows.append(f"    {Style().foreground(self.theme.fg_secondary).render(truncate_ansi(bl, inner_w - 6))}")

        rows.append("")
        ok_btn = Style().bold(True).background(self.theme.accent_primary).foreground(self.theme.bg_primary).render(tr(" [ OK (Enter / Esc) ] "))
        rows.append(f"  {ok_btn}")
        rows.append("")

        rendered = self.theme.modal_style(modal_w, title_str).render("\n".join(rows))
        modal_lines = rendered.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.last_modal_h = len(modal_lines)
        self.last_modal_w = max((string_width(l) for l in modal_lines), default=modal_w)
        self.last_pos_x = max(0, (width - self.last_modal_w) // 2)
        self.last_pos_y = max(0, (height - self.last_modal_h) // 2)
        return rendered

