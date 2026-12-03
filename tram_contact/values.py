import json
import re
from fractions import Fraction


class Invalid(ValueError):
    pass


class Denied(Exception):
    def __init__(self, reason, **details):
        self.reason, self.details = reason, details


def require(condition, reason, **details):
    if not condition:
        raise Denied(reason, **details)


def obj(value, required, optional=''):
    keys = set(required.split())
    if type(value) is not dict or not keys <= value.keys() or value.keys() - keys - set(optional.split()):
        raise Invalid(f'fields: {required} [{optional}]')
    return value


def ident(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value):
        raise Invalid('invalid_id')
    return value


def num(value, low=-10**12, integer=False):
    if type(value) is int:
        result = Fraction(value)
    elif isinstance(value, str) and re.fullmatch(r'-?[0-9]{1,13}(\.[0-9]{1,6})?', value):
        result = Fraction(value)
    else:
        raise Invalid('invalid_number')
    if not low <= result <= 10**12 or (integer and result.denominator != 1):
        raise Invalid('number_out_of_range')
    return int(result) if integer else result


def seconds(value):
    return num(value, 0, True)


def boolean(value):
    if type(value) is not bool:
        raise Invalid('invalid_boolean')
    return value


def array(value, parse, minimum=0):
    if type(value) is not list or len(value) < minimum:
        raise Invalid('invalid_array')
    return [parse(x) for x in value]


def pair(value, parse=num, strict=False):
    result = array(value, parse, 2)
    if len(result) != 2 or result[0] > result[1] or (strict and result[0] == result[1]):
        raise Invalid('invalid_interval')
    return result


def inside(value, bounds):
    return bounds[0] <= value <= bounds[1]


def pack(value):
    if isinstance(value, Fraction):
        return {'n': value.numerator, 'd': value.denominator}
    raise TypeError(type(value))


def loads(text, external=False):
    def pairs(entries):
        result = dict(entries)
        if len(result) != len(entries):
            raise Invalid('duplicate_key')
        if not external and result.keys() == {'n', 'd'}:
            return Fraction(result['n'], result['d'])
        return result

    def reject(_):
        raise Invalid('invalid_json_number')

    return json.loads(text, object_pairs_hook=pairs, parse_float=reject, parse_constant=reject)


def dumps(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), default=pack)


def parse_fields(value, required, optional=None):
    optional = optional or {}
    obj(value, ' '.join(required), ' '.join(optional))
    return {key: (required | optional)[key](item) for key, item in value.items()}
