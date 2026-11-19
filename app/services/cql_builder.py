"""
Pure function module to safely construct CQL filters and sortBy parameters for WFS 2.0.0.
Protects against SQL/CQL injection, validates column names against layer schema,
and strictly coerces types according to schema definitions.
"""
import re
import datetime
from typing import List, Dict, Any, Optional, Set

class CqlBuildError(ValueError):
    """Exception raised when filter, column, or operator validation fails."""
    pass

ALLOWED_OPERATORS = {
    "=", "!=", "<>", "<", "<=", ">", ">=",
    "LIKE", "ILIKE", "contains",
    "IN", "IS NULL", "IS NOT NULL"
}

ALLOWED_SORT_DIRS = {"ASC", "DESC"}

MAX_STR_LEN = 500
MAX_CQL_EXPR_LEN = 2000
MAX_CQL_DEPTH = 10

_CQL_KEYWORDS = {"AND", "OR", "NOT", "LIKE", "ILIKE", "IS", "NULL", "IN", "TRUE", "FALSE"}

def _validate_str_chars_and_length(val: str) -> str:
    s = str(val) if not isinstance(val, str) else val
    if len(s) > MAX_STR_LEN:
        raise CqlBuildError(f"Value exceeds maximum allowed length of {MAX_STR_LEN} characters.")
    for ch in s:
        if ch == '\0':
            raise CqlBuildError("Value contains forbidden null byte.")
        if ord(ch) < 32 and ch not in ('\t', '\n', '\r'):
            raise CqlBuildError("Value contains forbidden control character.")
    return s

def _clean_str_literal(val: str) -> str:
    s = _validate_str_chars_and_length(val)
    # Escape single quotes by doubling them
    return s.replace("'", "''")

def _clean_like_pattern(val: str) -> str:
    s = _validate_str_chars_and_length(val)
    # Escape backslash, wildcards % and _, and single quotes
    escaped = s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("'", "''")
    return escaped

def _coerce_numeric(val: Any) -> str:
    try:
        # Check if float or int
        num = float(val)
        if int(num) == num and "." not in str(val):
            return str(int(num))
        return str(num)
    except (ValueError, TypeError):
        raise CqlBuildError(f"Expected numeric value, got '{val}'")

def _coerce_bool(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    s = str(val).strip().lower()
    if s in ("true", "1", "t", "yes"):
        return "true"
    if s in ("false", "0", "f", "no"):
        return "false"
    raise CqlBuildError(f"Expected boolean value, got '{val}'")

def _coerce_date(val: Any) -> str:
    s = str(val).strip()
    # Check ISO formats YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS
    iso_pattern = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}(\.\d+)?)?Z?$")
    if not iso_pattern.match(s):
        raise CqlBuildError(f"Expected ISO date/datetime format (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS), got '{val}'")
    return f"'{s}'"

def build_single_condition(
    field: str,
    op: str,
    value: Any,
    schema_map: Dict[str, Dict[str, Any]]
) -> str:
    """Membangun 1 klausa kondisi CQL terisolasi dengan validasi tipe."""
    field_lower = field.strip().lower()
    matched_col = None
    for col_name in schema_map:
        if col_name.lower() == field_lower:
            matched_col = col_name
            break

    if not matched_col:
        raise CqlBuildError(f"Column '{field}' is not in allowed layer schema.")

    col_info = schema_map[matched_col]
    if col_info.get("is_geometry"):
        raise CqlBuildError(f"Geometry column '{field}' cannot be used in attribute filters.")

    norm_op = op.strip().upper()
    if norm_op == "CONTAINS":
        norm_op = "ILIKE"
    elif norm_op == "<>":
        norm_op = "!="

    if norm_op not in ALLOWED_OPERATORS:
        raise CqlBuildError(f"Operator '{op}' is not in allowed operators.")

    # Null checks
    if norm_op == "IS NULL":
        return f"({matched_col} IS NULL)"
    if norm_op == "IS NOT NULL":
        return f"({matched_col} IS NOT NULL)"

    col_type = col_info.get("local_type", "string").lower()

    # IN operator
    if norm_op == "IN":
        if not isinstance(value, (list, tuple, set)):
            raise CqlBuildError(f"Operator IN requires an array of values, got {type(value).__name__}.")
        if len(value) == 0:
            raise CqlBuildError("Operator IN array cannot be empty.")
        if len(value) > 100:
            raise CqlBuildError(f"Operator IN supports maximum 100 values, got {len(value)}.")

        formatted_items = []
        for item in value:
            if col_type in ("int", "integer", "long", "short", "byte", "number", "float", "double", "decimal"):
                formatted_items.append(_coerce_numeric(item))
            elif col_type in ("bool", "boolean"):
                formatted_items.append(_coerce_bool(item))
            elif col_type in ("date", "datetime", "timestamp"):
                formatted_items.append(_coerce_date(item))
            else:
                formatted_items.append(f"'{_clean_str_literal(str(item))}'")

        return f"({matched_col} IN ({', '.join(formatted_items)}))"

    # LIKE / ILIKE operator
    if norm_op in ("LIKE", "ILIKE"):
        clean_val = _clean_like_pattern(str(value))
        # Format string containment
        return f"({matched_col} ILIKE '%{clean_val}%')"

    # Comparison operators (=, !=, <, <=, >, >=)
    op_sql = "<>" if norm_op == "!=" else norm_op

    if col_type in ("int", "integer", "long", "short", "byte", "number", "float", "double", "decimal"):
        val_str = _coerce_numeric(value)
        return f"({matched_col} {op_sql} {val_str})"
    elif col_type in ("bool", "boolean"):
        val_str = _coerce_bool(value)
        return f"({matched_col} = {val_str})"
    elif col_type in ("date", "datetime", "timestamp"):
        val_str = _coerce_date(value)
        return f"({matched_col} {op_sql} {val_str})"
    else:
        # String / text
        clean_val = _clean_str_literal(str(value))
        return f"({matched_col} {op_sql} '{clean_val}')"

