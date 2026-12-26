"""Conservative, line-local interpretation of UniTools recipe ingredients."""
import json
import re
from collections import Counter
from decimal import Decimal
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

PARSER_VERSION = 1

# Keep household units distinct. Only dimensions with an exact SI conversion
# are rescaled here. The original amount and unit remain in the D1 line.
UNITS = {
    'g': ('g', 'г', 'гр', 'грамм', 'грамма', 'граммов'),
    'kg': ('kg', 'кг', 'килограмм', 'килограмма', 'килограммов'),
    'ml': ('ml', 'мл'), 'l': ('l', 'л', 'литр', 'литра', 'литров'),
    'pcs': ('pcs', 'piece', 'шт', 'штука', 'штуки', 'штук'),
    'pack': ('pack', 'уп', 'упаковка', 'упаковки', 'упаковок'),
    'tbsp': ('tbsp', 'ст л', 'столовая ложка', 'столовые ложки', 'столовых ложек'),
    'tsp': ('tsp', 'ч л', 'чайная ложка', 'чайные ложки', 'чайных ложек'),
    'clove': ('clove', 'зубчик', 'зубчика', 'зубчиков'),
    'pinch': ('pinch', 'щепотка', 'щепотки', 'щепоток'),
    'slice': ('slice', 'ломтик', 'ломтика', 'ломтиков'),
    'sprig': ('sprig', 'веточка', 'веточки', 'веточек'),
    'cup': ('cup', 'стакан', 'стакана', 'стаканов'),
    'toTaste': ('totaste', 'по вкусу'),
}
UNIT_BY_NAME = {name: unit for unit, names in UNITS.items() for name in names}
NUMBER = r'\d+(?:[.,]\d+)?'
INTERVAL = rf'({NUMBER})(?:\s*[-–—]\s*({NUMBER}))?'
AMOUNT = re.compile(rf'{INTERVAL}\s*([^\d()]+?)(?:\s*(\([^()]+\)|по\s+\d.+))?', re.I)
# Only an unambiguous equivalence at the start of the note. A recipe may also
# mention a replacement, fat percentage, thickness or an amount for a cut.
EQUIVALENT = re.compile(
    rf'(по\s+|всего\s+)?{INTERVAL}\s*(кг|г|гр|kg|g)\.?(?=$|[,;])', re.I)


def _bounds(first, last):
    low = Decimal(first.replace(',', '.'))
    high = Decimal((last or first).replace(',', '.'))
    if low <= 0 or high < low:
        raise ValueError('invalid_amount')
    return low, high


def _fields(name, bounds):
    if bounds is None:
        return {name: None, name + '_range': None}
    low, high = (format(v.normalize(), 'f') for v in bounds)
    if bounds[0] == bounds[1]:
        return {name: low, name + '_range': None}
    return {name: None, name + '_range': [low, high]}


def _unit(text):
    return UNIT_BY_NAME.get(' '.join(text.lower().replace('.', ' ').split()))


def _equivalent(text):
    text = text.strip().lower()
    if text.startswith('(') and text.endswith(')'):
        text = text[1:-1].strip()
    match = EQUIVALENT.match(text)
    if match:
        kind, first, last, unit = match.groups()
        factor = 1000 if _unit(unit) == 'kg' else 1
        return (kind or '').strip(), tuple(v * factor for v in _bounds(first, last))


def parse_measure(text, note=''):
    """Parse one measure. Never infer a factor from another line, even in the same recipe."""
    amount = grams = per_piece = source = issue = None
    match = AMOUNT.fullmatch(text.strip())
    unit = _unit(match[3] if match else text)
    try:
        if unit == 'toTaste':
            issue = 'to_taste'
        elif not match:
            issue = 'missing_quantity' if unit else 'invalid_amount'
        else:
            amount = _bounds(match[1], match[2])
            if unit in ('kg', 'l'):
                amount = tuple(v * 1000 for v in amount)
                unit = 'g' if unit == 'kg' else 'ml'
            extra = match[4] or note
            if unit == 'g':
                grams, source = amount, 'mass'
                equivalent = _equivalent(re.sub(r'^кусками\s+(?=по )', '', extra, flags=re.I))
                if equivalent and equivalent[0] == 'по':
                    # Cutting instructions cannot change an explicit total.
                    per_piece = equivalent[1]
            elif not unit:
                issue = 'unknown_unit'
            elif not (equivalent := _equivalent(extra)):
                issue = 'no_mass_factor'
            elif equivalent[0] == 'по' and unit != 'ml':
                per_piece = equivalent[1]
                grams = (amount[0] * per_piece[0], amount[1] * per_piece[1])
                source = 'line_per_unit'
            elif equivalent[0] == 'всего' or (not equivalent[0] and (amount == (1, 1) or unit == 'ml')):
                grams, source = equivalent[1], 'line_total'
            else:
                issue = 'ambiguous_equivalent'
    except ValueError:
        issue = 'invalid_amount'
    return dict(unit=unit, **_fields('quantity', amount), **_fields('grams', grams),
                **_fields('piece_grams', per_piece), mass_source=source, mass_issue=issue)


