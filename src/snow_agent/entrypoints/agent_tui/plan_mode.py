"""Plan mode in the chat: the shift+tab switch and the cards of its two tools.

The mode itself belongs to the tool set (``core.agent_plan``); this module is
its host. :class:`PlanModeHost` binds the chat as the host answering
``AskUserQuestion`` and ``SubmitPlan``, opens the matching card when the model
calls one and hands the user's choice back to the parked tool.
:class:`QuestionScreen` walks through one to four questions (options, several
at once, or the user's own text); :class:`PlanScreen` asks what to do with a
finished plan. Both use the inline card frame of the other popups.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Static

from ...core.agent_plan import (
    AUTO,
    PLAN,
    PLAN_TOOL,
    QUESTION_TOOL,
    InteractionChannel,
    InteractionRequest,
)
from ...core.errors import SnowError
from .inline_card import InlineCardScreen, PickerList, PickerOption

#: Rows of a question that are not one of the model's options.
OTHER = "other"
DONE = "done"

_LIST_HINT = "↑/↓ move · enter select · esc cancel"
_LIST_HINTS = "↑/↓ move · enter select · ←/→ question · esc cancel"
_FIELD_HINT = "enter confirm answer · esc back to the options"

_MODE_NOTES = {
    PLAN: "Plan mode · read-only research and questions; shift+tab returns to Auto",
    AUTO: "Auto mode · the full tool set",
}


class _ChoiceCard(InlineCardScreen):
    """Choices under a title, the highlighted one's description below the list
    and a one-line field that takes the keys while it is open."""

    CSS = (
        InlineCardScreen.CSS
        + """
    #choice-question {
        width: 1fr;
        height: auto;
        margin: 1 0 0 0;
    }
    #choice-detail {
        width: 1fr;
        height: auto;
        margin: 1 0 0 0;
        color: $text-muted;
    }
    #choice-field {
        display: none;
    }
    #choice-hint {
        margin: 0 0 1 0;
    }
    """
    )

    def __init__(self, title: str, cancel_exit_window: Callable[[], None]) -> None:
        super().__init__(cancel_exit_window)
        self._title = title

    def compose(self) -> ComposeResult:
        self._title_widget = Static(self._title, classes="card-title", markup=False)
        self._counter = Static("", classes="card-count", markup=False)
        self._options = PickerList(id="choice-options", counter=self._counter, noun="options")
        self._detail = Static("", id="choice-detail", markup=False)
        # Prefilled text keeps its caret at the end (the suggested plan path is
        # adopted or edited); select-on-focus would make typing replace it.
        self._field = Input(id="choice-field", classes="card-field", select_on_focus=False)
        self._hint = Static("", id="choice-hint", classes="card-hint", markup=False)
        with Vertical(classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield self._title_widget
                yield self._counter
            yield from self._body()
            yield self._options
            yield self._detail
            yield self._field
            yield self._hint
            yield Static("", id="modal-exit-hint", markup=False)

    def on_mount(self) -> None:
        self.watch(self._options, "highlighted", self._show_detail)
        self._refresh_rows()
        self._options.focus()

    def on_key(self, event: events.Key) -> None:
        if event.key == "ctrl+c":
            return  # the app's binding stops the turn
        self._cancel_exit_window()
        if self._field.has_focus:
            handled = event.key == "escape" and self._close_field()
        else:
            handled = self._list_key(event.key)
        if handled:
            event.stop()
            event.prevent_default()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input is self._field:
            self._submitted(event.value.strip())

    def _body(self) -> tuple[Any, ...]:
        return ()

    def _refresh_rows(self) -> None:
        raise NotImplementedError

    def _describe(self, option: Any) -> str:
        raise NotImplementedError

    def _list_key(self, key: str) -> bool:
        if key == "escape":
            self.dismiss(None)
            return True
        return False

    def _choose(self, option_id: str | None) -> None:
        raise NotImplementedError

    def _submitted(self, text: str) -> None:
        raise NotImplementedError

    def _show_detail(self, highlighted: int | None) -> None:
        if self._field.has_focus or highlighted is None:
            return
        self._detail.update(self._describe(self._options.get_option_at_index(highlighted)))

    def _open_field(self, value: str, *, placeholder: str, hint: str) -> None:
        self._field.value = value
        self._field.placeholder = placeholder
        self._field.display = True
        self._detail.update("")
        self._hint.update(hint)
        self._field.focus()
        self._field.action_end()

    def _close_field(self) -> bool:
        self._field.display = False
        self._field.value = ""
        self._options.focus()
        self._refresh_rows()
        return True


class QuestionScreen(_ChoiceCard):
    """AskUserQuestion: the questions one after another in one card.

    ``enter`` picks an option (several when the question allows it, then its
    last row submits) and moves on; ``Other…`` opens a field for the user's own
    text. ``←`` / ``→`` step between questions. ``esc`` dismisses the card,
    which the model gets back as a question without an answer.
    """

    def __init__(
        self, questions: Iterable[dict[str, Any]], cancel_exit_window: Callable[[], None]
    ) -> None:
        super().__init__("", cancel_exit_window)
        self._questions = [dict(question) for question in questions]
        self._index = 0
        self._shown = -1  # the question the list was last built for
        self._picked: list[list[str]] = [[] for _ in self._questions]
        self._typed = [""] * len(self._questions)
        self._question = Static("", id="choice-question", markup=False)

    def _body(self) -> tuple[Any, ...]:
        return (self._question,)

    def _refresh_rows(self) -> None:
        question = self._questions[self._index]
        multi = bool(question.get("multiSelect"))
        picked = self._picked[self._index]
        rows = [
            PickerOption(
                f"{'[x]' if option['label'] in picked else '[ ]'} {option['label']}"
                if multi
                else option["label"],
                id=str(number),
            )
            for number, option in enumerate(question["options"])
        ]
        typed = self._typed[self._index]
        rows.append(PickerOption(f"Other: {typed}" if typed else "Other…", id=OTHER))
        if multi:
            chosen = len(picked) + (1 if typed else 0)
            step = "Submit" if self._index + 1 == len(self._questions) else "Next"
            rows.append(PickerOption(f"{step} · {chosen} selected", id=DONE))
        self._title_widget.update(self._title_text(question))
        self._question.update(str(question["question"]))
        # The highlight survives a redraw of the same question; another
        # question starts again at its first option.
        same = self._shown == self._index
        self._shown = self._index
        self._options.set_rows(rows, selected=self._options.highlighted if same else None)
        if not self._field.has_focus:
            self._hint.update(_LIST_HINTS if len(self._questions) > 1 else _LIST_HINT)

    def _title_text(self, question: dict[str, Any]) -> str:
        if len(self._questions) == 1:
            return str(question["header"])
        return f"Question {self._index + 1} of {len(self._questions)} · {question['header']}"

    def _describe(self, option: Any) -> str:
        if option.id == OTHER:
            return "Type your own answer instead of picking an option."
        if option.id == DONE:
            return "Close this question with the choices marked above."
        return str(self._questions[self._index]["options"][int(option.id)]["description"])

    def _list_key(self, key: str) -> bool:
        if key in ("left", "right") and len(self._questions) > 1:
            step = -1 if key == "left" else 1
            self._index = max(0, min(len(self._questions) - 1, self._index + step))
            self._refresh_rows()
            return True
        if key == "escape":
            self.dismiss(None)
            return True
        return False

    def _choose(self, option_id: str | None) -> None:
        if option_id == OTHER:
            self._open_field(self._typed[self._index], placeholder="Your answer", hint=_FIELD_HINT)
            return
        if option_id == DONE:
            self._advance()
            return
        question = self._questions[self._index]
        label = str(question["options"][int(option_id)]["label"])
        if question.get("multiSelect"):
            picked = self._picked[self._index]
            self._picked[self._index] = (
                [item for item in picked if item != label] if label in picked else [*picked, label]
            )
            self._refresh_rows()
            return
        self._picked[self._index] = [label]
        self._typed[self._index] = ""
        self._advance()

    def _submitted(self, text: str) -> None:
        if not text:
            self._detail.update("Type an answer, or press esc to go back to the options.")
            return
        self._typed[self._index] = text
        if self._questions[self._index].get("multiSelect"):
            self._close_field()
        else:
            self._picked[self._index] = []
            self._close_field()
            self._advance()

    def _advance(self) -> None:
        if self._index + 1 < len(self._questions):
            self._index += 1
            self._refresh_rows()
            return
        self.dismiss(
            {
                "answers": [
                    {
                        "header": question["header"],
                        "question": question["question"],
                        "answer": [
                            *self._picked[index],
                            *([self._typed[index]] if self._typed[index] else []),
                        ],
                    }
                    for index, question in enumerate(self._questions)
                ]
            }
        )

    def on_option_list_option_selected(self, event: PickerList.OptionSelected) -> None:
        self._choose(event.option.id)


class PlanScreen(_ChoiceCard):
    """SubmitPlan: what to do with the plan the model just submitted.

    Approving switches the chat to Auto mode, either to implement the plan at
    once or only to write it to the file whose path this card asks for. The
    third choice stays in Plan mode with the user's feedback; ``esc`` is the
    same without a comment.
    """

    EXECUTE, SAVE, REVISE = "execute", "save", "revise"
    CHOICES = (
        (
            EXECUTE,
            "Approve · implement in Auto mode",
            "Switch to Auto mode and implement the plan now, with the full tool set.",
        ),
        (
            SAVE,
            "Approve · save to a file in Auto mode",
            "Switch to Auto mode only to write the plan to a file; no code changes.",
        ),
        (REVISE, "Keep planning · send feedback", "Stay in Plan mode and say what should change."),
    )

    def __init__(self, suggested_path: str, cancel_exit_window: Callable[[], None]) -> None:
        super().__init__("Plan submitted", cancel_exit_window)
        self._suggested_path = suggested_path
        self._decision = self.REVISE

    def _refresh_rows(self) -> None:
        self._options.set_rows(PickerOption(label, id=name) for name, label, _ in self.CHOICES)
        if not self._field.has_focus:
            self._hint.update("↑/↓ move · enter confirm · esc keep planning")

    def _describe(self, option: Any) -> str:
        return next((text for name, _, text in self.CHOICES if name == option.id), "")

    def _choose(self, option_id: str | None) -> None:
        if option_id == self.SAVE:
            self._decision = self.SAVE
            self._open_field(
                self._suggested_path,
                placeholder="File to write the plan to",
                hint="enter save the plan · esc back",
            )
        elif option_id == self.REVISE:
            self._decision = self.REVISE
            self._open_field("", placeholder="What should change?", hint="enter send · esc back")
        else:
            self.dismiss({"decision": self.EXECUTE})

    def _submitted(self, text: str) -> None:
        if self._decision == self.SAVE:
            if not text:
                self._detail.update("Enter a file path, or press esc to go back.")
                return
            self.dismiss({"decision": self.SAVE, "path": text})
            return
        self.dismiss({"decision": self.REVISE, "feedback": text})

    def on_option_list_option_selected(self, event: PickerList.OptionSelected) -> None:
        self._choose(event.option.id)


class PlanModeHost:
    """The chat's side of Plan mode.

    :meth:`mount` binds the chat to the tool set's interaction channel: the
    model's ``AskUserQuestion`` / ``SubmitPlan`` call parks there until the
    card answers. :meth:`toggle` is the shift+tab switch between the modes.
    """

    def __init__(self, app: Any) -> None:
        self._app = app
        self._card: _ChoiceCard | None = None
        self._request: InteractionRequest | None = None

    @property
    def _channel(self) -> InteractionChannel | None:
        return getattr(self._app._tools, "interaction", None)

    def mount(self) -> None:
        channel = self._channel
        if channel is not None:
            channel.bind(self._notify)

    def unmount(self) -> None:
        channel = self._channel
        if channel is not None:
            channel.unbind(self._notify)

    def toggle(self) -> None:
        """shift+tab: Auto and Plan. A running turn keeps its mode, so the
        switch waits for the idle boundary."""
        app = self._app
        if app._chat.turn_running or app._chat.has_running_subagents:
            app._writer.post_line(
                "Finish or stop the turn (ctrl+c) before switching modes.", "note"
            )
            return
        target = AUTO if app._chat.mode == PLAN else PLAN
        try:
            app._chat.switch_mode(target)
        except SnowError as err:
            app._writer.post_line(
                f"Switch to {target} mode failed [{err.code}]: {err.message}", "error"
            )
            return
        app._session_changed()
        app._writer.post_line(_MODE_NOTES[target], "note")

    def card_open(self) -> bool:
        return self._card is not None

    def ctrl_c(self) -> bool:
        """ctrl+c with a card open stops its turn like any other running turn."""
        if not self.card_open():
            return False
        self._app._chat.request_stop()
        self._app._open_exit_window("Turn stopped · ctrl+c again to quit")
        return True

    def sync(self) -> None:
        """Close the card once its request is gone, i.e. the turn was stopped."""
        if self._card is None or self._app.screen is not self._card:
            return
        channel = self._channel
        pending = channel.pending if channel is not None else None
        request = self._request
        if pending is None or request is None or pending.id != request.id:
            self._card.dismiss(None)

    def before_card(self, name: str, arguments: dict[str, Any]) -> None:
        """An interactive tool is starting: the card covers the live region, so
        print what belongs to the scrollback first and settle the page."""
        if name == PLAN_TOOL:
            self._app._writer.show_plan(str(arguments.get("plan") or ""))
        self._app._turn_tail.flush()

    def _notify(self, request: InteractionRequest) -> None:
        """Tool-thread side of the channel: hand the request to the UI thread.
        Raising here parks nothing: the tool gets ``interaction_unavailable``."""
        app = self._app
        if app._closed or not app._running:
            raise RuntimeError("The chat is closing.")
        app.call_from_thread(self.open_request, request)

    def open_request(self, request: InteractionRequest) -> None:
        self._request = request
        cancel = self._app.cancel_exit_window
        if request.tool == QUESTION_TOOL:
            card: _ChoiceCard = QuestionScreen(request.questions, cancel)
        else:
            card = PlanScreen(request.suggested_path, cancel)
        self._card = card
        self._app.push_screen(card, self._answered)

    def _answered(self, result: dict[str, Any] | None) -> None:
        self._card = None
        self._app._input.focus()
        request, self._request = self._request, None
        channel = self._channel
        if request is None or channel is None:
            return
        answer, rows = self._resolve(request, result or {})
        channel.respond(request.id, answer)
        self._app._writer.post_exchange(rows)

    def _resolve(
        self, request: InteractionRequest, result: dict[str, Any]
    ) -> tuple[dict[str, Any], list[tuple[str, str]]]:
        """The tool's answer and the lines the transcript keeps for it."""
        if request.tool == QUESTION_TOOL:
            answers = result.get("answers") or []
            if not answers:
                return {"answers": []}, [("question dismissed (esc)", "note")]
            rows = []
            for item in answers:
                answer = " · ".join(item.get("answer") or ()) or "no answer"
                rows.append((f"{item['header']}: {item['question']}", "note"))
                rows.append((f"→ {answer}", "user"))
            return {"answers": answers}, rows
        decision = result.get("decision", "revise")
        if decision in ("execute", "save"):
            self._app._chat.switch_mode(AUTO, during_turn=True)
            path = result.get("path")
            summary = "plan approved · implementing in Auto mode"
            if decision == "save":
                summary = f"plan approved · saving to {path}"
            return result, [(summary, "user")]
        feedback = result.get("feedback")
        if not feedback:
            return {"decision": "revise"}, [("plan kept open (esc)", "note")]
        return result, [(f"plan kept open · feedback: {feedback}", "user")]


__all__ = ["PlanModeHost", "PlanScreen", "QuestionScreen"]
