"""Derived values: details computed from another item when filling, and never stored (ADR 0002).

A PRC resident ID number holds the birthday (characters 7 to 14) and the sex (the 17th digit: odd
male, even female). A derivation is a placeholder step, `{{身份证号|生日}}` or `{{身份证号|sex}}`,
and applies only to an item of type id_card. The result lives in memory for the one fill that
asked for it. Nothing here prints, logs or raises with a value in the message.
"""
import datetime
import re

ID_SHAPE = re.compile(r"\d{17}[\dX]")
BIRTHDAY, SEX = "birthday", "sex"
# step name -> (derivation, language of its result)
STEPS = {"生日": (BIRTHDAY, "zh"), "birthday": (BIRTHDAY, "en"), "性别": (SEX, "zh"), "sex": (SEX, "en")}
SEX_WORDS = {"zh": ("女", "男"), "en": ("female", "male")}  # indexed by the 17th digit's oddness


def derivation(step):
    """(derivation, language) if the step names a derivation, else None. English names ignore case."""
    return STEPS.get(step.strip()) or STEPS.get(step.strip().casefold())


def birthday(id_number):
    """The birthday an ID number holds, as YYYY-MM-DD, or None if it is not an ID number holding a real date."""
    if not isinstance(id_number, str) or not ID_SHAPE.fullmatch(id_number):
        return None
    try:
        return datetime.date(int(id_number[6:10]), int(id_number[10:12]), int(id_number[12:14])).isoformat()
    except ValueError:
        return None


def sex(id_number, language="zh"):
    """男/女 or male/female from the 17th digit, or None if it is not an ID number holding a real date."""
    if birthday(id_number) is None:  # a number whose date is impossible is not trusted for its sex either
        return None
    return SEX_WORDS[language][int(id_number[16]) % 2]


def derive(kind, language, id_number):
    """The derived value, or None if the item does not allow it."""
    return birthday(id_number) if kind == BIRTHDAY else sex(id_number, language)
