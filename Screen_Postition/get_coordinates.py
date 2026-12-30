"""Locate a single screen target without saving the user's screen to disk."""
import math

import pyautogui

from config_settings.config import LOCATE_MODELS
from config_settings.llm_gateway import AllModelsFailed, get_gateway

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.5


def find_and_click(target):
    import moondream as md

    image = pyautogui.screenshot()
    try:
        result = get_gateway().run(
            LOCATE_MODELS,
            lambda name, cfg, key: md.vl(api_key=key).point(image, target),
        )
    except AllModelsFailed:
        return {"found": False}

    points = result.get("points") if isinstance(result, dict) else None
    if not points or not isinstance(points[0], dict):
        return {"found": False}
    x, y = points[0].get("x"), points[0].get("y")
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (x, y)):
        return {"found": False}

    width, height = image.size
    if 0 <= x <= 1 and 0 <= y <= 1:
        x, y = x * width, y * height
    if not (0 <= x < width and 0 <= y < height):
        return {"found": False}

    px, py = int(x), int(y)
    pyautogui.click(px, py, duration=0.3)
    return {"found": True, "x": px, "y": py}
