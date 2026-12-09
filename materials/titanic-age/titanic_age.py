"""Conservative family candidates and audited age imputation. No Survived inputs."""
import re
import unicodedata
from itertools import combinations
import numpy as np
import pandas as pd
from sklearn.model_selection import KFold

COLUMNS = ['PassengerId', 'Name', 'Sex', 'Pclass', 'SibSp', 'Parch',
           'Ticket', 'Cabin', 'Embarked']


def _text(value):
    if pd.isna(value):
        return ''
    value = unicodedata.normalize('NFKD', str(value)).casefold()
    return ''.join(c for c in value if c.isalnum())


def family_candidates(train, test):
    """Use identity/travel attributes only; ambiguous groups remain unassigned."""
    rows = pd.concat([train[COLUMNS], test[COLUMNS]], ignore_index=True)
    assert rows.PassengerId.notna().all() and rows.PassengerId.is_unique
    rows = rows.sort_values('PassengerId').reset_index(drop=True)
    rows['Surname'] = rows.Name.str.split(',').str[0].map(_text)
    rows['Title'] = rows.Name.str.extract(r',\s*([^.]*)\.', expand=False).str.strip().fillna('Unknown')
    rows['Title'] = rows.Title.replace({'Mlle': 'Miss', 'Ms': 'Miss', 'Mme': 'Mrs'})
    rows['FamilySize'] = rows.SibSp + rows.Parch + 1
    rows['Alone'] = rows.FamilySize.eq(1)
    rows['TicketKey'] = rows.Ticket.map(_text)
    rows['PortKey'] = rows.Embarked.map(_text)
    # F G73 etc. need separate historical interpretation: do not parse as a room set.
    def cabin_set(value):
        if pd.isna(value) or not re.fullmatch(r'[A-G]\d+(?:\s+[A-G]\d+)*', str(value).strip()):
            return set()
        return set(str(value).split())
    rows['CabinSet'] = rows.Cabin.map(cabin_set)
    parent = list(range(len(rows)))
    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    edges = []
    for i, j in combinations(rows.index[~rows.Alone], 2):
        a, b = rows.loc[i], rows.loc[j]
        if a.Pclass != b.Pclass or not a.PortKey or a.PortKey != b.PortKey:
            continue
        surname = bool(a.Surname and a.Surname == b.Surname)
        ticket = bool(a.TicketKey and a.TicketKey == b.TicketKey)
        cabin = bool(a.CabinSet & b.CabinSet)
        reason = ('surname+ticket' if surname and ticket else
                  'surname+cabin' if surname and cabin else
                  'ticket+cabin' if ticket and cabin else None)
        if reason:
            parent[root(j)] = root(i)
            edges.append([int(a.PassengerId), int(b.PassengerId), reason])
    groups = {}
    for i in rows.index:
        groups.setdefault(root(i), []).append(i)
    rows['FamilyID'] = pd.Series(pd.NA, index=rows.index, dtype='string')
    rows['FamilyStatus'] = np.where(rows.Alone, 'alone', 'unmatched')
    for indices in groups.values():
        if len(indices) < 2:
            continue
        members = rows.loc[indices]
        # Reject the entire connected component if chaining exceeds any member's family size.
        if len(indices) > members.FamilySize.min():
            rows.loc[indices, 'FamilyStatus'] = 'ambiguous_size'
            continue
        fid = f"F{int(members.PassengerId.min()):04d}"
        rows.loc[indices, 'FamilyID'] = fid
        rows.loc[indices, 'FamilyStatus'] = 'candidate'
    audit = pd.DataFrame(edges, columns=['PassengerId1', 'PassengerId2', 'Evidence'])
    status = rows.set_index('PassengerId').FamilyStatus
    audit['GroupStatus'] = audit.PassengerId1.map(status)
    return rows.drop(columns=['CabinSet', 'TicketKey', 'PortKey']), audit


