import random
import threading

import sublime
import sublime_plugin

from ..api.api import ClaudetteClaudeAPI
from ..api.handler import ClaudetteStreamingResponseHandler
from ..api.session_stats import format_cost
from ..constants import PLUGIN_NAME, SETTINGS_FILE, TOOL_STATUS_MESSAGES
from ..utils import (
    claudette_chat_status_message,
    claudette_get_api_key_value,
)
from .chat_view import ClaudetteChatView


def _error_feedback_text(error_message):
    """Return error text for chat feedback, without the [Error] label."""
    text = (error_message or "").strip()
    label = "[Error]"
    if text.startswith(label):
        text = text[len(label) :].strip()
    return text


class ClaudetteAskQuestionCommand(sublime_plugin.WindowCommand):
    """WindowCommand so Tools menu works without a focused editor view."""

    def load_settings(self):
        if not getattr(self, "settings", None):
            self.settings = sublime.load_settings(SETTINGS_FILE)

    def get_window(self):
        return self.window or sublime.active_window()

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def create_chat_panel(self, force_new=False):
        """
        Creates a chat panel, optionally forcing a new view creation.

        Args:
            force_new (bool): If True, always create a new view instead of
                reusing an existing one.

        Returns:
            sublime.View: The created or existing view
        """
        window = self.get_window()
        if not window:
            print(f"{PLUGIN_NAME} Error: No active window found")
            sublime.error_message(
                f"{PLUGIN_NAME} Error: No active window found"
            )
            return None

        try:
            chat_view = ClaudetteChatView.get_instance(
                window, self.settings
            )
            if force_new:
                return chat_view.create_new_chat_view()
            return chat_view.create_or_get_view()

        except Exception as e:
            print(f"{PLUGIN_NAME} Error: {str(e)}")
            sublime.error_message(
                f"{PLUGIN_NAME} Error: Could not create or get chat panel"
            )
            return None

    def get_chat_view(self):
        """Return the ClaudetteChatView for the active window, if any."""
        window = self.get_window()
        if not window:
            return None
        return ClaudetteChatView.get_instance(window, self.settings)

    def handle_input(self, code, question, chat_view=None):
        if not question or question.strip() == "":
            return None

        if chat_view is None:
            if not self.create_chat_panel():
                return
            chat_view = self.get_chat_view()
        if chat_view is None:
            return

        api_key = claudette_get_api_key_value()

        if not api_key:
            window = self.get_window()
            claudette_chat_status_message(
                window,
                (
                    "Please add your Claude API key via the "
                    "`Settings > Package Settings > Claudette` menu."
                ),
                "⚠️",
            )
            claudette_chat_status_message(
                window,
                (
                    "Claudette allows you to define a single key, or you can "
                    "add multiple keys each with their own name. For example, "
                    'you can define a "Work" and "Personal" key. If you have '
                    "multiple API keys defined the "
                    "`Claudette: Switch API Key` command allows you switch "
                    "between them."
                ),
                "",
            )
            return

        self.send_to_claude(code, question.strip(), chat_view)

    def run(self, code=None, question=None, initial_text="", character=""):
        """Open the ask panel, or send code and question when both are given.

        ``character`` is supplied by the ``<character>`` key binding when the
        chat view is focused. It seeds the panel the same way ``initial_text``
        does.
        """
        try:
            self.load_settings()
            if not initial_text and character:
                initial_text = character

            window = self.get_window()
            if not window:
                print(f"{PLUGIN_NAME} Error: No active window found")
                sublime.error_message(
                    f"{PLUGIN_NAME} Error: No active window found"
                )
                return

            if code is not None and question is not None:
                if not self.create_chat_panel():
                    return
                chat_view = self.get_chat_view()
                if chat_view is None:
                    return
                self.send_to_claude(code, question, chat_view)
                return

            active = window.active_view()
            sel = active.sel() if active else None
            selected_text = (
                active.substr(sel[0])
                if active and sel is not None and len(sel) > 0
                else ""
            )

            view = window.show_input_panel(
                "Ask Claude:",
                initial_text or "",
                lambda q: self.handle_input(selected_text, q),
                None,
                None,
            )

            if not view:
                print(f"{PLUGIN_NAME} Error: Could not create input panel")
                sublime.error_message(
                    f"{PLUGIN_NAME} Error: Could not create input panel"
                )
                return

            # The panel selects the seeded text. Move the caret to the end
            # on the next tick so the following keystroke appends.
            if initial_text:
                panel = view

                def place_caret():
                    panel.sel().clear()
                    panel.sel().add(sublime.Region(panel.size()))

                sublime.set_timeout(place_caret, 0)

        except Exception as e:
            print(f"{PLUGIN_NAME} Error in run command: {str(e)}")
            sublime.error_message(
                f"{PLUGIN_NAME} Error: Could not process request"
            )

    def send_to_claude(self, code, question, chat_view):
        try:
            if not chat_view:
                return

            message = "\n\n---\n\n" if chat_view.get_size() > 0 else ""

            message += f"# Question\n\n{question}\n\n"

            if code.strip():
                message += f"**Selected Code**\n\n```\n{code}\n```\n\n"

            user_message = question
            if code.strip():
                user_message = f"{question}\n\nCode:\n{code}"

            conversation = chat_view.handle_question(user_message)

            # Capture position before appending
            question_start = chat_view.view.size()

            # Save current selection before appending
            view = chat_view.view
            saved_selection = [(r.a, r.b) for r in view.sel()]

            chat_view.append_text(message)

            # Add response heading before streaming begins
            chat_view.append_text("# Claude's Response\n\n")

            if chat_view.get_size() > 0:
                chat_view.focus()

            def smooth_scroll_to_question():
                target_pos = view.text_to_layout(question_start)
                current_pos = view.viewport_position()
                distance_y = target_pos[1] - current_pos[1]
                steps = 20
                step_delay = 15  # ms between steps

                def scroll_step(step):
                    if step >= steps:
                        # Final position to ensure accuracy
                        view.set_viewport_position(target_pos, animate=False)
                        # Restore selection/cursor position
                        view.sel().clear()
                        if saved_selection:
                            for a, b in saved_selection:
                                view.sel().add(sublime.Region(a, b))
                        else:
                            view.sel().add(
                                sublime.Region(question_start, question_start)
                            )
                        return

                    # Ease-out animation (starts fast, slows down)
                    progress = step / steps
                    eased = 1 - (1 - progress) ** 3  # Cubic ease-out

                    new_y = current_pos[1] + (distance_y * eased)
                    view.set_viewport_position(
                        (current_pos[0], new_y), animate=False
                    )

                    sublime.set_timeout(
                        lambda: scroll_step(step + 1), step_delay
                    )

                scroll_step(0)

            sublime.set_timeout(smooth_scroll_to_question, 50)

            api = ClaudetteClaudeAPI()
            use_agent_tool_loop = (
                api.settings.get("text_editor_tool", False)
                or api.settings.get("bash_tool", False)
            )

            message_start = chat_view.view.size()

            # Create cancellation token for this request, keyed to this view
            request_view_id = chat_view.view.id()
            cancellation_token = chat_view.start_request(request_view_id)

            def on_complete(usage_info=None, failed=False, error_message=None):
                # Clear the active request token for this view
                chat_view.clear_request(request_view_id)
                # Clear in-chat tool status so it is not in saved response
                chat_view.clear_tool_status()
                if failed:
                    # Keep the error out of history. Status feedback is
                    # appended after this, so it is not stored as a reply.
                    chat_view.discard_pending_user_turn()
                    chat_view.on_streaming_complete()
                    feedback = _error_feedback_text(error_message)
                    if feedback:
                        claudette_chat_status_message(
                            self.get_window(), feedback, "⚠️"
                        )
                    return
                # Add response to conversation history after streaming ends
                response_end = chat_view.view.size()
                response_region = sublime.Region(message_start, response_end)
                response_text = chat_view.view.substr(response_region)
                chat_view.handle_response(response_text)
                chat_view.on_streaming_complete()
                # Display cost info in the chat view
                if usage_info and self.settings.get("chat", {}).get(
                    "show_cost", True
                ):
                    input_tokens = usage_info.get("input_tokens", 0)
                    output_tokens = usage_info.get("output_tokens", 0)
                    cost = usage_info.get("cost", 0.0)
                    session_cost = usage_info.get("session_cost", 0.0)
                    web_search_requests = usage_info.get(
                        "web_search_requests", 0
                    )
                    session_web_search = usage_info.get(
                        "session_web_search_requests", web_search_requests
                    )
                    web_search_part = ""
                    if web_search_requests > 0:
                        web_search_part = (
                            " Web searches: {0} / {1}."
                        ).format(web_search_requests, session_web_search)
                    cost_msg = (
                        "Tokens: {0:,} in, {1:,} out.{2} "
                        "Cost: {3} / {4}\n"
                    ).format(
                        input_tokens,
                        output_tokens,
                        web_search_part,
                        format_cost(cost),
                        format_cost(session_cost),
                    )
                    claudette_chat_status_message(
                        self.get_window(), cost_msg, "⚡️"
                    )

            def on_model_selected(model):
                # Runs on the UI thread before streaming starts.
                nonlocal message_start
                window = self.get_window()
                end_pos = claudette_chat_status_message(
                    window,
                    f"No model was set. Using {model} "
                    "(saved to settings).",
                    "ℹ️",
                )
                if end_pos >= 0:
                    chat_view.add_select_model_button(end_pos)
                # Keep this notice out of the stored assistant response.
                message_start = chat_view.view.size()

            chat_view.set_tool_status(random.choice(TOOL_STATUS_MESSAGES))

            handler = ClaudetteStreamingResponseHandler(
                view=chat_view.view,
                on_complete=on_complete,
                chat_view=chat_view,
            )
            if use_agent_tool_loop:
                target = api.run_with_text_editor_loop
                args = (
                    handler.append_chunk,
                    conversation,
                    chat_view,
                    cancellation_token,
                    on_model_selected,
                )
            else:
                target = api.stream_response
                args = (
                    handler.append_chunk,
                    conversation,
                    chat_view.view,
                    cancellation_token,
                    on_model_selected,
                )

            thread = threading.Thread(target=target, args=args)
            thread.start()

        except Exception as e:
            print(f"{PLUGIN_NAME} Error sending to Claude: {str(e)}")
            sublime.error_message(
                f"{PLUGIN_NAME} Error: Could not send message"
            )