# Match explicit forms only. "Отварить" and "замочить" are instructions,
# not evidence that the specified weight is boiled or soaked.
STATES = {
    'raw': r'сыр(?:ой|ая|ое|ые)',
    'dry': r'сух(?:ой|ая|ое|ие)|суш[её]н\w*',
    'boiled': r'(?:отварн|вар[её]н)(?:ой|ый|ая|ое|ые)',
    'cooked': r'готов(?:ый|ая|ое|ые)',
    'soaked': r'замоченн\w*',
    'fried': r'(?:об)?жарен\w*',
    'baked': r'запеч[её]н\w*',
    'smoked': r'копч[её]н(?:ый|ая|ое|ые)',
    'canned': r'консервированн\w*',
    'frozen': r'замороженн\w*',
    'thawed': r'размороженн\w*',
    'fresh': r'свеж(?:ий|ая|ее|ие)',
}
BASES = {
    'gross': r'брутто|на кости|немного кости|с костью|с костями|с косточкой|в раковинах|неочищенн\w*',
    'net': r'нетто|без кост(?:и|ей|очек)|очищенн\w*|без семян|мякоть',
    'with_liquid': r'с (?:отваром|рассолом|сиропом|соком)',
    'drained': r'после слива|без жидкости|без рассола|без сиропа',
}
WEIGHING = {
    'before_cooking': r'до (?:приготовления|варки|жарки|запекания)',
    'after_cooking': r'после (?:приготовления|варки|жарки|запекания)',
    'as_served': r'при подаче',
}
# UniTools has no section headers. Keep only explicit sub-recipe/serving cues:
# "для лазаньи" in the name of a pasta product is not a section.
SECTION = re.compile(
    r'\b(?:к подаче|для (?:подачи|украшения|теста|основы|(?:второй )?начинки|соуса|бульона|'
    r'глазури|карамели|панировки|крема|самбола|бисквита|посыпки|маринада|гренок|чимичурри|оболочки))\b', re.I)
CHOICE = re.compile(r'\s*\b(?:или|либо|or)\b\s*|\s*/\s*', re.I)
GROUP = re.compile(r'\s+и\s+|\s*\+\s*|,(?!\s*(?:кусочками|разделанн))\s*', re.I)


def _matches(patterns, text):
    return [key for key, pattern in patterns.items() if re.search(rf'\b(?:{pattern})\b', text, re.I)]


def _alternatives(item, name, note):
    for text in (name, note, item['name'].get('en', '')):
        options = CHOICE.split(text)
        if len(options) > 1:
            if not options[0]:
                options[0] = name
            return options
    replacement = re.search(r'\bможно (?:заменить )?(.+)', note, re.I)
    return [name, replacement[1]] if replacement else []


def parse_line(item):
    """One D1 line stays one observation. Variant and group labels are for review only."""
    name = item['name']['ru'].strip()
    note = (item['note'] or {}).get('ru', '').strip()
    text = f'{name}; {note}'
    quantity = '' if item['quantity'] is None else str(item['quantity'])
    measure = parse_measure(f"{quantity} {item['unit']}", note)
    section = SECTION.search(text)
    section_name = item.get('section') or (section[0].lower() if section else None)
    alternatives = _alternatives(item, name, note)
    labels = GROUP.split(name)
    mixture = (len(labels) > 1 or re.search(r'\b(?:смесь|ассорти)\b', name, re.I)
               or re.search(r'поровну|три-четыре вида|мякоть и субпродукты', note, re.I))
    forms = _matches(STATES, text)
    if 'dry' in forms and re.search(r'\bвино\b', name, re.I):
        forms.remove('dry')
    bases = _matches(BASES, text)
    weighing = _matches(WEIGHING, text)
    problems = []
    if alternatives:
        problems.append('alternatives')
    if mixture:
        problems.append('mixture')
    if re.search(r'\bпо желанию\b', text, re.I):
        problems.append('optional')
    if item['id'] in ('woodchips', 'bananaleaf'):
        problems.append('preparation_material')

    # Exact masses are useful for D3 even before a form is confirmed.
    mass_problems = []
    if measure['mass_issue']:
        mass_problems.append(measure['mass_issue'])
    if measure['grams_range']:
        mass_problems.append('mass_range')
    if ('gross' in bases or 'with_liquid' in bases or len(bases) > 1
            or ('canned' in forms and 'drained' not in bases)
            or re.search(r'\bр[её]бр(?:а|ышки)\b', name, re.I)):
        mass_problems.append('uncertain_edible_weight')
    if not forms:
        mass_problems.append('unknown_state')
    if len(forms) > 1 or len(weighing) > 1:
        mass_problems.append('ambiguous_state')
    # A missing household factor is an expected exclusion. Do not ask a
    # reviewer to guess it. Queue genuine ambiguities and measurable candidates.
    review = problems.copy()
    if measure['grams'] or measure['mass_issue'] not in ('to_taste', 'no_mass_factor'):
        review.extend(mass_problems)
    return dict(name=name, note=note or None, section=section_name,
                alternatives=alternatives, components=labels if len(labels) > 1 else [],
                state=forms[0] if len(forms) == 1 else None,
                mass_basis=bases[0] if len(bases) == 1 else None,
                weighing_basis=weighing[0] if len(weighing) == 1 else None,
                **measure, combination_exclusions=problems, proportion_exclusions=problems + mass_problems,
                review_reasons=review)