def _format_typed_literal(col_type: str, raw_val: Any, literal_kind: Optional[str] = None) -> str:
    """Validate and format a single literal value according to schema column type."""
    if col_type in ("int", "integer", "long", "short", "byte", "number", "float", "double", "decimal"):
        if literal_kind == "bool":
            raise CqlBuildError(f"Expected numeric value, got boolean '{raw_val}'.")
        return _coerce_numeric(raw_val)
    if col_type in ("bool", "boolean"):
        return _coerce_bool(raw_val)
    if col_type in ("date", "datetime", "timestamp"):
        return _coerce_date(raw_val)
    if literal_kind == "num":
        return f"'{_clean_str_literal(str(raw_val))}'"
    return f"'{_clean_str_literal(str(raw_val))}'"


def _resolve_filterable_column(field: str, schema_map: Dict[str, Dict[str, Any]]) -> tuple[str, Dict[str, Any]]:
    field_lower = field.strip().lower()
    for col_name, col_info in schema_map.items():
        if col_name.lower() == field_lower:
            if col_info.get("is_geometry"):
                raise CqlBuildError(f"Geometry column '{field}' cannot be used in attribute filters.")
            if col_info.get("is_pk") or col_info.get("hidden"):
                raise CqlBuildError(f"Column '{field}' is hidden or primary key and cannot be filtered.")
            return col_name, col_info
    raise CqlBuildError(f"Column '{field}' is not in allowed layer schema.")


