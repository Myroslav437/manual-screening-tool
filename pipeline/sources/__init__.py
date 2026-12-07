"""Source registry (spec 5.3, 7.3). Owner: F3.

Maps each source name to its module, owning work package, hosts and display
ranks. Lower rank = preferred. ``None`` means the source is never used for that
field. Importing this package never imports the source modules themselves; use
``load(name)`` for that.

Abstract order (7.3): publisher page (not BLOCKED) > Crossref > DataCite >
arXiv API (arXiv-only papers) > Europe PMC > OpenAlex > Semantic Scholar.
Title order (7.3): publisher page > Europe PMC > DataCite or arXiv >
Semantic Scholar > OpenAlex > Crossref.
Other fields: the first source in the abstract order that has the field
(``OTHER_FIELDS_ORDER``; like the abstract order it lists arXiv only for
arXiv-only papers: use ``order(field, arxiv_only)``).

Sources the spec does not rank (zenodo, repository, extra) are placed by F3:
zenodo is the registrant's own record for 10.5281 DOIs, so it sits right after
the publisher page; repository and extra (copies found later) come last.
See notes/F3.md.
"""
import sys, pathlib; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import importlib

ANY_HOST = '*'      # publisher pages, repositories and extra URLs: any host

FILE_SOURCE = 'file'
FILE_SOURCE_LABEL = "screening file (Milad's export)"

REGISTRY = {
    'publisher': {
        'module': 'sources.publisher', 'owner': 'S6',
        'hosts': ['doi.org', ANY_HOST],
        'abstract_rank': 10, 'title_rank': 10, 'other_rank': 10,
        'basis': 'version_of_record',
    },
    'zenodo': {
        'module': 'sources.zenodo', 'owner': 'S5',
        'hosts': ['zenodo.org'],
        'abstract_rank': 15, 'title_rank': 15, 'other_rank': 15,
        'basis': 'version_of_record',
    },
    'crossref': {
        'module': 'sources.crossref', 'owner': 'S1',
        'hosts': ['api.crossref.org'],
        'abstract_rank': 20, 'title_rank': 60, 'other_rank': 20,
        'basis': 'version_of_record',
    },
    'datacite': {
        'module': 'sources.datacite', 'owner': 'S1',
        'hosts': ['api.datacite.org'],
        'abstract_rank': 30, 'title_rank': 30, 'other_rank': 30,
        'basis': 'version_of_record',
    },
    'arxiv': {
        'module': 'sources.arxiv', 'owner': 'S5',
        'hosts': ['export.arxiv.org', 'arxiv.org'],
        # the abstract order lists arXiv for arXiv-only papers only (7.3); other
        # fields follow the abstract order, so the same condition applies there
        'abstract_rank': 40, 'other_rank': 40, 'arxiv_only_in_abstract_order': True,
        'title_rank': 31,
        # version_of_record only for an arXiv-only paper (7.3); see basis_for()
        'basis': 'version_of_record', 'basis_not_arxiv_only': 'index',
    },
    'europepmc': {
        'module': 'sources.europepmc', 'owner': 'S2',
        'hosts': ['www.ebi.ac.uk'],
        'abstract_rank': 50, 'title_rank': 20, 'other_rank': 50,
        'basis': 'publisher_supplied_index',
    },
    'openalex': {
        'module': 'sources.openalex', 'owner': 'S3',
        'hosts': ['api.openalex.org'],
        'abstract_rank': 60, 'title_rank': 50, 'other_rank': 60,
        'basis': 'index',
    },
    'semanticscholar': {
        'module': 'sources.semanticscholar', 'owner': 'S4',
        'hosts': ['api.semanticscholar.org'],
        'abstract_rank': 70, 'title_rank': 40, 'other_rank': 70,
        'basis': 'index',
    },
    'repository': {
        'module': 'sources.repository', 'owner': 'S6',
        'hosts': [ANY_HOST],
        'abstract_rank': 80, 'title_rank': 80, 'other_rank': 80,
        'basis': 'index',
    },
    'extra': {
        'module': 'sources.extra', 'owner': 'S6',
        'hosts': [ANY_HOST],
        'abstract_rank': 90, 'title_rank': 90, 'other_rank': 90,
        'basis': 'index',
    },
}

NAMES = tuple(REGISTRY)


def _order(key):
    return tuple(n for n, _ in sorted(((n, e[key]) for n, e in REGISTRY.items()
                                       if e.get(key) is not None), key=lambda t: t[1]))


# Full orders as for an arXiv-only paper; for any other paper drop 'arxiv'
# from the abstract and other-field orders (or call order(field, arxiv_only)).
ABSTRACT_ORDER = _order('abstract_rank')
TITLE_ORDER = _order('title_rank')
OTHER_FIELDS_ORDER = _order('other_rank')


def rank(name, field, arxiv_only=False):
    """Display rank of source name for field ('abstract', 'title' or any other
    field). None if the source must not supply that field."""
    e = REGISTRY.get(name)
    if e is None:
        return None
    if field == 'title':
        return e.get('title_rank')
    if e.get('arxiv_only_in_abstract_order') and not arxiv_only:
        return None
    if field == 'abstract':
        return e.get('abstract_rank')
    return e.get('other_rank')


def order(field, arxiv_only=False):
    """Source names for field, most preferred first."""
    ranked = [(rank(n, field, arxiv_only), n) for n in REGISTRY]
    return tuple(n for r, n in sorted((t for t in ranked if t[0] is not None)))


def basis_for(name, arxiv_only=False):
    """The 'basis' value (5.2) of a field taken from source name."""
    if name == FILE_SOURCE:
        return 'file'
    e = REGISTRY[name]
    if not arxiv_only and 'basis_not_arxiv_only' in e:
        return e['basis_not_arxiv_only']
    return e['basis']


def owner(name):
    return REGISTRY[name]['owner']


def hosts(name):
    return list(REGISTRY[name]['hosts'])


def load(name):
    """Import and return the module of source name (sources/<name>.py)."""
    return importlib.import_module(REGISTRY[name]['module'])
