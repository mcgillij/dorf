"""Small reusable Discord UI helpers: pagination and destructive confirmations."""

import inspect

import discord

from bot.utilities import split_message

MESSAGE_LIMIT = 2000


def _invoker_id(target):
    """Accept a user id, a user-like object, or a context-like object."""
    if target is None:
        return None
    if isinstance(target, int):
        return target
    user_id = getattr(target, "id", None)
    if isinstance(user_id, int):
        return user_id
    author = getattr(target, "author", None)
    author_id = getattr(author, "id", None)
    return author_id if isinstance(author_id, int) else None


def _payload_chunks(payload):
    """Return a list of message keyword-argument dicts, splitting long text."""
    if isinstance(payload, discord.Embed):
        return [{"embed": payload}]
    if isinstance(payload, dict):
        base = {
            key: value
            for key, value in payload.items()
            if key not in ("view", "content")
        }
        content = payload.get("content")
        if content is None:
            return [base or {"content": ""}]
        text = str(content)
        if len(text) <= MESSAGE_LIMIT:
            first = dict(base)
            first["content"] = text
            return [first]
        chunks = split_message(text, MESSAGE_LIMIT)
        result = []
        for index, chunk in enumerate(chunks):
            item = dict(base)
            if index > 0:
                item.pop("embed", None)
            item["content"] = chunk
            result.append(item)
        return result
    text = "" if payload is None else str(payload)
    chunks = split_message(text, MESSAGE_LIMIT) or [""]
    return [{"content": chunk} for chunk in chunks]


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


async def _send_payload(target, kwargs):
    """Send one chunk, keeping text positional for compatibility with tests."""
    kwargs = dict(kwargs)
    if "content" in kwargs and "embed" not in kwargs:
        content = kwargs.pop("content")
        try:
            return await target.send(content, **kwargs)
        except TypeError:
            # Minimal fake targets may accept content only as a keyword.
            return await target.send(content=content, **kwargs)
    return await target.send(**kwargs)


async def _edit_interaction(interaction, kwargs):
    await interaction.response.edit_message(**kwargs)


class PaginatedView(discord.ui.View):
    """Prev/Next pagination view with an invoker check and safe timeout.

    ``render_page`` is called with a zero-based page index and may be sync or
    async. It should return a string, a ``discord.Embed``, or a dict of
    message kwargs. Long strings are split into multiple messages with
    ``split_message`` and the first message owns the buttons.
    """

    def __init__(
        self,
        invoker=None,
        *,
        pages=None,
        render_page=None,
        total_pages=None,
        timeout=120,
        initial_page=0,
    ):
        super().__init__(timeout=timeout)
        if render_page is None:
            if pages is None:
                raise ValueError("pages or render_page is required")
            page_list = list(pages)
            if not page_list:
                page_list = [""]

            def render_page(index):
                return page_list[index]

            total_pages = len(page_list)
        if total_pages is None:
            raise ValueError("total_pages is required with render_page")
        self.invoker_id = _invoker_id(invoker)
        self.render_page = render_page
        self.total_pages = max(1, int(total_pages))
        self.page_index = max(0, min(int(initial_page), self.total_pages - 1))
        self.messages = []
        self.message = None
        self._target = None
        self._update_buttons()

    @property
    def page_number(self):
        return self.page_index + 1

    def _update_buttons(self):
        previous = getattr(self, "previous_button", None)
        indicator = getattr(self, "page_indicator", None)
        following = getattr(self, "next_button", None)
        if previous is not None:
            previous.disabled = self.page_index <= 0
        if following is not None:
            following.disabled = self.page_index >= self.total_pages - 1
        if indicator is not None:
            indicator.label = f"Page {self.page_number}/{self.total_pages}"

    async def interaction_check(self, interaction):
        if self.invoker_id is None:
            return True
        user_id = getattr(getattr(interaction, "user", None), "id", None)
        if user_id is not None and user_id != self.invoker_id:
            await interaction.response.send_message(
                "Only the person who requested this can change pages.",
                ephemeral=True,
            )
            return False
        return True

    async def _render(self, page_index):
        return await _maybe_await(self.render_page(page_index))

    async def send(self, target):
        """Send the current page (and attach the buttons to the first chunk)."""
        self._target = target
        payload = await self._render(self.page_index)
        chunks = _payload_chunks(payload)
        self._update_buttons()
        self.messages = []
        for index, chunk in enumerate(chunks):
            kwargs = dict(chunk)
            if index == 0:
                kwargs["view"] = self
            message = await _send_payload(target, kwargs)
            self.messages.append(message)
        self.message = self.messages[0] if self.messages else None
        return self.message

    async def _send_extra(self, chunk):
        target = self._target
        if target is None:
            return None
        return await _send_payload(target, chunk)

    async def _show_page(self, interaction, page_index):
        if page_index < 0 or page_index >= self.total_pages:
            return
        payload = await self._render(page_index)
        chunks = _payload_chunks(payload)
        self.page_index = page_index
        self._update_buttons()
        if not self.messages:
            first = dict(chunks[0])
            first["view"] = self
            await _edit_interaction(interaction, first)
            if len(chunks) > 1:
                self.messages = [None]
                for chunk in chunks[1:]:
                    self.messages.append(await self._send_extra(chunk))
            return

        # Edit the first (button-bearing) message through the interaction.
        first = dict(chunks[0])
        first["view"] = self
        await _edit_interaction(interaction, first)

        # Keep any extra chunks in sync with the new page.
        for index, chunk in enumerate(chunks[1:], start=1):
            if index < len(self.messages):
                message = self.messages[index]
                edit = getattr(message, "edit", None)
                if callable(edit):
                    try:
                        await edit(**chunk)
                    except Exception:
                        pass
            else:
                self.messages.append(await self._send_extra(chunk))

        # Remove chunks from the previous page that are no longer needed.
        while len(self.messages) > len(chunks):
            extra = self.messages.pop()
            delete = getattr(extra, "delete", None)
            if callable(delete):
                try:
                    await delete()
                except Exception:
                    pass

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            edit = getattr(self.message, "edit", None)
            if callable(edit):
                try:
                    await edit(view=self)
                except Exception:
                    pass
        self.stop()

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction, button):
        await self._show_page(interaction, self.page_index - 1)

    @discord.ui.button(
        label="Page 1/1",
        style=discord.ButtonStyle.secondary,
        disabled=True,
    )
    async def page_indicator(self, interaction, button):
        return None

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction, button):
        await self._show_page(interaction, self.page_index + 1)


