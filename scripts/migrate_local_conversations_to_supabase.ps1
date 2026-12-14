param([switch]$Apply)

$ErrorActionPreference = 'Stop'
$env:AGENTCENTER_MIGRATION_APPLY = if ($Apply) { '1' } else { '0' }

@'
"""One-time, bounded SQLite conversation migration. Dry run unless -Apply is passed."""

import datetime as dt
import hashlib
import os
import re
import secrets
import sqlite3
from collections import Counter
from pathlib import Path

from agentcenter.config import get_settings
from agentcenter.llm.embed import embed_texts, embedding_settings
from agentcenter.redaction import redact_secrets
from agentcenter.services.conversations import _content_hash

SOURCE = Path('data/local-demo/agentcenter_demo.db').resolve()
TABLES = (
    'organizations', 'users', 'memberships', 'machines', 'connectors',
    'agents', 'agent_sessions', 'conversation_turns',
)
EXPECTED = {
    'organizations': 1, 'users': 2, 'memberships': 2, 'machines': 2,
    'connectors': 2, 'agents': 16, 'agent_sessions': 136,
    'conversation_turns': 1322,
}
EXPECTED_VECTORS = 1239
EMAIL = re.compile(r'(?<![\w.])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
HOME = re.compile(r'(?i)(?:C:[\\/]|/mnt/c/)[Uu]sers[\\/][^\\/\s]+')
IPV4 = re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])')
SECRET_ASSIGNMENT = re.compile(
    r'(?i)\b(api[_-]?key|access[_-]?token|secret|password)\s*([:=])\s*(\S+)'
)
SECRET_URL_PARAM = re.compile(
    r'(?i)([?&](?:api[_-]?key|access[_-]?token|secret|password)=)[^&#\s]+'
)


def scrub(value: str, changes: Counter[str]) -> str:
    out = redact_secrets(value or '')
    for name, pattern, replacement in (
        ('email', EMAIL, '[EMAIL]'),
        ('home', HOME, '[HOME_USER]'),
        ('ipv4', IPV4, '[IP]'),
        ('secret_assignment', SECRET_ASSIGNMENT, r'\1\2[REDACTED]'),
        ('secret_url_param', SECRET_URL_PARAM, r'\1[REDACTED]'),
    ):
        out, count = pattern.subn(replacement, out)
        changes[name] += count
    return out


def load_snapshot() -> dict[str, list[dict]]:
    original = sqlite3.connect(f'file:{SOURCE.as_posix()}?mode=ro', uri=True)
    frozen = sqlite3.connect(':memory:')
    try:
        original.backup(frozen)
    finally:
        original.close()
    frozen.row_factory = sqlite3.Row
    try:
        rows = {
            table: [dict(row) for row in frozen.execute(f'SELECT * FROM {table}')]
            for table in TABLES
        }
    finally:
        frozen.close()
    actual = {table: len(data) for table, data in rows.items()}
    if actual != EXPECTED:
        raise RuntimeError(f'source counts changed: {actual}; approved: {EXPECTED}')
    return rows


def prepare(rows: dict[str, list[dict]]) -> tuple[list[dict], Counter[str]]:
    changes: Counter[str] = Counter()
    changed_turns = 0
    for turn in rows['conversation_turns']:
        before = tuple(turn[field] for field in ('user_text', 'commentary_text', 'final_answer_text'))
        for field in ('user_text', 'commentary_text', 'final_answer_text'):
            turn[field] = scrub(turn[field], changes)
        after = tuple(turn[field] for field in ('user_text', 'commentary_text', 'final_answer_text'))
        changed_turns += before != after
        turn['content_hash'] = _content_hash(turn)
    changes['changed_turns'] = changed_turns
    now = dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    candidates = [
        turn for turn in rows['conversation_turns']
        if turn['status'] == 'complete'
        and turn['expires_at'] > now
        and (turn['user_text'].strip() or turn['final_answer_text'].strip())
    ]
    if len(candidates) != EXPECTED_VECTORS:
        raise RuntimeError(
            f'eligible count changed: {len(candidates)}; approved: {EXPECTED_VECTORS}'
        )
    if any(machine['owner_user_id'] for machine in rows['machines']):
        raise RuntimeError('machine ownership changed; review mapping before import')
    return candidates, changes


