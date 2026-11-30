"""Shared helpers for user-typed SQL name searches."""


def name_search_pattern(search: str) -> str:
    """LIKE pattern for a user-typed name fragment.

    Wildcards in the input are escaped so a search for ``100%`` matches names
    containing that literal text. Pair with ``Column.ilike(pattern, escape="\\")``.
    """
    escaped = (
        search.strip()
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return f"%{escaped}%"