class ClaudetteAskNewQuestionCommand(sublime_plugin.WindowCommand):
    def run(self):
        try:
            window = self.window or sublime.active_window()
            if not window:
                print(f"{PLUGIN_NAME} Error: No active window found")
                sublime.error_message(
                    f"{PLUGIN_NAME} Error: No active window found"
                )
                return

            ask_command = ClaudetteAskQuestionCommand(window)
            ask_command.load_settings()

            if not ask_command.create_chat_panel(force_new=True):
                return
            chat_view = ask_command.get_chat_view()
            if chat_view is None:
                return

            def input_done(q):
                active = window.active_view()
                sel = active.sel() if active else None
                code = (
                    active.substr(sel[0])
                    if active and sel is not None and len(sel) > 0
                    else ""
                )
                ask_command.handle_input(code, q, chat_view)

            view = window.show_input_panel(
                "Ask Claude (New Chat):",
                "",
                input_done,
                None,
                None,
            )

            if not view:
                print(f"{PLUGIN_NAME} Error: Could not create input panel")
                sublime.error_message(
                    f"{PLUGIN_NAME} Error: Could not create input panel"
                )
                return

        except Exception as e:
            print(f"{PLUGIN_NAME} Error in run command: {str(e)}")
            sublime.error_message(
                f"{PLUGIN_NAME} Error: Could not process request"
            )
