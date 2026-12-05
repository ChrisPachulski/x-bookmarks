"""The Porter (1980) suffix-stripping stemmer, as published in the paper.

M.F. Porter, "An algorithm for suffix stripping", Program 14(3), 130-137.
Steps 1a, 1b, 1c, 2, 3, 4, 5a and 5b with the measure m; no later revisions
(no "logi" or "bli" rules, no short-word guard). Input is one lowercase word.
"""

###############################################################################
# Rules
###############################################################################

STEP2_RULES = (
    ("ational", "ate"), ("tional", "tion"), ("enci", "ence"), ("anci", "ance"),
    ("izer", "ize"), ("abli", "able"), ("alli", "al"), ("entli", "ent"),
    ("eli", "e"), ("ousli", "ous"), ("ization", "ize"), ("ation", "ate"),
    ("ator", "ate"), ("alism", "al"), ("iveness", "ive"), ("fulness", "ful"),
    ("ousness", "ous"), ("aliti", "al"), ("iviti", "ive"), ("biliti", "ble"),
)
STEP3_RULES = (
    ("icate", "ic"), ("ative", ""), ("alize", "al"), ("iciti", "ic"),
    ("ical", "ic"), ("ful", ""), ("ness", ""),
)
STEP4_SUFFIXES = (
    "al", "ance", "ence", "er", "ic", "able", "ible", "ant", "ement", "ment",
    "ent", "ion", "ou", "ism", "ate", "iti", "ous", "ive", "ize",
)

###############################################################################
# Conditions
###############################################################################


def is_consonant(word: str, i: int) -> bool:
    """Porter's consonant: not a, e, i, o, u, and not a y that follows a consonant."""
    if word[i] in "aeiou":
        return False
    if word[i] == "y":
        return i == 0 or not is_consonant(word, i - 1)
    return True


def cv_pattern(word: str) -> str:
    return "".join("c" if is_consonant(word, i) else "v" for i in range(len(word)))


def measure(stem: str) -> int:
    """m in [C](VC)^m[V]: the number of vowel-run then consonant-run pairs."""
    return cv_pattern(stem).count("vc")


def has_vowel(stem: str) -> bool:
    return "v" in cv_pattern(stem)


def ends_double_consonant(word: str) -> bool:
    return len(word) >= 2 and word[-1] == word[-2] and is_consonant(word, len(word) - 1)


def ends_cvc(word: str) -> bool:
    """*o: ends consonant-vowel-consonant, the last not w, x or y."""
    return cv_pattern(word)[-3:] == "cvc" and word[-1] not in "wxy"


def longest_suffix(word: str, suffixes: tuple[str, ...]) -> str:
    """The longest of suffixes the word ends with, or "" (a step obeys only that one)."""
    return max((s for s in suffixes if word.endswith(s)), key=len, default="")


###############################################################################
# Steps
###############################################################################


def step1a(word: str) -> str:
    if word.endswith("sses") or word.endswith("ies"):
        return word[:-2]
    if word.endswith("ss"):
        return word
    if word.endswith("s"):
        return word[:-1]
    return word


def step1b(word: str) -> str:
    if word.endswith("eed"):
        return word[:-1] if measure(word[:-3]) > 0 else word
    suffix = longest_suffix(word, ("ed", "ing"))
    if not suffix or not has_vowel(word[:-len(suffix)]):
        return word
    stem = word[:-len(suffix)]
    if stem.endswith(("at", "bl", "iz")):
        return stem + "e"
    if ends_double_consonant(stem) and stem[-1] not in "lsz":
        return stem[:-1]
    if measure(stem) == 1 and ends_cvc(stem):
        return stem + "e"
    return stem


def step1c(word: str) -> str:
    return word[:-1] + "i" if word.endswith("y") and has_vowel(word[:-1]) else word


def replace_suffix(word: str, rules: tuple[tuple[str, str], ...]) -> str:
    """Steps 2 and 3: the longest matching suffix is replaced when its stem has m > 0."""
    suffix = longest_suffix(word, tuple(s for s, _ in rules))
    if not suffix or measure(word[:-len(suffix)]) == 0:
        return word
    return word[:-len(suffix)] + dict(rules)[suffix]


def step2(word: str) -> str:
    return replace_suffix(word, STEP2_RULES)


def step3(word: str) -> str:
    return replace_suffix(word, STEP3_RULES)


def step4(word: str) -> str:
    suffix = longest_suffix(word, STEP4_SUFFIXES)
    if not suffix:
        return word
    stem = word[:-len(suffix)]
    if measure(stem) <= 1:
        return word
    if suffix == "ion" and not stem.endswith(("s", "t")):
        return word
    return stem


def step5a(word: str) -> str:
    if not word.endswith("e"):
        return word
    stem = word[:-1]
    m = measure(stem)
    return stem if m > 1 or (m == 1 and not ends_cvc(stem)) else word


def step5b(word: str) -> str:
    return word[:-1] if measure(word) > 1 and ends_double_consonant(word) and word.endswith("l") else word


def stem(word: str) -> str:
    """The Porter stem of one lowercase word."""
    if not word:
        return word
    for step in (step1a, step1b, step1c, step2, step3, step4, step5a, step5b):
        word = step(word)
    return word
