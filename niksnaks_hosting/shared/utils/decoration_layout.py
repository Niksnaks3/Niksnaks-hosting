"""The rule for the title-bar buttons, without GTK so it can be tested without a display.

A layout is GTK's gtk-decoration-layout string, such as 'appmenu:close'. It has button names
separated by commas, with a colon between the left and the right side.
"""


def with_minimize(layout: str) -> str:
    """Return *layout* with a minimize button beside close, on the same side.

    A layout that already has minimize comes back unchanged. So does one without close,
    because that desktop hides the title buttons on purpose.
    """
    start, colon, end = layout.partition(":")
    left, right = start.split(","), end.split(",")
    if "minimize" in left + right:
        return layout
    if "close" in right:
        i = right.index("close")
        if i and right[i - 1] == "maximize":  # keep the usual minimize,maximize,close order
            i -= 1
        right.insert(i, "minimize")
    elif "close" in left:
        left.insert(left.index("close") + 1, "minimize")
    return ",".join(left) + colon + ",".join(right)
