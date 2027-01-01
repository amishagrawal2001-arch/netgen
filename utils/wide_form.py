"""A form whose fields take the width of the window on every system."""
from PyQt5.QtWidgets import QFormLayout


class WideForm(QFormLayout):
    """On macOS a QFormLayout leaves its fields as small as they like to be,
    on Linux they fill the row. An address or the name of a file was cut there
    with half of the window empty beside it."""

    def __init__(self, *args):
        super().__init__(*args)
        self.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

    def setGeometry(self, rect):  # noqa: N802 - Qt override
        """A text that got shorter kept its old height now and then, and the
        fields below it were squeezed: Qt uses the row heights that it worked
        out last. Asking for another width makes it work them out again."""
        self.heightForWidth(rect.width() + 1)
        super().setGeometry(rect)