def _tokenize_cql_expression(expr: str) -> List[tuple[str, Any]]:
    """Tokenize a CQL WHERE expression safely into typed tokens."""
    if not isinstance(expr, str):
        raise CqlBuildError("CQL expression must be a string.")
    if len(expr) > MAX_CQL_EXPR_LEN:
        raise CqlBuildError(f"CQL expression exceeds maximum length of {MAX_CQL_EXPR_LEN} characters.")
    for ch in expr:
        if ch == "\0":
            raise CqlBuildError("CQL expression contains forbidden null byte.")
        if ord(ch) < 32 and ch not in ("\t", "\n", "\r"):
            raise CqlBuildError("CQL expression contains forbidden control character.")

    tokens: List[tuple[str, Any]] = []
    i = 0
    n = len(expr)

    while i < n:
        ch = expr[i]
        if ch.isspace():
            i += 1
            continue

        # Reject SQL comment / statement-chaining tokens outside string literals
        if ch == ";":
            raise CqlBuildError("Semicolons (';') are not allowed in CQL expressions.")
        if expr.startswith("--", i) or expr.startswith("/*", i):
            raise CqlBuildError("SQL comments are not allowed in CQL expressions.")

        if ch in ("(", ")", ","):
            tokens.append((ch, ch))
            i += 1
            continue

        # Two-char comparison operators
        two = expr[i:i + 2]
        if two in ("<>", "!=", "<=", ">="):
            tokens.append(("OP", two))
            i += 2
            continue
        if ch in ("=", "<", ">"):
            tokens.append(("OP", ch))
            i += 1
            continue

        # Single-quoted string literal ('abc', escaped '' -> ')
        if ch == "'":
            i += 1
            buf = []
            closed = False
            while i < n:
                if expr[i] == "'":
                    if i + 1 < n and expr[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                buf.append(expr[i])
                i += 1
            if not closed:
                raise CqlBuildError("Unterminated string literal (missing closing single quote ').")
            tokens.append(("STR", "".join(buf)))
            continue

        # Double-quoted column identifier ("PROV_NAM_E")
        if ch == '"':
            i += 1
            buf = []
            closed = False
            while i < n:
                if expr[i] == '"':
                    if i + 1 < n and expr[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                buf.append(expr[i])
                i += 1
            if not closed or not buf:
                raise CqlBuildError("Unterminated or empty quoted column identifier.")
            tokens.append(("QIDENT", "".join(buf)))
            continue

        # Signed/unsigned numeric literal (-12.5, 42)
        if ch.isdigit() or (ch == "-" and i + 1 < n and expr[i + 1].isdigit()):
            m = re.match(r"-?\d+(?:\.\d+)?", expr[i:])
            if not m:
                raise CqlBuildError(f"Invalid numeric token near '{expr[i:i + 12]}'.")
            tokens.append(("NUM", m.group(0)))
            i += len(m.group(0))
            continue

        # Unquoted identifier or keyword
        if ch.isalpha() or ch == "_":
            m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", expr[i:])
            word = m.group(0)
            upper = word.upper()
            if upper in _CQL_KEYWORDS:
                tokens.append(("KW", upper))
            else:
                tokens.append(("IDENT", word))
            i += len(word)
            continue

        raise CqlBuildError(f"Unexpected character '{ch}' in CQL expression.")

    return tokens


class _CqlParser:
    def __init__(self, tokens: List[tuple[str, Any]], schema_map: Dict[str, Dict[str, Any]]):
        self.tokens = tokens
        self.pos = 0
        self.schema_map = schema_map
        self.depth = 0

    def peek(self, offset: int = 0) -> Optional[tuple[str, Any]]:
        idx = self.pos + offset
        return self.tokens[idx] if idx < len(self.tokens) else None

    def consume(self) -> tuple[str, Any]:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(self) -> str:
        if not self.tokens:
            raise CqlBuildError("CQL expression cannot be empty.")
        res = self._parse_or()
        if self.pos < len(self.tokens):
            tok = self.peek()
            raise CqlBuildError(f"Unexpected token '{tok[1]}' in CQL expression.")
        return res

    def _parse_or(self) -> str:
        parts = [self._parse_and()]
        while self.peek() == ("KW", "OR"):
            self.consume()
            parts.append(self._parse_and())
        return parts[0] if len(parts) == 1 else "(" + " OR ".join(parts) + ")"

    def _parse_and(self) -> str:
        parts = [self._parse_not()]
        while self.peek() == ("KW", "AND"):
            self.consume()
            parts.append(self._parse_not())
        return parts[0] if len(parts) == 1 else "(" + " AND ".join(parts) + ")"

    def _parse_not(self) -> str:
        if self.peek() == ("KW", "NOT"):
            self.consume()
            return f"(NOT {self._parse_not()})"
        return self._parse_primary()

    def _parse_primary(self) -> str:
        tok = self.peek()
        if not tok:
            raise CqlBuildError("Unexpected end of CQL expression.")
        if tok[0] == "(":
            self.depth += 1
            if self.depth > MAX_CQL_DEPTH:
                raise CqlBuildError(f"Parentheses nesting exceeds maximum depth of {MAX_CQL_DEPTH}.")
            self.consume()
            inner = self._parse_or()
            if self.peek() != (")", ")"):
                raise CqlBuildError("Missing closing parenthesis ')'.")
            self.consume()
            self.depth -= 1
            return f"({inner})" if not (inner.startswith("(") and inner.endswith(")")) else inner
        return self._parse_condition()

    def _consume_literal(self) -> tuple[str, Any]:
        tok = self.peek()
        if not tok:
            raise CqlBuildError("Expected a literal value before end of expression.")
        if tok[0] == "STR":
            self.consume()
            return ("str", tok[1])
        if tok[0] == "NUM":
            self.consume()
            return ("num", tok[1])
        if tok == ("KW", "TRUE"):
            self.consume()
            return ("bool", True)
        if tok == ("KW", "FALSE"):
            self.consume()
            return ("bool", False)
        raise CqlBuildError(
            f"Expected literal value (single-quoted text like 'value' or number), got '{tok[1]}'."
        )

    def _parse_condition(self) -> str:
        tok = self.peek()
        if not tok or tok[0] not in ("IDENT", "QIDENT"):
            got = tok[1] if tok else "end of expression"
            raise CqlBuildError(f"Expected column name, got '{got}'.")
        self.consume()
        matched_col, col_info = _resolve_filterable_column(str(tok[1]), self.schema_map)
        col_type = col_info.get("local_type", "string").lower()

        op_tok = self.peek()
        if not op_tok:
            raise CqlBuildError(f"Expected operator after column '{matched_col}'.")

        # IS [NOT] NULL
        if op_tok == ("KW", "IS"):
            self.consume()
            is_not = False
            if self.peek() == ("KW", "NOT"):
                is_not = True
                self.consume()
            if self.peek() != ("KW", "NULL"):
                got = self.peek()[1] if self.peek() else "end of expression"
                raise CqlBuildError(f"Expected NULL after IS{' NOT' if is_not else ''}, got '{got}'.")
            self.consume()
            return f"({matched_col} IS {'NOT ' if is_not else ''}NULL)"

        # [NOT] IN (...) or [NOT] LIKE / ILIKE '...'
        negated = False
        if op_tok == ("KW", "NOT"):
            negated = True
            self.consume()
            op_tok = self.peek()
            if not op_tok:
                raise CqlBuildError(f"Expected IN, LIKE, or ILIKE after '{matched_col} NOT'.")

        if op_tok == ("KW", "IN"):
            self.consume()
            if self.peek() != ("(", "("):
                raise CqlBuildError("Operator IN must be followed by '(' list ')'.")
            self.consume()
            items = []
            while True:
                kind, raw_val = self._consume_literal()
                items.append(_format_typed_literal(col_type, raw_val, kind))
                if len(items) > 100:
                    raise CqlBuildError("Operator IN supports maximum 100 values.")
                nxt = self.peek()
                if nxt == (",", ","):
                    self.consume()
                    continue
                if nxt == (")", ")"):
                    self.consume()
                    break
                got = nxt[1] if nxt else "end of expression"
                raise CqlBuildError(f"Expected ',' or ')' inside IN (...), got '{got}'.")
            prefix = "NOT " if negated else ""
            return f"({matched_col} {prefix}IN ({', '.join(items)}))"

        if op_tok in (("KW", "LIKE"), ("KW", "ILIKE")):
            self.consume()
            if col_type not in ("string", "text", "varchar"):
                raise CqlBuildError(f"Operator {op_tok[1]} is only supported for text/string columns, not '{col_type}'.")
            kind, raw_val = self._consume_literal()
            if kind != "str":
                raise CqlBuildError(f"Operator {op_tok[1]} requires a single-quoted string pattern (e.g. 'Changwat%').")
            clean_pat = _clean_str_literal(str(raw_val))
            clause = f"({matched_col} {op_tok[1]} '{clean_pat}')"
            return f"(NOT {clause})" if negated else clause

        if negated:
            raise CqlBuildError(f"Unsupported syntax 'NOT {op_tok[1]}' after column '{matched_col}'.")

        if op_tok[0] == "OP":
            self.consume()
            op_sql = "<>" if op_tok[1] in ("!=", "<>") else op_tok[1]
            kind, raw_val = self._consume_literal()
            if col_type in ("bool", "boolean") and op_sql not in ("=", "<>"):
                raise CqlBuildError(f"Operator '{op_sql}' is not valid for boolean column '{matched_col}'.")
            val_sql = _format_typed_literal(col_type, raw_val, kind)
            return f"({matched_col} {op_sql} {val_sql})"

        raise CqlBuildError(f"Unsupported operator '{op_tok[1]}' after column '{matched_col}'.")


def parse_cql_expression(
    expr: str,
    schema: Optional[List[Dict[str, Any]]] = None
) -> str:
    """
    Memvalidasi dan menormalkan ekspresi WHERE CQL bebas (AND/OR/NOT/()/LIKE/IN/IS NULL)
    terhadap whitelist schema layer sehingga aman dari SQL/CQL injection.
    """
    schema_map: Dict[str, Dict[str, Any]] = {}
    if schema:
        for c in schema:
            schema_map[c["name"]] = c
    tokens = _tokenize_cql_expression(expr)
    return _CqlParser(tokens, schema_map).parse()


def build_cql(
    filters: Optional[List[Dict[str, Any]]] = None,
    schema: Optional[List[Dict[str, Any]]] = None,
    bbox: Optional[List[float]] = None,
    geom_column: str = "geometry",
    cql_expression: Optional[str] = None
) -> Optional[str]:
    """
    Menyusun ekspresi CQL lengkap dengan operator AND untuk daftar filter,
    cql_expression bebas yang tervalidasi, dan optional bounding box.
    """
    clauses = []
    schema_map = {}
    if schema:
        for c in schema:
            schema_map[c["name"]] = c

    if cql_expression and str(cql_expression).strip():
        clauses.append(parse_cql_expression(str(cql_expression), schema))

    if filters:
        for f in filters:
            field = f.get("field")
            op = f.get("op")
            val = f.get("value")
            if not field or not op:
                continue
            cond = build_single_condition(field, op, val, schema_map)
            clauses.append(cond)

    if bbox and len(bbox) == 4:
        # Format BBOX GeoServer WFS 2.0.0 EPSG:4326: minLat, minLon, maxLat, maxLon
        min_lon, min_lat, max_lon, max_lat = [float(b) for b in bbox]
        clauses.append(f"BBOX({geom_column}, {min_lat}, {min_lon}, {max_lat}, {max_lon})")

    if not clauses:
        return None

    return " AND ".join(clauses)

def build_sort_by(
    sort_items: Optional[List[Dict[str, Any]]],
    schema: List[Dict[str, Any]],
    pk_column: str = "gid"
) -> Optional[str]:
    """
    Menyusun sortBy parameter yang aman dan deterministik untuk WFS 2.0.0.
    - Kolom sort harus ada dalam allow-list skema layer.
    - Arah harus 'ASC' atau 'DESC'.
    - Jika user tidak memberikan sort, return None agar GeoServer memakai natural order PK.
    - Jika user memberikan sort pada kolom non-unik, kolom skema lainnya ditambahkan sebagai
      tie-breaker sekunder agar paginasi selalu 100% deterministik dan bebas duplikasi antar-halaman.
    """
    allowed_cols = {c["name"].lower(): c["name"] for c in schema if not c.get("is_geometry") and not c.get("is_pk")}
    sort_clauses = []
    used_cols = set()

    if sort_items:
        for item in sort_items:
            field = str(item.get("field", "")).strip()
            direction = str(item.get("dir", "ASC")).strip().upper()
            if not field:
                continue
            if field.lower() not in allowed_cols:
                raise CqlBuildError(f"Sort column '{field}' is not in allowed layer schema.")
            if direction not in ALLOWED_SORT_DIRS:
                raise CqlBuildError(f"Sort direction '{direction}' must be 'ASC' or 'DESC'.")

            exact_col = allowed_cols[field.lower()]
            sort_clauses.append(f"{exact_col} {direction}")
            used_cols.add(exact_col.lower())

        # Secondary deterministic tie-breaker dari kolom skema tersisa
        for c in schema:
            c_name = c.get("name", "")
            if not c.get("is_geometry") and not c.get("is_pk") and c_name.lower() not in used_cols:
                sort_clauses.append(f"{c_name} ASC")
                used_cols.add(c_name.lower())

    return ",".join(sort_clauses) if sort_clauses else None

def build_identify_cql(
    lat: float,
    lng: float,
    tolerance_meters: float,
    geom_type: str = "Polygon",
    geom_column: str = "geometry",
    mode: str = "intersect_first"
) -> str:
    """
    Menyusun filter spasial untuk identify.
    WFS 2.0.0 EPSG:4326: POINT(lat lon).
    - Poligon: INTERSECTS(geometry, POINT(lat lon)) dulu; jika kosong baru DWITHIN dengan toleransi piksel.
    - Point / Line: DWITHIN langsung.
    """
    lat_val = float(lat)
    lng_val = float(lng)
    tol_val = float(tolerance_meters)

    is_polygon = "polygon" in (geom_type or "").lower()

    if is_polygon and mode == "intersect_first":
        return f"INTERSECTS({geom_column}, POINT({lat_val} {lng_val}))"
    else:
        return f"DWITHIN({geom_column}, POINT({lat_val} {lng_val}), {tol_val}, meters)"