def embed(candidates: list[dict]) -> tuple[str, list[list[float]]]:
    config = embedding_settings(get_settings())
    if config is None:
        raise RuntimeError('embedding settings unavailable')
    base_url, api_key, model = config
    if model != 'text-embedding-3-small':
        raise RuntimeError('embedding model differs from approved model')
    inputs = [
        '\n\n'.join(
            part for part in (turn['user_text'].strip(), turn['final_answer_text'].strip())
            if part
        )[:6000]
        for turn in candidates
    ]
    vectors = []
    for start in range(0, len(inputs), 128):
        batch = embed_texts(
            base_url=base_url, api_key=api_key, model=model,
            texts=inputs[start:start + 128],
        )
        if batch is None or len(batch) != len(inputs[start:start + 128]):
            raise RuntimeError(f'embedding batch failed at offset {start}')
        if any(len(vector) != 1536 for vector in batch):
            raise RuntimeError(f'embedding dimension mismatch at offset {start}')
        vectors.extend(batch)
        print(f'embedded {len(vectors)}/{len(inputs)}', flush=True)
    return model, vectors


def insert_all(rows: dict[str, list[dict]], candidates: list[dict], model: str, vectors: list[list[float]]) -> None:
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict

    url = get_settings().database_url
    host = str(conninfo_to_dict(url).get('host') or '')
    if 'supabase' not in host.lower():
        raise RuntimeError('target is not the approved Supabase host')
    now = dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    for connector in rows['connectors']:
        connector['credential_hash'] = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
        connector['revoked_at'] = now
        for field in ('last_seen_at', 'collector_status', 'collector_status_at',
                      'runtime_observations', 'runtime_observed_at'):
            connector[field] = None
    for agent in rows['agents']:
        agent['reported_work_status'] = None
        agent['connection_state'] = None
        agent['last_seen_at'] = None

    with psycopg.connect(url, connect_timeout=10) as connection:
        with connection.cursor() as cursor:
            for table in TABLES:
                cursor.execute(sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier(table)))
                if cursor.fetchone()[0] != 0:
                    raise RuntimeError(f'target table {table} is not empty')
            cursor.execute('SELECT count(*) FROM conversation_turn_vectors')
            if cursor.fetchone()[0] != 0:
                raise RuntimeError('target conversation vectors are not empty')
            for table in TABLES:
                data = rows[table]
                columns = tuple(data[0])
                statement = sql.SQL('INSERT INTO {} ({}) VALUES ({})').format(
                    sql.Identifier(table),
                    sql.SQL(',').join(map(sql.Identifier, columns)),
                    sql.SQL(',').join([sql.Placeholder()] * len(columns)),
                )
                cursor.executemany(statement, [tuple(row[column] for column in columns) for row in data])
                print(f'inserted {table} {len(data)}', flush=True)
            vector_statement = (
                'INSERT INTO conversation_turn_vectors'
                '(turn_id,model,dimensions,embedding,content_hash,created_at)'
                ' VALUES (%s,%s,%s,%s::vector,%s,%s)'
            )
            for start in range(0, len(candidates), 64):
                batch = []
                for turn, vector in zip(candidates[start:start + 64], vectors[start:start + 64], strict=True):
                    literal = '[' + ','.join(repr(float(value)) for value in vector) + ']'
                    batch.append((turn['id'], model, 1536, literal, turn['content_hash'], now))
                cursor.executemany(vector_statement, batch)
                print(f'inserted vectors {min(start + 64, len(candidates))}/{len(candidates)}', flush=True)
            for table, count in EXPECTED.items():
                cursor.execute(sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier(table)))
                if cursor.fetchone()[0] != count:
                    raise RuntimeError(f'target count mismatch in {table}')
            cursor.execute(
                'SELECT count(*) FROM conversation_turn_vectors v'
                ' JOIN conversation_turns t ON t.id=v.turn_id'
                ' WHERE v.model=%s AND v.content_hash=t.content_hash',
                (model,),
            )
            if cursor.fetchone()[0] != EXPECTED_VECTORS:
                raise RuntimeError('vector/content hash verification failed')
        connection.commit()
    print('committed and verified', flush=True)


def main() -> None:
    rows = load_snapshot()
    candidates, changes = prepare(rows)
    print(f'prepared counts: { {table: len(data) for table, data in rows.items()} }')
    print(f'eligible vectors: {len(candidates)}; redaction counts: {dict(changes)}')
    if os.environ.get('AGENTCENTER_MIGRATION_APPLY') != '1':
        print('dry run only; Supabase and OpenAI unchanged')
        return
    model, vectors = embed(candidates)
    insert_all(rows, candidates, model, vectors)


if __name__ == '__main__':
    main()
'@ | uv run python -

if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
