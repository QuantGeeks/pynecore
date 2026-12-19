"""
The style inference decides, per input, whether it only reaches how drawings look.

An input that reaches only the look arguments of drawing and plot calls (a color, a
width, a style, a text size, a plot's display) need not be part of a study's key; one
that reaches a condition gating more than looks, a price, a position, a count, an
index, an array read for its values, a field, or anything the pass cannot follow is
compute. What the pass cannot prove is compute. Each style input also says HOW it
reaches its looks: DIRECT, RGB (the color with an alpha the code computes), AFFINE
(``100 - opacity``), MAPPED (a pure choice over constants) or COMPUTED.
"""
import pytest

from pynecore.transformers.style_inference import Mode, classify_source

#: A script entry; ``{params}`` are extra input parameters, ``{body}`` is indented into ``main``
SCRIPT = '''
from pynecore import Persistent
from pynecore.lib import script, input, line, label, box, table, plot, color, close, high, low, time, bar_index
from pynecore.lib import array, math, size, position, display, na, ta


@script.indicator(title="s", overlay=True)
def main(
    c: color.Color = input.color(color.red, "Color"),
    w: int = input.int(1, "Width"),
    n: int = input.int(14, "Length"),
    flag: bool = input.bool(True, "Show"),
    s: str = input.string("SM", "Size", options=("XS", "SM", "LG")),
    t: str = input.string("High", "Label"),
    op: int = input.int(80, "Opacity"),
):
{body}
'''


def _verdicts(body: str) -> dict:
    src = SCRIPT.format(body='\n'.join('    ' + ln for ln in body.strip('\n').splitlines()))
    return {v.name: v for v in classify_source(src)}


def _one(body: str, name: str):
    return _verdicts(body)[name]


def __test_direct_color_is_style_direct__():
    v = _one('line.new(bar_index, close, bar_index + 1, close, color=c)', 'c')
    assert v.verdict == 'STYLE' and v.mode == Mode.DIRECT


def __test_color_new_with_a_constant_alpha_stays_direct__():
    v = _one('line.new(bar_index, close, bar_index + 1, close, color=color.new(c, 30))', 'c')
    assert v.verdict == 'STYLE' and v.mode == Mode.DIRECT


def __test_color_new_with_an_opacity_input_is_direct_color_and_affine_alpha__():
    vs = _verdicts('line.new(bar_index, close, bar_index + 1, close, color=color.new(c, 100 - op))')
    assert vs['c'].verdict == 'STYLE' and vs['c'].mode == Mode.DIRECT
    assert vs['op'].verdict == 'STYLE' and vs['op'].mode == Mode.AFFINE


def __test_color_new_with_an_alpha_the_code_computes_is_rgb__():
    v = _one('line.new(bar_index, close, bar_index + 1, close, color=color.new(c, 50 if close > high[1] else 80))', 'c')
    assert v.verdict == 'STYLE' and v.mode == Mode.RGB


def __test_max_width_two_is_a_look_the_code_computes__():
    v = _one('line.new(bar_index, close, bar_index + 1, close, width=math.max(w, 2))', 'w')
    assert v.verdict == 'STYLE' and v.mode == Mode.COMPUTED


def __test_input_in_a_condition_is_compute__():
    v = _one('''
x = 0.0
if close > n:
    x = close
plot(x, "x")
''', 'n')
    assert v.verdict == 'COMPUTE'


def __test_input_as_a_length_is_compute__():
    v = _one('plot(ta.sma(close, n), "sma")', 'n')
    assert v.verdict == 'COMPUTE'


def __test_input_gating_drawing_creation_is_compute__():
    v = _one('''
if flag:
    line.new(bar_index, close, bar_index + 1, close)
''', 'flag')
    assert v.verdict == 'COMPUTE'
    assert any('gates lib.line.new()' in r for r in v.reasons)


def __test_input_gating_only_a_look_choice_is_style_mapped__():
    vs = _verdicts('''
k = color.blue
if flag:
    k = c
line.new(bar_index, close, bar_index + 1, close, color=k)
''')
    assert vs['flag'].verdict == 'STYLE' and vs['flag'].mode == Mode.MAPPED
    assert vs['c'].verdict == 'STYLE' and vs['c'].mode == Mode.DIRECT


def __test_match_over_the_options_is_mapped__():
    v = _one('''
def font(x):
    match x:
        case "XS":
            r = size.small
        case "LG":
            r = size.large
        case _:
            r = size.normal
    return r
label.new(bar_index, close, "a", size=font(s))
''', 's')
    assert v.verdict == 'STYLE' and v.mode == Mode.MAPPED


def __test_input_through_a_user_function_to_a_look_is_style__():
    v = _one('''
def tint(k, o):
    return color.new(k, 100 - o)
line.new(bar_index, close, bar_index + 1, close, color=tint(c, op))
''', 'c')
    assert v.verdict == 'STYLE' and v.mode == Mode.DIRECT