def _context(recipe):
    # baseServings is a count, never the weight of the finished recipe.
    output = recipe.get('yield')
    if isinstance(output, dict):
        output = f"{output.get('quantity', '')} {output.get('unit', '')}"
    return dict(recipe_id=recipe['slug'], recipe_name=recipe['name']['ru'],
                servings=recipe['baseServings'], yield_raw=recipe.get('yield'),
                yield_measure=parse_measure(output) if isinstance(output, str) else None)


def _coverage(rows):
    counts = Counter(row['recipe_id'] for row in rows)
    return dict(lines=len(rows), ingredients=len({row['ingredient_id'] for row in rows}),
                recipes=len(counts), recipes_with_multiple_lines=sum(n >= 2 for n in counts.values()))


def analyze_lines(source, recipes, originals):
    """Keep immutable source positions, never create new IDs for inferred components."""
    if sum(len(r['ingredients']) for _, r in recipes) != len(originals):
        raise ValueError('line_mismatch')
    lines = []
    for recipe_no, recipe in recipes:
        context = _context(recipe)
        for line_no, item in enumerate(recipe['ingredients'], 1):
            number, index, raw = originals[len(lines)]
            if (number, index) != (recipe_no, line_no) or json.loads(raw) != item:
                raise ValueError('line_mismatch')
            parsed = parse_line(item)
            lines.append(dict(source_id=source['source_id'], version=source['version'],
                              parser_version=PARSER_VERSION, recipe_no=recipe_no, **context,
                              line_no=line_no, ingredient_id=item['id'], scaling=item['scaling'],
                              raw=raw, **parsed))

    combinations = [row for row in lines if not row['combination_exclusions']]
    measured = [row for row in combinations if row['grams'] is not None]
    proportions = [row for row in measured if not row['proportion_exclusions']]
    review = [row for row in lines if row['review_reasons']]
    samples = dict(lines=lines, combinations=combinations, measured=measured,
                   proportions=proportions, review=review)
    reasons = {field: dict(Counter(reason for row in lines for reason in row[field]))
               for field in ('combination_exclusions', 'proportion_exclusions', 'review_reasons')}
    report = dict(
        status='analyzed', **source, parser_version=PARSER_VERSION,
        changes='Parsed measures, context, sample selection and review reasons added to original ingredient lines.',
        samples={name: _coverage(rows) for name, rows in samples.items()},
        partition=dict(proportions=len(proportions), combinations_only=len(combinations) - len(proportions),
                       review_only=len(lines) - len(combinations)),
        mass=dict(exact=sum(row['grams'] is not None for row in lines),
                  interval=sum(row['grams_range'] is not None for row in lines),
                  unknown=sum(row['mass_source'] is None for row in lines)),
        missing_context={k: sum(row[k] is None for row in lines)
                         for k in ('section', 'servings', 'yield_measure', 'state', 'mass_basis', 'weighing_basis')},
        **reasons)
    return report, samples


def write_archive(path, report, samples):
    """Reproducible export. Build first, then exclusively create a new destination."""
    def encode(data):
        return (json.dumps(data, ensure_ascii=False, sort_keys=True) + '\n').encode()

    buffer = BytesIO()
    with ZipFile(buffer, 'w') as archive:
        archive.writestr(ZipInfo('report.json'), encode(report), compress_type=ZIP_DEFLATED)
        for name, rows in samples.items():
            archive.writestr(ZipInfo(name + '.jsonl'), b''.join(map(encode, rows)), compress_type=ZIP_DEFLATED)
    with path.open('xb') as f:
        f.write(buffer.getbuffer())
