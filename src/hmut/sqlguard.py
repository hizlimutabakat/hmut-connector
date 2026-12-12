"""Sorgu güvenliği: dialect-aware ayrıştırma ile salt okunurluk kontrolü (B1).

Bu katman tek başına güvence DEĞİLDİR; asıl koruma salt okunur DB kullanıcısı ve salt okunur
oturumdur (database.py). Burada yakalananlar:
- birden fazla ifade (`;` ile zincir)
- SELECT dışındaki her ifade (INSERT/UPDATE/DELETE/MERGE/DDL/EXEC/CALL/SET ...)
- SELECT ... INTO (tablo oluşturur)
- FOR UPDATE / kilit isteyen okuma
- bilinen yan etkili fonksiyonlar (xp_cmdshell, pg_sleep, dblink, lo_import ...)
- strateji için gerekli bind parametresinin eksikliği; sabit değer gömülü cursor yok.

Keyword/regex aramasına dayanmaz: yorum ve string içindeki "DELETE" yanlış pozitif üretmez,
`SeLeCt` gibi yazımlar veya CTE içinde gizlenmiş yazma ifadeleri yakalanır.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from hmut.errors import validation_error

DIALECTS = {
    "mssql": "tsql",
    "postgresql": "postgres",
    "mysql": "mysql",
    "sqlite": "sqlite",
    "oracle": "oracle",
    "files": "sqlite",  # dosya ve API tabloları bellek içi SQLite'a yüklenir
    "rest": "sqlite",
    "odbc": None,  # genel ODBC: ayrıştırma lehçesiz yapılır
}

_FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = tuple(
    t
    for t in (
        getattr(exp, name, None)
        for name in (
            "Insert",
            "Update",
            "Delete",
            "Merge",
            "Create",
            "Drop",
            "Alter",
            "AlterTable",
            "TruncateTable",
            "Command",
            "Execute",
            "Grant",
            "Revoke",
            "Set",
            "Use",
            "Transaction",
            "Commit",
            "Rollback",
            "Copy",
            "LoadData",
            "Pragma",
            "Analyze",
        )
    )
    if t is not None
)

_FORBIDDEN_FUNCTIONS = {
    "xp_cmdshell",
    "sp_executesql",
    "sp_oacreate",
    "openrowset",
    "opendatasource",
    "openquery",
    "pg_sleep",
    "pg_read_file",
    "pg_read_binary_file",
    "pg_ls_dir",
    "lo_import",
    "lo_export",
    "dblink",
    "dblink_exec",
    "pg_terminate_backend",
    "pg_cancel_backend",
    "set_config",
    "load_file",
    "sleep",
    "benchmark",
    "waitfor",
    "dbms_pipe",
    "utl_http",
    "utl_file",
    "load_extension",
    "writefile",
    "readfile",
}

#: Strateji → sorguda bulunması gereken bind parametreleri.
REQUIRED_PARAMS = {
    "timestamp": {"cursor_ts", "cursor_id"},
    "id": {"cursor_id"},
    "hash": set(),
    "full": set(),
}
KNOWN_PARAMS = {
    "cursor_ts",
    "cursor_id",
    "window_start",
    "range_start",
    "range_end",
    "period_end",
}


@dataclass
class QueryCheck:
    ok: bool
    statement_type: str | None = None
    params: set[str] = field(default_factory=set)
    problems: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "statement_type": self.statement_type,
            "params": sorted(self.params),
            "problems": self.problems,
        }


def _placeholders(tree: exp.Expression) -> set[str]:
    names: set[str] = set()
    for node in tree.find_all(exp.Placeholder):
        name = node.name or node.this
        if isinstance(name, str) and name:
            names.add(name.lstrip(":"))
    return names


def check_query(sql: str, dialect: str, *, strategy: str | None = None) -> QueryCheck:
    """Sorgu tek, salt okunur bir SELECT mi ve strateji parametrelerini içeriyor mu?"""
    read = DIALECTS.get(dialect, None)
    problems: list[dict[str, str]] = []
    try:
        statements = [s for s in sqlglot.parse(sql, read=read) if s is not None]
    except ParseError as exc:
        return QueryCheck(
            False,
            problems=[{"code": "HMUT-SQL-001", "message": f"SQL ayrıştırılamadı: {exc}"[:300]}],
        )
    if not statements:
        return QueryCheck(False, problems=[{"code": "HMUT-SQL-001", "message": "Sorgu boş."}])
    if len(statements) > 1:
        problems.append(
            {
                "code": "HMUT-SQL-003",
                "message": "Dosyada tek bir SELECT ifadesi olmalı (';' ile birden fazla ifade var).",
            }
        )
    tree = statements[0]
    root_ok = isinstance(tree, exp.Query)  # Select, Union, Intersect, Except (CTE dahil)
    if not root_ok:
        problems.append(
            {
                "code": "HMUT-SQL-002",
                "message": f"Yalnızca SELECT sorgusuna izin verilir ({type(tree).__name__}).",
            }
        )
    for statement in statements:
        for node in statement.walk():
            if isinstance(node, _FORBIDDEN_NODES):
                problems.append(
                    {
                        "code": "HMUT-SQL-002",
                        "message": f"Salt okunur olmayan ifade: {type(node).__name__}.",
                    }
                )
            elif isinstance(node, exp.Select) and node.args.get("into") is not None:
                problems.append(
                    {"code": "HMUT-SQL-002", "message": "SELECT ... INTO tablo oluşturur."}
                )
            elif isinstance(node, exp.Lock):
                problems.append(
                    {
                        "code": "HMUT-SQL-002",
                        "message": "FOR UPDATE/kilitli okuma kullanılamaz.",
                    }
                )
            elif isinstance(node, (exp.Anonymous, exp.Func)):
                fname = (node.name or "").lower()
                if fname in _FORBIDDEN_FUNCTIONS:
                    problems.append(
                        {
                            "code": "HMUT-SQL-005",
                            "message": f"İzin verilmeyen fonksiyon: {fname}.",
                        }
                    )
    params = _placeholders(tree)
    unknown = params - KNOWN_PARAMS
    if unknown:
        problems.append(
            {
                "code": "HMUT-SQL-004",
                "message": "Bilinmeyen parametre: "
                + ", ".join(sorted(unknown))
                + f". Kullanılabilenler: {', '.join(sorted(KNOWN_PARAMS))}.",
            }
        )
    if strategy is not None:
        missing = REQUIRED_PARAMS.get(strategy, set()) - params
        if missing:
            problems.append(
                {
                    "code": "HMUT-SQL-004",
                    "message": f"'{strategy}' stratejisi için sorguda şu parametreler olmalı: "
                    + ", ".join(f":{p}" for p in sorted(missing)),
                }
            )
    # Tekrarları at, sırayı koru
    seen: set[tuple[str, str]] = set()
    unique = []
    for p in problems:
        key = (p["code"], p["message"])
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return QueryCheck(
        ok=not unique,
        statement_type=type(tree).__name__,
        params=params,
        problems=unique,
    )


def require_safe(sql: str, dialect: str, *, strategy: str | None = None) -> QueryCheck:
    result = check_query(sql, dialect, strategy=strategy)
    if not result.ok:
        first = result.problems[0]
        raise validation_error(
            first["code"],
            first["message"],
            "Sorguyu tek bir salt okunur SELECT olacak şekilde düzeltin.",
            problems=result.problems,
        )
    return result


def strip_comments(sql: str) -> str:
    """`--` ve `/* */` yorumlarını kaldırır (tırnak ve köşeli parantez içi korunur).

    SQLAlchemy ``text()`` yorum içindeki ``:param`` ifadelerini de bağlama noktası sanar; bu
    yüzden sorgular çalıştırılmadan önce yorumlardan arındırılır.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    quote: str | None = None
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if quote != "]" and i + 1 < n and sql[i + 1] == quote:  # '' kaçışı
                    out.append(sql[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "[":
            quote = "]"
        elif ch == "-" and sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end == -1 else end
            continue
        elif ch == "/" and sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out).strip()
