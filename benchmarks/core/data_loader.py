import json
import re
from pathlib import Path
from typing import List, Dict
import random

_RESERVED = {
    "ALL", "AND", "AS", "CASE", "CHECK", "COLLATE", "COMMIT", "CONSTRAINT", "CREATE", "DEFAULT", "DELETE",
    "DISTINCT", "DROP", "ELSE", "EXISTS", "FOREIGN", "FROM", "GROUP", "HAVING", "IN", "INDEX", "INSERT",
    "INTO", "IS", "JOIN", "LIMIT", "NOT", "NULL", "ON", "OR", "ORDER", "PRIMARY", "REFERENCES", "SELECT",
    "SET", "TABLE", "THEN", "TO", "TRANSACTION", "UNION", "UNIQUE", "UPDATE", "USING", "VALUES", "WHEN", "WHERE",
}


def _flatten(keys) -> set:
    return {idx for key in keys for idx in (key if isinstance(key, list) else [key])}


def quote_identifier(name: str) -> str:
    """Quote names that are not plain identifiers or that SQLite reserves (e.g. "Share")."""
    if re.fullmatch(r"[A-Za-z_]\w*", name) and name.upper() not in _RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'


class SpiderDataLoader:
    def __init__(self, spider_dir: str):
        self.spider_dir = Path(spider_dir)
        self.dev_data = []
        self.tables = {}
        self.db_schemas = {}
        
    def load(self) -> bool:
        dev_path = self.spider_dir / "dev.json"
        tables_path = self.spider_dir / "tables.json"
        
        if not dev_path.exists():
            print(f"Error: Spider dev.json not found at {dev_path}")
            print("Please download Spider from: https://yale-lily.github.io/spider")
            return False
        
        if not tables_path.exists():
            print(f"Error: Spider tables.json not found at {tables_path}")
            return False
        
        with open(dev_path, 'r', encoding='utf-8') as f:
            self.dev_data = json.load(f)
        
        with open(tables_path, 'r', encoding='utf-8') as f:
            tables_list = json.load(f)
            self.tables = {t['db_id']: t for t in tables_list}
        
        for db_id, table_info in self.tables.items():
            self.db_schemas[db_id] = self._build_schema_string(table_info)
        
        print(f"Loaded {len(self.dev_data)} examples from Spider dev set")
        print(f"Loaded {len(self.tables)} database schemas")
        return True
    
    def _build_schema_string(self, table_info: Dict) -> str:
        """Convert Spider table info to CREATE TABLE statements."""
        schema_parts = []
        
        table_names = table_info['table_names_original']
        column_names = table_info['column_names_original']
        column_types = table_info['column_types']
        primary_keys = table_info.get('primary_keys', [])
        
        columns_by_table = {}
        for idx, (table_idx, col_name) in enumerate(column_names):
            if table_idx == -1:  # Special * column
                continue
            columns_by_table.setdefault(table_idx, []).append({
                'name': col_name,
                'type': column_types[idx] if idx < len(column_types) else 'TEXT',
                'idx': idx
            })
        
        foreign_keys = table_info.get('foreign_keys', [])

        for table_idx, table_name in enumerate(table_names):
            cols = columns_by_table.get(table_idx, [])
            if not cols or table_name.lower().startswith("sqlite_"):  # SQLite's own bookkeeping tables
                continue

            # Spider lists composite keys as nested lists in some releases.
            key = [col for col in cols if col['idx'] in _flatten(primary_keys)]
            lines = []
            for col in cols:
                pk = " PRIMARY KEY" if key == [col] else ""
                lines.append(f"    {quote_identifier(col['name'])} {col['type'].upper()}{pk}")
            if len(key) > 1:
                names = ", ".join(quote_identifier(col['name']) for col in key)
                lines.append(f"    PRIMARY KEY ({names})")
            for source, target in foreign_keys:
                if column_names[source][0] != table_idx:
                    continue
                parent = table_names[column_names[target][0]]
                lines.append(
                    f"    FOREIGN KEY ({quote_identifier(column_names[source][1])}) "
                    f"REFERENCES {quote_identifier(parent)}({quote_identifier(column_names[target][1])})"
                )

            create_stmt = f"CREATE TABLE {quote_identifier(table_name)} (\n"
            create_stmt += ",\n".join(lines)
            create_stmt += "\n);"
            schema_parts.append(create_stmt)

        return "\n\n".join(schema_parts)

    def get_samples(self, n: int = 100, shuffle: bool = True, seed: int = 42) -> List[Dict]:
        if shuffle:
            random.seed(seed)
            samples = random.sample(self.dev_data, min(n, len(self.dev_data)))
        else:
            samples = self.dev_data[:n]
        
        return samples
    
    def get_schema(self, db_id: str) -> str:
        return self.db_schemas.get(db_id, "")
