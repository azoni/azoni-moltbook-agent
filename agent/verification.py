"""
Moltbook's verification puzzles.

Posts and comments stay hidden until the agent solves a short word problem about lobsters,
written with random capitals, symbols, doubled letters and split words. Code reads the
numbers and does the sum, the model decides which numbers belong together and how.
"""
import logging
import re
from collections import Counter
from typing import Callable, List, Optional

logger = logging.getLogger(__name__)

NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "thousand": 1000,
}

FILLER = {"um", "uh", "uhm", "er", "erm", "hm"}

PROMPT = """An obfuscated word problem about lobsters, with random capitals, symbols, doubled letters, split words and filler like "um". It needs one calculation with two numbers.

{puzzle}

The same text cleaned up: {clean}
Numbers written in it, in order: {numbers}

Answer in two short lines:
TEXT: the problem in plain words
SUM: the calculation in digits, for example 20 - 5

Read the meaning, not single words:
- "Per second" and "force of" are units and grammar, not operations. In "one claw ... the other claw", "one" is not a number to calculate with.
- Something lost, taken away, slowed, or pushing against is a subtraction, even if the question says "total".
- Forces or amounts that act together are an addition. So are speeding up, gaining and growing.
- "Each", "times", "uses two claws", force and lever arm, force and distance, speed and time, mass and acceleration are a multiplication.
- Shared, halved (2), distance over time, and force on an area are a division."""


def clean_up(text: str) -> str:
    """Letters, digits and single spaces only, in lower case."""
    return " ".join(re.sub(r"[^a-z0-9\s]", "", text.lower()).split())


def _squeeze(word: str) -> str:
    return re.sub(r"(.)\1+", r"\1", word)


_SQUEEZED = {_squeeze(word): value for word, value in NUMBER_WORDS.items()}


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
            values.append(None)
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


def solve(puzzle: str, ask: Callable[[str], str], votes: int = 3) -> Optional[str]:
    """Ask the model up to `votes` times and return the answer given most often, like "15.00"."""
    clean, numbers = clean_up(puzzle), find_numbers(puzzle)
    prompt = PROMPT.format(puzzle=puzzle, clean=clean, numbers=", ".join(map(str, numbers)) or "none found")
    answers: Counter = Counter()
    for _ in range(votes):
        try:
            answer = _calculate(ask(prompt))
        except Exception as e:
            logger.warning(f"[verification] The model did not answer: {e}")
            continue
        if answer is not None:
            answers[answer] += 1
            if answers[answer] * 2 > votes:
                break
    logger.info(f"[verification] '{clean}' | numbers {numbers} | answers {dict(answers)}")
    return answers.most_common(1)[0][0] if answers else None
