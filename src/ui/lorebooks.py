import json
from dataclasses import replace
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from ..lorebooks import (
    PROPOSE_LORE,
    WORLD_WARNING,
    Book,
    Entry,
    active_ids,
    export_book,
    preview_import,
)
from ..tools import Tool, ToolResult


def button(label, callback, style=None):
    widget = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
    if style:
        widget.add_css_class(style)
    widget.connect("clicked", lambda *_: callback())
    return widget


def proposal_tool():
    return Tool(
        PROPOSE_LORE,
        "Propose a lorebook change for human review. Use book and entry IDs from this turn's "
        "references. Omit entry to add to an active book. Supply the complete title and content.",
        review_proposal, title=_("Propose lorebook entry"),
        tools_group="Lorebooks", prompt_editable=False, schema={
            "type": "object", "properties": {
                "book": {"type": "string"}, "entry": {"type": "string"},
                "title": {"type": "string"}, "content": {"type": "string"},
                "keywords": {"type": "array", "items": {"type": "string"}},
            }, "required": ["book", "title", "content"], "additionalProperties": False,
        },
    )


def review_proposal(chat_id=None, msg_uuid=None, tool_uuid=None, _origin=None, **args):
    result = ToolResult()
    # Only live Message dispatch supplies a Python capability, never a JSON tool argument.
    if not isinstance(_origin, tuple):
        result.set_output("No interactive lorebook review available.")
        return result
    tab, turn, generation, index = _origin

    def current():
        return (tab.lore_turn is turn and turn.chat_id == chat_id == tab.chat_id
                and tab.stream_number_variable == generation and tab._response_in_progress
                and tab.controller.chats.get(chat_id) is turn.record and index < len(tab.chat)
                and tab.chat[index].get("UUID") == msg_uuid and tab.chat[index].get("User") == "Assistant")

    if not current() or tab.controller.get_tool_response(chat_id, 0, PROPOSE_LORE, tool_uuid, strict=True) is not None:
        result.set_output("Expired lorebook proposal.")
        return result
    try:
        book, before, after = turn.propose(tool_uuid, **args)
        if turn.library.load(book.id).revision != book.revision:
            result.set_output("Lorebook changed since this turn began.")
            return result
    except (TypeError, ValueError, OSError, RecursionError) as exc:
        result.set_output(f"Invalid proposal: {exc}")
        return result

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, css_classes=["card"],
                  margin_top=8, margin_bottom=8)
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=16,
                   margin_bottom=16, margin_start=16, margin_end=16)
    box.append(body)
    body.append(Gtk.Label(label=_("Lorebook: {0}").format(book.name), xalign=0, wrap=True,
                          css_classes=["heading"]))
    for label, value in ((_("Before"), before), (_("After"), after)):
        body.append(Gtk.Label(label=label, xalign=0, css_classes=["dim-label"]))
        text = (_("New entry") if value is None else
                f"{value.title}\n{value.content}\n" + _("Keywords: {0}").format(json.dumps(value.keywords, ensure_ascii=False)))
        body.append(Gtk.Label(label=text, wrap=True, xalign=0, selectable=True))
    actions = Gtk.Box(spacing=8, halign=Gtk.Align.END)
    body.append(actions)
    status = Gtk.Label(xalign=0, wrap=True, visible=False)
    body.append(status)
    result.set_widget(box)
    result.requires_interaction = True
    pending = True

    def finish(approve=False):
        nonlocal pending
        if not pending:
            return
        pending = False
        actions.set_visible(False)
        message = _("Rejected")
        try:
            if result.is_cancelled or not current():
                message = _("Cancelled")
            elif approve:
                turn.library.save(book.with_entry(after))
                message = _("Saved to {0}").format(book.name)
        except (OSError, ValueError, RecursionError) as exc:
            message = _("Not saved: {0}").format(exc)
        finally:
            result.set_output(message)
            status.set_label(message)
            status.set_visible(True)

    def check_origin():
        if pending and (not current() or box.get_parent() is None):
            result.cancel()
        return pending

    actions.append(button(_("Reject"), finish))
    actions.append(button(_("Approve"), lambda: finish(True), "suggested-action"))
    result.set_cancel_callback(finish)
    GLib.timeout_add(500, check_origin)
    return result


