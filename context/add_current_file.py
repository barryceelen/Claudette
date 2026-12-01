import sublime
import sublime_plugin

from ..utils import claudette_chat_status_message


class ClaudetteContextAddCurrentFileCommand(sublime_plugin.WindowCommand):
    def run(self):
        view = self.window.active_view()
        if not view:
            return

        file_path = view.file_name()
        if not file_path:
            sublime.status_message("Cannot add unsaved file to context")
            return

        self.window.run_command(
            "claudette_context_add_files", {"paths": [file_path]}
        )

    def get_chat_view(self):
        for view in self.window.views():
            if view.settings().get(
                "claudette_is_chat_view", False
            ) and view.settings().get("claudette_is_current_chat", False):
                return view
        return None

    def is_visible(self):
        """Controls whether the command appears at all"""
        view = self.window.active_view()
        if not view:
            return False

        if view.settings().get("claudette_is_chat_view", False):
            return False

        if not view.file_name():
            return False

        # Hide if file is already in context
        chat_view = self.get_chat_view()
        if chat_view:
            context_files = chat_view.settings().get(
                "claudette_context_files", {}
            )
            file_path = view.file_name()
            for file_info in context_files.values():
                if file_info["absolute_path"] == file_path:
                    return False  # File is already in context

        return True

    def is_enabled(self):
        """Controls whether the command is greyed out"""
        return self.is_visible()


class ClaudetteContextRemoveCurrentFileCommand(sublime_plugin.WindowCommand):
    def run(self):
        view = self.window.active_view()
        if not view:
            return

        file_path = view.file_name()
        if not file_path:
            return

        # Get the current chat view
        chat_view = self.get_chat_view()
        if not chat_view:
            return

        # Get current context files
        context_files = chat_view.settings().get("claudette_context_files", {})
        if not context_files:
            return

        # Find and remove the file if it exists in context. Capture the
        # *matched* relative path explicitly — using the loop variable
        # after the loop ended would surface whichever key happened to be
        # last in iteration order, not the file we actually removed.
        removed_path = None
        updated_files = {}
        for relative_path, file_info in context_files.items():
            if file_info["absolute_path"] != file_path:
                updated_files[relative_path] = file_info
            else:
                removed_path = relative_path

        if removed_path is not None:
            chat_view.settings().set("claudette_context_files", updated_files)
            claudette_chat_status_message(
                self.window,
                f"Removed {removed_path} from chat context",
                "✅",
            )
            sublime.status_message("Removed file from chat context")
        else:
            sublime.status_message("File not found in chat context")

    def get_chat_view(self):
        for view in self.window.views():
            if view.settings().get(
                "claudette_is_chat_view", False
            ) and view.settings().get("claudette_is_current_chat", False):
                return view
        return None

    def is_visible(self):
        """Controls whether the command appears at all"""
        view = self.window.active_view()
        if not view:
            return False

        if view.settings().get("claudette_is_chat_view", False):
            return False

        if not view.file_name():
            return False

        # Only show if file IS in context
        chat_view = self.get_chat_view()
        if not chat_view:
            return False

        context_files = chat_view.settings().get("claudette_context_files", {})
        file_path = view.file_name()
        for file_info in context_files.values():
            if file_info["absolute_path"] == file_path:
                return True

        return False

    def is_enabled(self):
        """Controls whether the command is greyed out"""
        return self.is_visible()
