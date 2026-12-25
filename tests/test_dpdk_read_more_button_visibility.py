"""v0.3.6 — DPDK "Read More" button visibility regression pin.

Bug surfaced via user screenshot: the "Read More: DPDK Traffic
Blast Workflow" button in the Engine tab rendered as a solid blue
bar with no visible label.

Root cause: its stylesheet set a blue text and no background, so
it inherited the blue background of a sheet for the whole dialog.

There is no such sheet any more, and the button has the colours of
the system, in the light and in the dark look.
"""
import pytest

pytest.importorskip("PyQt5")
from PyQt5.QtCore import Qt  # noqa: E402
from PyQt5.QtGui import QColor, QPalette  # noqa: E402
from PyQt5.QtWidgets import QApplication, QPushButton  # noqa: E402


@pytest.fixture
def button():
    app = QApplication.instance() or QApplication([])
    from widgets.stream_dialog import AddStreamDialog
    dialog = AddStreamDialog(parent=None, stream_data={"stream_id": "u"})
    yield next(one for one in dialog.findChildren(QPushButton) if "Read More" in one.text())
    dialog.done(0)
    app.processEvents()


def test_no_sheet_gives_the_button_a_colour(button):
    one = button
    while one is not None:
        assert one.styleSheet() == "", type(one).__name__
        one = one.parentWidget()


@pytest.mark.parametrize("paper, ink", [("#f0f0f0", "#101010"), ("#2d2d2d", "#e5e5e5")])
def test_its_text_can_be_read(button, paper, ink):
    look = QPalette()
    for role, colour in ((QPalette.Button, paper), (QPalette.ButtonText, ink), (QPalette.Window, paper)):
        look.setColor(role, QColor(colour))
    button.setPalette(look)
    button.resize(button.sizeHint())
    picture = button.grab().toImage()
    line = [picture.pixelColor(x, y).lightness()
            for x in range(8, picture.width() - 8) for y in range(4, picture.height() - 4)]
    assert max(line) - min(line) > 120


def test_the_hand_shows_that_it_can_be_clicked(button):
    assert button.cursor().shape() == Qt.PointingHandCursor
