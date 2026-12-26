"""Reviewed UniTools -> K1 concepts, independent of food UUIDs or profile decisions."""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).with_name('unitools')
CATALOG = DATA.with_name('culinary')
# Decisions apply only to the reviewed corpus, parser and K1 vocabulary.
REVIEWED = ('unitools', '2.0.0', '41fdc0572b7272ca557d2df22a0fac1cc1f18146e97ebd2c8258c395daf87d8a', 1)
CATALOG_VERSION = '8122f9075cfc8aa1b5b3d57c1874b7e0e5d7d03b23274e81993f470c538c7619'
STATUSES = ('confirmed', 'review', 'rejected')


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def vocabulary():
    # The import role must not acquire access to the profile-bound culinary tables.
    files = [(CATALOG / (name + '.csv')).read_text(encoding='utf-8')
             for name in ('ingredients', 'forms', 'groups')]
    if hashlib.sha256(''.join(files).encode()).hexdigest() != CATALOG_VERSION:
        raise ValueError('catalog_version_conflict')
    concepts = {i['ingredient_id']: i['name'] for i in csv.DictReader(files[0].splitlines())}
    forms = {'fdc-' + f['fdc_id']: f for f in csv.DictReader(files[1].splitlines())}
    return concepts, forms


def _read(name):
    with (DATA / name).open(encoding='utf-8', newline='') as f:
        try:
            return list(csv.DictReader(f, delimiter=';', strict=True))
        except csv.Error as error:
            raise ValueError('invalid_review_file') from error


def decisions(concepts, forms):
    rules = {}
    for row in _read('decisions.csv'):
        status, concept, form = row['status'], row['concept_id'], row['form_id']
        if (None in row or not all(isinstance(v, str) for v in row.values())
                or status not in STATUSES or not row['reason'].strip() or not row['ingredient_id']
                or (status == 'confirmed') != bool(concept)
                or (concept and concept not in concepts)
                or (form and forms.get(form, {}).get('ingredient_id') != concept)):
            raise ValueError('invalid_decision')
        for label in row['names'].split('|'):
            key = row['ingredient_id'], label, row['note']
            if not label or key in rules:
                raise ValueError('invalid_label')
            rules[key] = row
    return rules


@lru_cache(maxsize=1)
def _glossary():
    """Public review notes only. No profile, recipe, food links or write access."""
    concepts, forms = vocabulary()
    rules = decisions(concepts, forms)
    entries = defaultdict(list)
    for (key, name, _), rule in rules.items():
        # A rule with several labels appears once, under its first label.
        names = rule['names'].split('|')
        if name == names[0]:
            entries[key].append(dict(names=names, note=rule['note'], status=rule['status'],
                                     concept=concepts.get(rule['concept_id']),
                                     form=forms.get(rule['form_id'], {}).get('name'), reason=rule['reason']))
    return dict(entries)


def reviewed_labels(query):
    """Exact external ID for the culinary search. Never infer a decision for an individual line."""
    key = query.strip().lower()
    if key.isascii() and key.isalnum() and (entries := _glossary().get(key)):
        return dict(ingredient_id=key, entries=entries, version=REVIEWED[1], catalog_version=CATALOG_VERSION)


def families(recipes, groups):
    """Union identical ingredient lists and reviewed near variants before filtering or splitting."""
    parent = {key: key for key in recipes}

    def root(key):
        while parent[key] != key:
            key = parent[key]
        return key

    def join(a, b):
        left, right = sorted((root(a), root(b)))
        parent[right] = left

    seen = {}
    for key, rows in recipes.items():
        # Keep multiplicity and labels, omit quantity and order to catch rescaled copies.
        signature = tuple(sorted((r['ingredient_id'], r['name'], r['note'] or '') for r in rows))
        join(key, seen.setdefault(signature, key))
    for group in groups:
        keys = group['recipe_ids'].split('|')
        if len(set(keys)) < 2 or not group.get('reason') or not set(keys) <= recipes.keys():
            raise ValueError('invalid_family')
        for key in keys[1:]:
            join(keys[0], key)
    return {key: 'unitools:' + root(key) for key in recipes}


def _resolve(row, rules, forms):
    # Neither a shared external ID nor an alias is evidence for an unreviewed label.
    key = row['ingredient_id'], row['name']
    rule = rules.get((*key, row['note'])) or rules.get((*key, ''))
    if row['combination_exclusions']:
        return 'rejected', None, None, ', '.join(row['combination_exclusions'])
    if not rule:
        return 'review', None, None, 'unreviewed_label'
    concept = rule['concept_id'] or None
    form = rule['form_id'] or None
    if form:
        shape = forms[form]
        if ((row['state'] and row['state'] != shape['state'])
                or (row['weighing_basis'] and row['weighing_basis'] != shape['weighing_basis'])
                or 'ambiguous_state' in row['proportion_exclusions']):
            return 'confirmed', concept, None, 'form_conflict'
    return rule['status'], concept, form, rule['reason']


def _match(row, rules, concepts, forms, family):
    status, concept, form, reason = _resolve(row, rules, forms)
    issues = list(row['proportion_exclusions'])
    if status != 'confirmed':
        issues.append('unconfirmed_concept')
    elif not form:
        issues.append('unconfirmed_form')
    review = ['check_concept'] if status == 'review' else []
    if status == 'confirmed' and row['grams'] is not None:
        review = issues.copy()
    return dict(row, family_id=family, status=status, reason=reason,
                concept_id=concept, concept_name=concepts.get(concept), form_id=form,
                form_name=forms[form]['name'] if form else None,
                form_state=forms[form]['state'] if form else None,
                form_weighing_basis=forms[form]['weighing_basis'] if form else None,
                mapping_review=review, mapping_exclusions=issues)