class Sheet(Adw.Dialog):
    def __init__(self, title, height=580):
        super().__init__(title=title, content_width=560, content_height=height)
        self.toasts = Adw.ToastOverlay()
        self.set_child(self.toasts)
        self.toolbar = Adw.ToolbarView()
        self.toasts.set_child(self.toolbar)
        self.header = Adw.HeaderBar()
        self.toolbar.add_top_bar(self.header)
        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_start=18,
                            margin_end=18, margin_top=12, margin_bottom=18)
        scroll.set_child(self.body)
        self.toolbar.set_content(scroll)

    def notice(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(str(text))))

    def group(self, title="", description=""):
        group = Adw.PreferencesGroup(title=title, description=description)
        self.body.append(group)
        return group

    def search(self, callback):
        self.query = Gtk.SearchEntry(placeholder_text=_("Search books and entries"), margin_start=18,
                                     margin_end=18, margin_top=6, margin_bottom=8)
        self.query.connect("search-changed", lambda *_: callback())
        self.toolbar.add_top_bar(self.query)

    def confirm(self, title, text, action, callback, destructive=False):
        alert = Adw.AlertDialog(heading=title, body=text)
        alert.add_response("cancel", _("Cancel"))
        alert.add_response("ok", action)
        alert.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive
                                      else Adw.ResponseAppearance.SUGGESTED)
        alert.connect("response", lambda _, response: callback() if response == "ok" else None)
        alert.present(self)


def _matches(entry, query):
    return any(query in value.casefold() for value in (entry.title, entry.content, *entry.keywords))


class LorebooksDialog(Sheet):
    def __init__(self, controller, tab):
        super().__init__(_("Lorebooks"), 620)
        self.controller = controller
        self.library = controller.lorebooks
        self.settings = controller.settings
        self.tab = tab
        self.chat_id = tab.chat_id if tab else None
        self.search(self.refresh)
        group = self.group(_("Matching"), _("Scan recent messages without using long-term memory."))
        for title, key, maximum in ((_("Messages to scan"), "lorebook-depth", 100),
                                    (_("Token budget"), "lorebook-budget", 131072)):
            spin = Adw.SpinRow.new_with_range(1, maximum, 1)
            spin.set_title(title)
            self.settings.bind(key, spin, "value", Gio.SettingsBindFlags.DEFAULT)
            group.add(spin)
        actions = Gtk.Box(spacing=8)
        actions.append(button(_("Import"), self.import_book))
        actions.append(button(_("New book"), self.name_book, "suggested-action"))
        self.books = self.group(_("Profile defaults"), _("Turn on books for this profile."))
        self.books.set_header_suffix(actions)
        self.rows = []
        self.refresh()

    def refresh(self):
        for row in self.rows:
            self.books.remove(row)
        self.rows.clear()
        query = self.query.get_text().casefold()
        enabled = self.settings.get_strv("lorebooks")
        for book in sorted(self.library.books(), key=lambda b: b.name.casefold()):
            if query not in book.name.casefold() and not any(_matches(e, query) for e in book.entries):
                continue
            row = Adw.ActionRow(title=book.name, use_markup=False, activatable=True,
                                subtitle=_("Entries: {0}").format(len(book.entries)))
            switch = Gtk.Switch(active=book.id in enabled, valign=Gtk.Align.CENTER,
                                tooltip_text=_("Enable for profile"))
            switch.connect("notify::active", lambda s, _, key=book.id: self.enable(key, s.get_active()))
            row.add_prefix(switch)
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", lambda _, b=book: BookDialog(self, b).present(self))
            self.rows.append(row)
        if not self.rows:
            self.rows.append(Adw.ActionRow(title=_("No matches") if query else _("Create or import your first book")))
        for row in self.rows:
            self.books.add(row)

    def enable(self, key, active):
        ids = [k for k in self.settings.get_strv("lorebooks") if k != key]
        if active:
            ids.append(key)
        self.settings.set_strv("lorebooks", ids)

    def name_book(self, editor=None):
        sheet = Sheet(_("Rename book") if editor else _("New book"), 210)
        name = Adw.EntryRow(title=_("Book name"), text=editor.book.name if editor else "")
        sheet.group().add(name)

        def save():
            try:
                title = name.get_text().strip()
                book = replace(editor.book, name=title) if editor else Book(title)
                saved = self.library.save(book)
            except (ValueError, OSError) as exc:
                sheet.notice(exc)
                return
            sheet.close()
            self.refresh()
            if editor:
                editor.book = saved
                editor.refresh()
            else:
                BookDialog(self, saved).present(self)

        sheet.body.append(button(_("Save"), save, "suggested-action"))
        name.connect("entry-activated", lambda *_: save())
        sheet.present(editor or self)
        name.grab_focus()

    def import_book(self):
        def opened(dialog, result):
            try:
                file = dialog.open_finish(result)
                name = Path(file.get_basename()).stem
                book, warnings = preview_import(file.load_contents(None)[1].decode("utf-8-sig"), name)
            except GLib.Error as exc:
                if not exc.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                    self.notice(exc)
                return
            except (ValueError, RecursionError) as exc:
                self.notice(exc)
                return
            def save():
                try:
                    self.library.save(book)
                except (ValueError, OSError) as exc:
                    preview.notice(exc)
                    return
                preview.close()
                self.refresh()

            preview = Sheet(_("Import preview"))
            preview.header.pack_end(button(_("Import"), save, "suggested-action"))
            group = preview.group(_("New inactive book"), _("Review entries before enabling this book."))
            group.add(Adw.ActionRow(title=book.name, use_markup=False,
                                    subtitle=_("Entries: {0}").format(len(book.entries))))
            if warnings:
                group.add(Adw.ActionRow(title=_("Conversion warnings"), use_markup=False,
                                        subtitle="\n".join(warnings)))
            entries = preview.group(_("Entries"))
            for e in book.entries:
                entries.add(entry_row(e))
            preview.present(self)

        Gtk.FileDialog(title=_("Import lorebook")).open(self.get_root(), None, opened)


