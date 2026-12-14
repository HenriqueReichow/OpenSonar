"""Renders the opensonar icon (opensonar.svg, the only source of the design) as PNG at the given sizes."""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6 import QtCore, QtGui, QtSvg  # noqa: E402

SVG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "opensonar.svg")


def icon(size):
    img = QtGui.QImage(size, size, QtGui.QImage.Format_ARGB32_Premultiplied)
    img.fill(QtCore.Qt.transparent)
    p = QtGui.QPainter(img)
    p.setRenderHints(QtGui.QPainter.Antialiasing | QtGui.QPainter.SmoothPixmapTransform)
    QtSvg.QSvgRenderer(SVG).render(p)
    p.end()
    return img


if __name__ == "__main__":
    app = QtGui.QGuiApplication(sys.argv[:1])
    out = sys.argv[1]
    for n in map(int, sys.argv[2:]):
        icon(n).save(f"{out}/opensonar_{n}.png")