class ConfirmView(discord.ui.View):
    """Two-button destructive-action confirmation, restricted to one invoker."""

    def __init__(
        self,
        invoker=None,
        *,
        on_confirm,
        on_cancel=None,
        cancel_message="Cancelled.",
        confirm_message="Confirmed.",
        timeout=60,
    ):
        super().__init__(timeout=timeout)
        self.invoker_id = _invoker_id(invoker)
        self._on_confirm = on_confirm
        self._on_cancel = on_cancel
        self.cancel_message = cancel_message
        self.confirm_message = confirm_message
        self.message = None
        self.value = None

    async def interaction_check(self, interaction):
        if self.invoker_id is None:
            return True
        user_id = getattr(getattr(interaction, "user", None), "id", None)
        if user_id is not None and user_id != self.invoker_id:
            await interaction.response.send_message(
                "Only the person who requested this can confirm.",
                ephemeral=True,
            )
            return False
        return True

    def _disable_buttons(self):
        for child in self.children:
            child.disabled = True

    @staticmethod
    def _result_kwargs(result, default_message):
        if isinstance(result, dict):
            return dict(result)
        if isinstance(result, str):
            return {"content": result}
        return {"content": default_message}

    async def on_timeout(self):
        self._disable_buttons()
        if self.message is not None:
            edit = getattr(self.message, "edit", None)
            if callable(edit):
                try:
                    await edit(view=self)
                except Exception:
                    pass
        self.stop()

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        self.value = True
        try:
            result = await _maybe_await(self._on_confirm(interaction))
        except Exception:
            self._disable_buttons()
            raise
        kwargs = self._result_kwargs(result, self.confirm_message)
        self._disable_buttons()
        kwargs["view"] = self
        await _edit_interaction(interaction, kwargs)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        self.value = False
        if self._on_cancel is not None:
            result = await _maybe_await(self._on_cancel(interaction))
            kwargs = self._result_kwargs(result, self.cancel_message)
        else:
            kwargs = {"content": self.cancel_message}
        kwargs.setdefault("view", self)
        self._disable_buttons()
        await _edit_interaction(interaction, kwargs)
        self.stop()


async def send_confirmation(target, prompt, view):
    """Send a confirmation prompt and remember the message for timeout edits."""
    message = await target.send(prompt, view=view)
    view.message = message
    return message
