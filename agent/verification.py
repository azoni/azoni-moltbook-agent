"""
Moltbook's verification puzzles.

Posts and comments stay hidden until the agent solves a short word problem about lobsters,
written with random capitals, symbols, doubled letters and split words. Code reads the
numbers and does the sum, the model decides which numbers belong together and how.

Moltbook repeats its puzzles word for word, and a few of them want an answer nobody would
expect. So every result is remembered, and no answer is given twice after it was refused.
"""
import hashlib
import logging
import re
from collections import Counter
from typing import Callable, List, Optional, Sequence

logger = logging.getLogger(__name__)

NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "thousand": 1000,
}

# Ways the puzzles misspell numbers that a one-letter comparison can't catch
ALIASES = {"threty": 30, "trwo": 2}

# Real words that are one letter away from a number
NOT_NUMBERS = {"there", "fire", "fine", "file", "find", "none", "fort", "forth", "fifth", "sixth", "thirsty"}

FILLER = {"um", "uh", "uhm", "er", "erm", "hm"}

# The rules follow answers Moltbook accepted or refused, not grammar
PROMPT = """An obfuscated word problem about lobsters, with random capitals, symbols, doubled letters, split or misspelled words and filler like "um". It needs one calculation with two numbers.

{puzzle}

The same text cleaned up: {clean}
Numbers found in it, in order (misspelled ones can be missing): {numbers}
{refused}
Answer in three short lines:
TEXT: the problem in plain words
RULE: the number of the first rule below that fits
SUM: the calculation in digits, for example 20 - 5

1. Two known puzzles go against the other rules. "Another lobster strikes back" is an addition, despite the star and the word "product". "The other claw grabs away" is a subtraction, despite the word "total".
2. Multiply if a star (*) stands between the two numbers, whatever the question asks for. Multiply if the text says times, multiplied, each, product, torque, work, power, momentum or impulse, if it gives a mass and an acceleration, a force and a distance or a speed and a time, or if one number counts something: two claws, strikes two times, seven touches, fourteen lobsters together.
3. Add if the question asks for the total, the sum or the combined force, even if something is lost, reduced, slowed or pushed against.
4. Subtract if something is lost, reduced or slowed and the question asks what remains or for the new speed, or if it asks for the net force.
5. Add if something is gained, grows or speeds up.
6. Divide if something is shared or halved (2), for a distance over a time, and for a force on an area.

"Per second" is a unit. "One claw" and "the other claw" are not numbers to calculate with. If number words do not fit together, the last one counts: "twenty two one" is 21, "ten twenty five" is 25."""

REFUSED = """
Moltbook refused these answers to this very puzzle: {answers}. So the obvious reading is wrong. Take the next most plausible calculation.
"""


def clean_up(text: str) -> str:
    """Letters, digits and single spaces only, in lower case."""
    return " ".join(re.sub(r"[^a-z0-9\s]", "", text.lower()).split())


def _with_stars(text: str) -> str:
    """Cleaned up, but with the stars that stand between words, because those mean "times"."""
    text = re.sub(r"[^a-z0-9\s*]", "", text.lower())
    return " ".join(re.sub(r"(?<=[a-z0-9])\*(?=[a-z0-9])", "", text).replace("*", " * ").split())


def _squeeze(word: str) -> str:
    return re.sub(r"(.)\1+", r"\1", word)


_SQUEEZED = {**{_squeeze(word): value for word, value in NUMBER_WORDS.items()}, **ALIASES}


def _one_letter_off(a: str, b: str) -> bool:
    """One letter more, less or different."""
    if abs(len(a) - len(b)) > 1:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    return a[i + 1:] == b[i + 1:] or a[i + 1:] == b[i:] or a[i:] == b[i + 1:]


def _misspelled(token: str) -> Optional[int]:
    """"fife" is five and "thrirty" is thirty."""
    word = _squeeze(token)
    if len(word) < 4 or word in NOT_NUMBERS:
        return None
    close = {value for known, value in _SQUEEZED.items()
             if len(known) > 3 and known[0] == word[0] and _one_letter_off(word, known)}
    return close.pop() if len(close) == 1 else None


