"""Line editing and safe text rendering shared by the terminal clients."""

import re
from collections.abc import Callable

from rich.console import Console
from rich.markdown import Markdown


def clean_text(text: str) -> str:
    # Security: prevent untrusted text from writing terminal control sequences.
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


def show_answer(text: str, *, console: Console | None, out=print) -> None:
    text = clean_text(text)
    if console is not None and console.is_terminal:
        console.print(Markdown(text, hyperlinks=False))
    else:
        out(text)


def terminal_input(*, remember: Callable[[str], bool] = lambda line: bool(line.strip())):
    """Enable line editing and keep eligible inputs in process memory."""
    try:
        import readline
    except ImportError:
        return input

    editline = "libedit" in (readline.__doc__ or "")
    for modifier in (3, 5):  # Option/Alt and Ctrl in terminals using CSI modifiers.
        if editline:
            readline.parse_and_bind(rf'bind "\e[1;{modifier}D" ed-prev-word')
            readline.parse_and_bind(rf'bind "\e[1;{modifier}C" em-next-word')
        else:
            readline.parse_and_bind(rf'"\e[1;{modifier}D": backward-word')
            readline.parse_and_bind(rf'"\e[1;{modifier}C": forward-word')
    # Security: only record inputs explicitly accepted by the caller.
    readline.set_auto_history(False)

    def read(prompt: str) -> str:
        line = input(prompt)
        if remember(line):
            readline.add_history(line)
        return line

    return read
