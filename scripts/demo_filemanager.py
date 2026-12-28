import os

from kivy.core.window import Window
from kivymd.app import MDApp
from kivymd.uix.boxlayout import MDBoxLayout
from kivymd.uix.button import MDRaisedButton
from kivymd.uix.filemanager import MDFileManager
from kivymd.uix.label import MDLabel
from kivymd.uix.screen import MDScreen


class DemoFileManagerApp(MDApp):
    def build(self):
        self.theme_cls.theme_style = "Dark"
        self.theme_cls.primary_palette = "Blue"
        Window.size = (420, 720)

        self.label = MDLabel(
            text="No folder selected yet",
            halign="center",
            theme_text_color="Secondary",
        )
        btn = MDRaisedButton(
            text="Open MDFileManager",
            pos_hint={"center_x": 0.5},
            on_release=lambda *_: self.open_manager(),
        )
        box = MDBoxLayout(orientation="vertical", padding="24dp", spacing="16dp")
        box.add_widget(self.label)
        box.add_widget(btn)

        screen = MDScreen()
        screen.add_widget(box)

        self.file_manager = MDFileManager(
            exit_manager=self.exit_manager,
            select_path=self.select_path,
            selector="folder",
        )
        return screen

    def open_manager(self):
        self.file_manager.show(os.path.expanduser("~"))

    def select_path(self, path: str):
        self.exit_manager()
        self.label.text = f"Selected:\n{path}"

    def exit_manager(self, *_args):
        self.file_manager.close()


if __name__ == "__main__":
    DemoFileManagerApp().run()
