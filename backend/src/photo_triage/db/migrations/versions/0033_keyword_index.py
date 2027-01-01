"""keyword index

An FTS5 index of each item's tags and newest caption, for keyword search (plan
§6.5 step 2). Its rowid is the item's id. Triggers on `tags` and `captions` rebuild
an item's row whenever either changes, so every writer keeps it current.

Revision ID: 0033
Revises: 0032
Create Date: 2027-01-01 12:00:00.000000
"""

# Written by hand: autogenerate doesn't know FTS5 or triggers.
# pyright: basic

from collections.abc import Sequence

from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _refresh(item: str) -> str:
    """Statements rebuilding `item`'s row (an expression such as `NEW.item_id`)."""
    return f"""
        DELETE FROM item_text WHERE rowid = {item};
        INSERT INTO item_text (rowid, tags, caption)
        SELECT {item},
            (SELECT group_concat(tag, ' ') FROM tags WHERE item_id = {item}),
            (SELECT text FROM captions WHERE item_id = {item}
                ORDER BY created_at DESC LIMIT 1)
        WHERE EXISTS (SELECT 1 FROM tags WHERE item_id = {item})
            OR EXISTS (SELECT 1 FROM captions WHERE item_id = {item});"""


def upgrade() -> None:
    # Stemmed (porter) and accent-blind, so "birthdays" finds "birthday" and
    # "cafe" finds "café".
    op.execute(
        "CREATE VIRTUAL TABLE item_text USING fts5("
        "tags, caption, tokenize = 'porter unicode61 remove_diacritics 2')"
    )
    for table in ("tags", "captions"):
        op.execute(
            f"CREATE TRIGGER {table}_text_insert AFTER INSERT ON {table} BEGIN"
            f"{_refresh('NEW.item_id')} END"
        )
        op.execute(
            f"CREATE TRIGGER {table}_text_delete AFTER DELETE ON {table} BEGIN"
            f"{_refresh('OLD.item_id')} END"
        )
        op.execute(
            f"CREATE TRIGGER {table}_text_update AFTER UPDATE ON {table} BEGIN"
            f"{_refresh('OLD.item_id')}{_refresh('NEW.item_id')} END"
        )
    op.execute(
        """
        INSERT INTO item_text (rowid, tags, caption)
        SELECT items.id,
            (SELECT group_concat(tag, ' ') FROM tags WHERE item_id = items.id),
            (SELECT text FROM captions WHERE item_id = items.id
                ORDER BY created_at DESC LIMIT 1)
        FROM items
        WHERE EXISTS (SELECT 1 FROM tags WHERE item_id = items.id)
            OR EXISTS (SELECT 1 FROM captions WHERE item_id = items.id)
        """
    )


def downgrade() -> None:
    for table in ("tags", "captions"):
        for event in ("insert", "delete", "update"):
            op.execute(f"DROP TRIGGER {table}_text_{event}")
    op.execute("DROP TABLE item_text")