def entry_row(entry):
    state = _("Disabled") if not entry.enabled else _("Pinned") if entry.pinned else ", ".join(entry.keywords)
    return Adw.ActionRow(title=entry.title, subtitle=(state + "\n" + entry.content).strip(),
                         use_markup=False, subtitle_lines=3)


class BookDialog(Sheet):
    def __init__(self, owner, book):
        super().__init__(book.name, 620)
        self.owner = owner
        self.book = book
        self.search(self.refresh)
        actions = Gtk.Box(spacing=8, homogeneous=True)
        actions.append(button(_("Rename"), lambda: owner.name_book(self)))
        actions.append(button(_("Export"), self.export))
        actions.append(button(_("Delete"), lambda: self.delete(), "destructive-action"))
        self.body.append(actions)
        self.entries = self.group(_("Entries"))
        self.entries.set_header_suffix(button(_("New entry"), self.edit, "suggested-action"))
        self.rows = []
        self.refresh()

    def refresh(self):
        self.set_title(self.book.name)
        for row in self.rows:
            self.entries.remove(row)
        self.rows.clear()
        for entry in self.book.entries:
            if not _matches(entry, self.query.get_text().casefold()):
                continue
            row = entry_row(entry)
            row.set_activatable(True)
            row.connect("activated", lambda _, e=entry: self.edit(e))
            if self.owner.tab and entry.enabled:
                share = button(_("Share with chat"), lambda e=entry: self.share(e))
                share.set_tooltip_text(_("Include once in your next turn"))
                row.add_suffix(share)
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            self.rows.append(row)
        if not self.rows:
            self.rows.append(Adw.ActionRow(title=_("No matches") if self.query.get_text() else _("No entries yet")))
        for row in self.rows:
            self.entries.add(row)

    def share(self, entry):
        tab = self.owner.tab
        if tab.chat_id != self.owner.chat_id:
            self.notice(_("Chat changed. Reopen Lorebooks."))
            return
        key = (self.book.id, entry.id)
        if key not in tab.shared_lore:
            tab.shared_lore.append(key)
        self.notice(_("Shared for the next turn in {0}").format(tab.chat_name))

    def delete(self, entry=None, sheet=None):
        def remove():
            try:
                if entry:
                    updated = replace(self.book, entries=tuple(e for e in self.book.entries if e != entry))
                    self.book = self.owner.library.save(updated)
                    sheet.close()
                    self.refresh()
                else:
                    self.owner.library.save(self.book, delete=True)
                    self.owner.enable(self.book.id, False)
                    self.close()
                self.owner.refresh()
            except (ValueError, OSError) as exc:
                (sheet or self).notice(exc)

        (sheet or self).confirm(_("Delete entry?") if entry else _("Delete book?"),
                                entry.title if entry else self.book.name, _("Delete"), remove, True)

    def edit(self, entry=None):
        sheet = Sheet(_("Edit entry") if entry else _("New entry"), 680)
        title = Adw.EntryRow(title=_("Title"), text=entry.title if entry else "")
        group = sheet.group()
        group.add(title)
        content = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=10, bottom_margin=10,
                               left_margin=12, right_margin=12)
        content.get_buffer().set_text(entry.content if entry else "")
        scroll = Gtk.ScrolledWindow(child=content, min_content_height=115, css_classes=["card"])
        sheet.group(_("Content")).add(scroll)
        keywords = Adw.EntryRow(title=_("Keywords or phrases (comma separated)"),
                                text=", ".join(entry.keywords) if entry else "")
        options = sheet.group(_("Activation"))
        options.add(keywords)
        flags = {}
        for key, label, default in (("enabled", _("Enabled"), True), ("pinned", _("Pinned"), False),
                                    ("case_sensitive", _("Case sensitive"), False),
                                    ("whole_words", _("Whole words"), True)):
            flags[key] = Adw.SwitchRow(title=label, active=getattr(entry, key, default))
            options.add(flags[key])
        priority = Adw.SpinRow.new_with_range(-2147483648, 2147483647, 1)
        priority.set_title(_("Priority"))
        priority.set_value(entry.priority if entry else 100)
        options.add(priority)

        def save():
            buf = content.get_buffer()
            try:
                text = keywords.get_text()
                keys = [k.strip() for k in text.split(",") if k.strip()]
                if entry and text == ", ".join(entry.keywords):
                    keys = entry.keywords
                changes = dict(title=title.get_text().strip(), content=buf.get_text(*buf.get_bounds(), True),
                               keywords=keys, priority=int(priority.get_value()),
                               **{k: row.get_active() for k, row in flags.items()})
                updated = replace(entry, **changes) if entry else Entry(**changes)
                self.book = self.owner.library.save(self.book.with_entry(updated))
            except (ValueError, OSError) as exc:
                sheet.notice(exc)
                return
            sheet.close()
            self.refresh()
            self.owner.refresh()

        sheet.header.pack_end(button(_("Save"), save, "suggested-action"))
        if entry:
            sheet.body.append(button(_("Delete entry"), lambda: self.delete(entry, sheet), "destructive-action"))
        sheet.present(self)

    def export(self):
        sheet = Sheet(_("Export lorebook"), 320)
        book = self.book

        def choose(world):
            def saved(dialog, result):
                try:
                    file = dialog.save_finish(result)
                    file.replace_contents(export_book(book, world).encode("utf-8"), None, False,
                                          Gio.FileCreateFlags.NONE, None)
                    sheet.close()
                except GLib.Error as exc:
                    if not exc.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                        sheet.notice(exc)

            dialog = Gtk.FileDialog(initial_name="world-info.json" if world else "lorebook.json")
            dialog.save(sheet.get_root(), None, saved)

        sheet.body.append(button(_("Newelle JSON"), lambda: choose(False), "suggested-action"))
        sheet.body.append(Gtk.Label(label=WORLD_WARNING + " " + _("World Info also loses Newelle IDs and revisions."),
                                    xalign=0, wrap=True))
        sheet.body.append(button(_("SillyTavern World Info JSON"), lambda: choose(True)))
        sheet.present(self)