def _counts(rows):
    totals = Counter(r['status'] for r in rows)
    return {s: totals[s] for s in STATUSES}


def _coverage(rows):
    totals = Counter(r['recipe_id'] for r in rows)
    matched = [r for r in rows if r['status'] == 'confirmed']
    counts = Counter(r['recipe_id'] for r in matched)
    return dict(lines=len(rows), confirmed=len(matched), recipes=len(totals),
                recipes_any=len(counts), recipes_complete=sum(counts[k] == n for k, n in totals.items()),
                with_form=sum(bool(r['form_id']) for r in matched),
                for_proportions=sum(not r['mapping_exclusions'] for r in matched))


def _recipe(rows):
    first = rows[0]
    concepts = sorted({r['concept_id'] for r in rows if r['concept_id']})
    return dict(recipe_id=first['recipe_id'], recipe_no=first['recipe_no'], family_id=first['family_id'],
                recipe_name=first['recipe_name'], lines=len(rows), concepts=concepts,
                confirmed=sum(r['status'] == 'confirmed' for r in rows),
                measured=sum(r['grams'] is not None and r['status'] == 'confirmed' for r in rows),
                proportions=sum(not r['mapping_exclusions'] for r in rows))


def _summary(rank, key, rows):
    return dict(rank=rank, ingredient_id=key, lines=len(rows), **_counts(rows),
                labels=sorted({r['name'] for r in rows}),
                concepts=sorted({r['concept_id'] for r in rows if r['concept_id']}),
                reasons=sorted({r['reason'] for r in rows}))


def match(source, lines):
    if (source['source_id'], source['version'], source['sha256'], source['parser_version']) != REVIEWED:
        raise ValueError('review_version_conflict')
    concepts, forms = vocabulary()
    rules = decisions(concepts, forms)
    counts = Counter(r['ingredient_id'] for r in lines)
    top = sorted(counts, key=lambda k: (-counts[k], k))[:100]
    reviewed_ids = {k[0] for k in rules}
    if set(top) != reviewed_ids:
        raise ValueError('review_scope_conflict')

    recipes = defaultdict(list)
    for row in lines:
        recipes[row['recipe_id']].append(row)
    family = families(recipes, _read('families.csv'))
    by_id, by_recipe = defaultdict(list), defaultdict(list)
    mapped = []
    for row in lines:
        result = _match(row, rules, concepts, forms, family[row['recipe_id']])
        if row['ingredient_id'] not in reviewed_ids and result['status'] == 'review':
            result['reason'] = 'outside_top_100'
        mapped.append(result)
        by_id[row['ingredient_id']].append(result)
        by_recipe[row['recipe_id']].append(result)
    ranked = [_summary(rank, key, by_id[key]) for rank, key in enumerate(top, 1)]
    index = [_recipe(rows) for rows in by_recipe.values()]
    metadata = {k: source[k] for k in ('source_id', 'version', 'parser_version', 'revision', 'sha256',
                                       'source_url', 'attribution', 'license', 'license_url')}
    metadata['catalog_version'] = CATALOG_VERSION
    # Bind the user's approval to actual results, including splits, exclusions and reasons.
    version = _digest([metadata, mapped])
    for row in [*mapped, *ranked, *index]:
        row.update(catalog_version=CATALOG_VERSION, mapping_version=version)
    for row in [*ranked, *index]:
        row.update(source_id=source['source_id'], version=source['version'])
    confirmed = [r for r in mapped if r['status'] == 'confirmed']
    measured = [r for r in confirmed if r['grams'] is not None]
    proportions = [r for r in measured if not r['mapping_exclusions']]
    review = [r for r in mapped if r['mapping_review']]
    eligible = [r for r in mapped if not r['combination_exclusions']]
    candidates = [r for r in eligible if not r['proportion_exclusions']]
    sizes = Counter(family.values())
    report = dict(
        status='matched', **metadata, mapping_version=version,
        changes='Parsed ingredient lines, reviewed K1 concepts and forms, grouped recipe families.',
        top_ids=len(top), top_lines=sum(counts[k] for k in top),
        top_decisions=_counts([r for r in mapped if r['ingredient_id'] in reviewed_ids]),
        ids_with_confirmations=sum(bool(r['confirmed']) for r in ranked),
        decisions=_counts(mapped), concepts=len({r['concept_id'] for r in confirmed}),
        review_lines=len(review), families=len(sizes), shared_families=sum(n > 1 for n in sizes.values()),
        recipes_with_concept_pairs=sum(len(r['concepts']) >= 2 for r in index),
        recipes_with_multiple_proportions=sum(r['proportions'] >= 2 for r in index),
        coverage=dict(all=_coverage(mapped), combinations=_coverage(eligible),
                      exact_mass=_coverage([r for r in mapped if r['grams'] is not None]),
                      measured=_coverage([r for r in eligible if r['grams'] is not None]),
                      proportions=_coverage(candidates)))
    audit = dict(top=ranked, recipes=index, lines=mapped, review=review)
    verified = dict(recipes=index, combinations=confirmed, measured=measured, proportions=proportions)
    return report, audit, verified