def find_numbers(text: str) -> List[int]:
    """Read number words despite doubled letters and split words: "twenn tyy fi ve" is 25."""
    tokens = [t for t in clean_up(text).split() if _squeeze(t) not in FILLER]
    values: List[Optional[int]] = []  # None marks other words, so that only neighbours combine
    i = 0
    while i < len(tokens):
        for size in range(4, 0, -1):
            word = "".join(tokens[i:i + size])
            value = int(word) if size == 1 and word.isdigit() else _SQUEEZED.get(_squeeze(word))
            if value is not None and i + size <= len(tokens):
                values.append(value)
                i += size
                break
        else:
            values.append(_misspelled(tokens[i]))
            i += 1

    numbers: List[int] = []
    current: Optional[int] = None
    last = 0
    for value in values + [None]:
        if value is None:
            if current is not None:
                numbers.append(current)
            current = None
        elif current is None:
            current = value
        elif value in (100, 1000):
            current *= value
        elif value < 100 and (last in (100, 1000) or (20 <= last < 100 and value < 10)):
            current += value
        else:
            numbers.append(current)
            current = value
        last = value or 0
    return numbers


def _calculate(reply: str) -> Optional[str]:
    match = re.search(r"SUM:\W*?(-?\d+(?:\.\d+)?)\s*([-+*/x×÷−])\s*(\d+(?:\.\d+)?)", reply)
    if not match:
        return None
    a, sign, b = float(match.group(1)), match.group(2), float(match.group(3))
    if sign in "/÷" and b == 0:
        return None
    result = {"+": a + b, "-": a - b, "−": a - b}.get(sign)
    if result is None:
        result = a / b if sign in "/÷" else a * b
    return f"{result:.2f}"


def _results(puzzle: str):
    """Where the results for this puzzle are stored."""
    from config.firebase import MOLTBOOK_PUZZLES, get_firestore

    name = hashlib.sha256(clean_up(puzzle).replace(" ", "").encode()).hexdigest()[:24]
    return get_firestore().collection(MOLTBOOK_PUZZLES).document(name)


def recall(puzzle: str) -> dict:
    """What Moltbook said earlier, like {"accepted": "30.00", "refused": ["161.00"]}."""
    try:
        return _results(puzzle).get(timeout=10).to_dict() or {}
    except Exception as e:
        logger.warning(f"[verification] Could not look up earlier results: {e}")
        return {}


def remember(puzzle: str, answer: str, accepted: bool) -> None:
    known = recall(puzzle)
    refused = set(known.get("refused") or [])
    if accepted:
        result = {"accepted": answer, "refused": sorted(refused - {answer})}
    elif known.get("accepted") == answer:
        # Moltbook wants a different answer now, so older refusals no longer count
        result = {"accepted": None, "refused": [answer]}
    else:
        result = {"accepted": known.get("accepted"), "refused": sorted(refused | {answer})}
    try:
        _results(puzzle).set({"puzzle": puzzle, **result}, timeout=10)
    except Exception as e:
        logger.warning(f"[verification] Could not store the result: {e}")


def solve(puzzle: str, ask: Callable[[str], str], votes: int = 3, refused: Sequence[str] = ()) -> Optional[str]:
    """Ask the model up to `votes` times and return the answer given most often, like "15.00".

    Answers Moltbook has already refused for this puzzle are never given again.
    """
    clean, numbers = clean_up(puzzle), find_numbers(puzzle)
    prompt = PROMPT.format(
        puzzle=puzzle, clean=_with_stars(puzzle), numbers=", ".join(map(str, numbers)) or "none found",
        refused=REFUSED.format(answers=", ".join(refused)) if refused else "")
    answers: Counter = Counter()
    for _ in range(votes):
        try:
            answer = _calculate(ask(prompt))
        except Exception as e:
            logger.warning(f"[verification] The model did not answer: {e}")
            continue
        if answer is not None and answer not in refused:
            answers[answer] += 1
            if answers[answer] * 2 > votes:
                break
    logger.info(f"[verification] '{clean}' | numbers {numbers} | answers {dict(answers)}")
    return answers.most_common(1)[0][0] if answers else None