def __test_input_through_a_user_function_to_a_price_is_compute__():
    v = _one('''
def shifted(p, k):
    return p + k
plot(shifted(close, n), "x")
''', 'n')
    assert v.verdict == 'COMPUTE'


def __test_input_stored_in_an_array_read_only_for_looks_is_style__():
    v = _one('''
cols: Persistent[list] = array.from_items(c, color.blue)
line.new(bar_index, close, bar_index + 1, close, color=array.get(cols, 0))
''', 'c')
    assert v.verdict == 'STYLE' and v.mode == Mode.DIRECT


def __test_input_stored_in_an_array_whose_values_are_read_is_compute__():
    v = _one('''
lens: Persistent[list] = array.new_int()
array.push(lens, n)
array.sort(lens)
plot(array.get(lens, 0), "x")
''', 'n')
    assert v.verdict == 'COMPUTE'


def __test_input_stored_into_a_field_is_compute__():
    v = _one('''
rec = [0, 0]
rec[0] = w
holder = {}
holder["w"] = w
''', 'w')
    assert v.verdict == 'COMPUTE'


def __test_input_passed_to_an_unknown_function_is_compute__():
    v = _one('''
from somewhere import remember
remember("k", c)
''', 'c')
    assert v.verdict == 'COMPUTE'


def __test_a_helper_storing_its_parameter_outside_is_compute__():
    v = _one('''
seen: Persistent[list] = array.new_color()
def keep(k):
    array.push(seen, k)
    return 0
keep(c)
array.sort(seen)
''', 'c')
    assert v.verdict == 'COMPUTE'


def __test_a_label_showing_the_inputs_own_words_is_style__():
    v = _one('label.new(bar_index, close, t + " " + str(close))', 't')
    assert v.verdict == 'STYLE' and v.mode == Mode.DIRECT


def __test_an_input_changing_a_labels_words_otherwise_is_compute__():
    v = _one('label.new(bar_index, close, "up" if flag else "down")', 'flag')
    assert v.verdict == 'COMPUTE'


def __test_a_plot_color_is_style_and_its_series_compute__():
    vs = _verdicts('plot(close * w, "x", color=c)')
    assert vs['c'].verdict == 'STYLE'
    assert vs['w'].verdict == 'COMPUTE'


def __test_a_plot_display_switch_is_style__():
    v = _one('plot(close, "x", display=display.all if flag else display.none)', 'flag')
    assert v.verdict == 'STYLE' and v.mode == Mode.MAPPED


def __test_a_table_position_is_a_look__():
    v = _one('''
tb = table.new(position.top_right if s == "SM" else position.bottom_left, 1, 1)
''', 's')
    assert v.verdict == 'STYLE' and v.mode == Mode.MAPPED


def __test_a_loop_count_is_compute__():
    v = _one('''
for i in range(n):
    line.new(bar_index - i, close, bar_index, close)
''', 'n')
    assert v.verdict == 'COMPUTE'


def __test_a_string_method_on_an_input_keeps_the_flow__():
    v = _one('''
k = t.strip().lower()
if k == "off":
    line.new(bar_index, close, bar_index + 1, close)
''', 't')
    assert v.verdict == 'COMPUTE'


def __test_an_unused_input_is_unused__():
    v = _one('plot(close, "x")', 'op')
    assert v.verdict == 'UNUSED'


def __test_a_selection_from_a_constant_tuple_keeps_the_mode__():
    v = _one('''
cols = (c, color.blue)
for i in range(2):
    line.new(bar_index, close, bar_index + 1, close, color=cols[i])
''', 'c')
    assert v.verdict == 'STYLE' and v.mode == Mode.DIRECT


def __test_a_returned_value_of_the_entry_is_compute__():
    v = _one('return {"w": w}', 'w')
    assert v.verdict == 'COMPUTE'


@pytest.mark.parametrize('expr', ['w', 'w + 1', '-w'])
def __test_a_width_moved_by_a_constant_is_affine_or_direct__(expr):
    v = _one(f'line.new(bar_index, close, bar_index + 1, close, width={expr})', 'w')
    assert v.verdict == 'STYLE' and v.mode <= Mode.AFFINE


def __test_an_early_return_skipping_a_drawing_is_compute__():
    v = _one('''
def maybe(k):
    if k:
        return 0
    line.new(bar_index, close, bar_index + 1, close)
    return 1
maybe(flag)
''', 'flag')
    assert v.verdict == 'COMPUTE'


def __test_an_early_return_in_a_pure_helper_is_a_choice__():
    v = _one('''
def pick(x):
    if x == "XS":
        return size.small
    return size.normal
label.new(bar_index, close, "a", size=pick(s))
''', 's')
    assert v.verdict == 'STYLE' and v.mode == Mode.MAPPED