class ChatLorebooks(Sheet):
    def __init__(self, tab):
        super().__init__(_("Lorebooks"), 420)
        self.tab = tab
        self.chat_id = tab.chat_id
        self.record = tab.controller.chats[self.chat_id]
        workspace = tab.controller.workspaces.get(self.record.get("workspace_id"), tab.controller.active_workspace)
        self.defaults = tab.controller.workspace_profile_snapshot(workspace).get_strv("lorebooks")
        self.group_rows = self.group(_("Active in this chat"))
        self.switches = {}
        for book in sorted(tab.controller.lorebooks.books(), key=lambda b: b.name.casefold()):
            row = Adw.SwitchRow(title=book.name, use_markup=False)
            self.switches[book.id] = row
            self.group_rows.add(row)
        if not self.switches:
            self.group_rows.add(Adw.ActionRow(title=_("Create books in Settings → Knowledge")))
        self.body.append(button(_("Reset to profile"), self.reset))
        self.refresh()
        for row in self.switches.values():
            row.connect("notify::active", self.changed)

    def refresh(self):
        self.updating = True
        ids = active_ids(self.record, self.defaults)
        self.group_rows.set_description(_("Custom selection") if "lorebooks" in self.record else _("Using profile defaults"))
        for key, row in self.switches.items():
            row.set_active(key in ids)
        self.updating = False

    def changed(self, *_):
        if not self.updating:
            self.record["lorebooks"] = [key for key, row in self.switches.items() if row.get_active()]
            self.tab.save_chat()
            self.refresh()

    def reset(self):
        self.record.pop("lorebooks", None)
        self.tab.save_chat()
        self.refresh()
