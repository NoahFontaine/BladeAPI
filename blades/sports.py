"""Turns a provider's name for an activity into one of the app's sports."""

import re

from .models import NAME_LENGTH

OTHER = "OTHER"
# Compared without spaces, dashes, underscores and case. WHOOP does not document the exact names it sends.
SPORTS = {
    "Rowing": "row, rowing, indoor rowing, rowing machine, erg, ergometer, rowing erg, rowing ergometer, sculling",
    "Cycling": "cycle, cycling, bike, biking, bicycling, indoor cycling, road cycling, outdoor cycling, "
    "stationary bike, assault bike, mountain bike, mountain biking, gravel cycling, spin, spinning",
    "Weights": "weights, weightlifting, weight training, strength training, strength trainer, "
    "traditional strength training, powerlifting, olympic weightlifting, olympic lifting",
    "Running": "run, running, jog, jogging, indoor running, outdoor running, track running, trail running, "
    "treadmill, treadmill running, stroller jogging, stroller running",
    "Walking": "walk, walking, indoor walking, outdoor walking, treadmill walking, power walking, speed walking, "
    "dog walking, stroller walking",
}


def _key(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


SPORT_OF = {_key(name): sport for sport, names in SPORTS.items() for name in names.split(",")}


def sport_and_name(name: str | None) -> tuple[str, str]:
    """"weight_lifting" -> ("Weights", "Weight lifting"). Unknown ones are OTHER and keep their name."""
    tidy = " ".join(re.sub(r"[\s_\-\u2010-\u2015]+", " ", name).split()) if isinstance(name, str) else ""
    tidy = tidy[:NAME_LENGTH].strip() or "Activity"
    return SPORT_OF.get(_key(tidy), OTHER), "HIIT" if tidy.lower() == "hiit" else tidy[0].upper() + tidy[1:]