def impute_ages(rows, observed_age, donor_ids, method='family'):
    """observed_age: Series indexed by PassengerId; hidden ages must be NaN.

    donor_ids controls the reference population. Estimated ages never become donors.
    method: global / alone / title / family.
    """
    if method not in {'global', 'alone', 'title', 'family'}:
        raise ValueError(method)
    d = rows.copy().set_index('PassengerId', drop=False)
    age = observed_age.reindex(d.index).astype(float)
    donor = age.notna() & d.index.isin(donor_ids)
    ref = d.loc[donor].copy()
    ref['ObservedAge'] = age.loc[donor]
    if ref.empty:
        raise ValueError('No observed donor ages')
    global_median = ref.ObservedAge.median()
    alone_median = ref.loc[ref.Alone, 'ObservedAge'].median()
    if pd.isna(alone_median):
        alone_median = global_median
    # Hierarchical prior with a fixed minimum of five observed ages per category.
    prior = pd.Series(global_median, index=d.index, dtype=float)
    for keys in [['Sex'], ['Title', 'Sex'], ['Title', 'Sex', 'Pclass']]:
        table = ref.groupby(keys).ObservedAge.agg(['median', 'count'])
        table = table.loc[table['count'] >= 5, 'median']
        key = d[keys[0]] if len(keys) == 1 else pd.Series(list(map(tuple, d[keys].to_numpy())), index=d.index)
        candidate = key.map(table)
        prior.loc[candidate.notna()] = candidate.dropna()
    pred = pd.Series(global_median, index=d.index, dtype=float)
    source = pd.Series('global_median', index=d.index)
    donors_used = pd.Series('', index=d.index)
    if method in {'title', 'family'}:
        pred = prior.copy()
        source[:] = 'title_prior'
    if method != 'global':
        pred.loc[d.Alone] = alone_median
        source.loc[d.Alone] = 'alone_median'
    if method == 'family':
        residual = age - prior
        for pid in d.index[age.isna() & ~d.Alone & d.FamilyID.notna()]:
            family = d.FamilyID.eq(d.at[pid, 'FamilyID']).fillna(False)
            mask = family & donor & (d.index != pid)
            n = int(mask.sum())
            if n:
                # Two pseudo-members at the prior: stabilizes estimates from small families.
                pred.at[pid] = prior.at[pid] + n / (n + 2) * residual.loc[mask].mean()
                source.at[pid] = 'family_adjusted'
                donors_used.at[pid] = '|'.join(map(str, d.index[mask]))
    pred = pred.clip(lower=0, upper=100)
    d['Age'] = age
    d['AgeFilled'] = age.fillna(pred)
    d['AgeImputed'] = age.isna().astype(int)
    d['AgeMethod'] = source.where(age.isna(), 'observed')
    d['AgeDonorIDs'] = donors_used
    d['AgePrior'] = prior
    assert d.AgeFilled.notna().all()
    return d.reset_index(drop=True)


def validate_imputation(train, rows, seed=55):
    """Five folds of known TRAIN ages; no hidden target or TEST age is a donor."""
    observed = train.set_index('PassengerId').Age
    known_ids = observed.dropna().index.to_numpy()
    results = []
    splitter = KFold(n_splits=5, shuffle=True, random_state=seed)
    for fold, (_, held_positions) in enumerate(splitter.split(known_ids), start=1):
        held = known_ids[held_positions]
        masked = observed.copy()
        masked.loc[held] = np.nan  # mask before every median and family-age calculation
        for method in ['global', 'alone', 'title', 'family']:
            pred = impute_ages(rows, masked, train.PassengerId, method).set_index('PassengerId')
            for pid in held:
                results.append({'PassengerId': pid, 'Fold': fold, 'Method': method,
                                'Actual': observed.at[pid], 'Predicted': pred.at[pid, 'AgeFilled'],
                                'Alone': bool(pred.at[pid, 'Alone']),
                                'FamilyStatus': pred.at[pid, 'FamilyStatus'],
                                'UsedFamilyAge': pred.at[pid, 'AgeMethod'] == 'family_adjusted'})
    detail = pd.DataFrame(results)
    detail['AbsoluteError'] = (detail.Predicted - detail.Actual).abs()
    detail['SquaredError'] = (detail.Predicted - detail.Actual) ** 2
    summaries = []
    for segment, mask in [('all', np.ones(len(detail), dtype=bool)),
                          ('alone', detail.Alone), ('not_alone', ~detail.Alone),
                          ('under16', detail.Actual < 16),
                          ('family_candidate', detail.FamilyStatus.eq('candidate'))]:
        for method, g in detail.loc[mask].groupby('Method'):
            summaries.append({'Segment': segment, 'Method': method, 'N': len(g),
                              'MAE': g.AbsoluteError.mean(), 'RMSE': np.sqrt(g.SquaredError.mean())})
    return pd.DataFrame(summaries), detail


def prepare_ages(train, test):
    rows, edges = family_candidates(train, test)
    observed = pd.concat([train[['PassengerId', 'Age']], test[['PassengerId', 'Age']]]).set_index('PassengerId').Age
    # test's original ages remain unchanged, but only train's ages supply the reference data.
    enriched = impute_ages(rows, observed, train.PassengerId, method='family')
    return enriched, edges
