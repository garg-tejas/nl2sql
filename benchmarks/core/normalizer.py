"""Conservative SQLite-oriented textual matching, not SQL equivalence."""

import re


TEXT_MATCH_PROTOCOL = {
    "name": "sqlite-quoted-token-text-match",
    "version": 2,
    "quoted_values": "preserve exact text, whitespace, case and delimiters",
    "unquoted_words": "ASCII lowercase only",
    "comments": "ignore only outside quoted tokens",
    "scope": "local textual agreement, not official Spider exact-set matching",
}

_NUMBER = re.compile(r"(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?")
_WORD = re.compile(r"[^\W\d]\w*", re.UNICODE)
_PARAMETER = re.compile(r"(?:[:@$][A-Za-z_]\w*|\?\d*)")
_OPERATORS = ("->>", "||", "<<", ">>", "<=", ">=", "<>", "!=", "==", "->")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _tokens(sql: str) -> list[str]:
    tokens = []
    index = 0
    while index < len(sql):
        char = sql[index]
        if char.isspace():
            index += 1
            continue
        if sql.startswith("--", index):
            end = sql.find("\n", index + 2)
            index = len(sql) if end < 0 else end + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            if end < 0:
                raise ValueError("Unterminated SQL comment")
            index = end + 2
            continue
        if char in "'\"`[":
            closing = "]" if char == "[" else char
            end = index + 1
            while end < len(sql):
                if sql[end] == closing:
                    if closing != "]" and end + 1 < len(sql) and sql[end + 1] == closing:
                        end += 2
                        continue
                    end += 1
                    break
                end += 1
            else:
                raise ValueError("Unterminated SQL quote")
            tokens.append(sql[index:end])
            index = end
            continue
        match = _PARAMETER.match(sql, index) or _NUMBER.match(sql, index)
        if match:
            tokens.append(match.group())
            index = match.end()
            continue
        match = _WORD.match(sql, index)
        if match:
            tokens.append(match.group().translate(_ASCII_LOWER))
            index = match.end()
            continue
        operator = next((op for op in _OPERATORS if sql.startswith(op, index)), char)
        tokens.append(operator)
        index += len(operator)
    if tokens and tokens[-1] == ";":
        tokens.pop()
    return tokens


class SQLNormalizer:
    """Compare tokens without rewriting data or quoted identifiers."""

    @staticmethod
    def normalize(sql: str) -> str:
        if not isinstance(sql, str):
            raise ValueError("SQL must be text")
        return " ".join(_tokens(sql))

    @staticmethod
    def exact_match(gold: str, predicted: str) -> bool:
        """Local text agreement; this does not parse or validate SQL syntax."""
        try:
            gold_normalized = SQLNormalizer.normalize(gold)
            predicted_normalized = SQLNormalizer.normalize(predicted)
        except ValueError:
            return False
        return bool(gold_normalized) and gold_normalized == predicted_normalized
